"""试釉调配台：Flask + SQLite（双工位并行版）。

流程：建桶 -> 录入釉粉袋 -> 计算方案（整袋、配比正好、总重不超限、增重最少）
-> 两个工位各自从当前方案领一袋 -> 录实称总重/色料重 -> 申请投料许可
-> 凭许可倒袋入桶（按登记的实称记账，重报只记一次）；没倒可退袋腾出工位与容量。

关键规则：
- 两工位并行，互不等待：一袋称重/入账不再阻塞另一台秤领袋。
- 投料许可只看容量：桶内实重 + 已获准未入账袋的预留实称 + 本袋实称 <= 总重上限。
- 待倒袋重复申请许可，取回原许可号（幂等）；倒入凭许可号，重复提交只记一次账。
- 增删余袋后 bags_version 与方案快照不符 -> 暂停新领袋和新许可；
  已发许可仍可倒入或退袋；两工位清空后才能重算方案恢复。
- 工位占用、许可号全部落 SQLite，重启后从原工位接着办。
- 旧库（无工位字段）里已领待报的袋，仍走原 /api/report 流程补报。
"""

import os
import secrets
import sqlite3
from contextlib import contextmanager

from flask import Flask, g, jsonify, render_template, request

from solver import find_min_weight_subset

MAX_BAGS = 28
MAX_BAG_WEIGHT = 10_000  # 10 千克，单位：克
STATION_IDS = (1, 2)

SCHEMA = """
CREATE TABLE IF NOT EXISTS barrels (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    total_weight    INTEGER NOT NULL,           -- 桶内总重（克，实称累计）
    colorant_weight INTEGER NOT NULL,           -- 桶内色料重（克，实称累计）
    weight_cap      INTEGER NOT NULL,           -- 总重上限（克）
    target_percent  INTEGER NOT NULL,           -- 目标色料百分比（整数）
    bags_version    INTEGER NOT NULL DEFAULT 0, -- 袋目录版本，增删袋即变
    status          TEXT NOT NULL DEFAULT 'OPEN',
    seal_token      TEXT,
    sealed_at       TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS bags (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    barrel_id       INTEGER NOT NULL REFERENCES barrels(id),
    code            TEXT NOT NULL,              -- 袋号
    total_weight    INTEGER NOT NULL,           -- 标称总重（克）
    colorant_weight INTEGER NOT NULL,           -- 标称色料重（克）
    state           TEXT NOT NULL DEFAULT 'available',
        -- available/planned/picked/permitted/reported
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (barrel_id, code)
);
CREATE TABLE IF NOT EXISTS plans (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    barrel_id       INTEGER NOT NULL REFERENCES barrels(id),
    status          TEXT NOT NULL DEFAULT 'active',    -- active/superseded/completed
    base_total      INTEGER NOT NULL,           -- 计算时桶内总重快照
    base_colorant   INTEGER NOT NULL,           -- 计算时桶内色料重快照
    bags_version    INTEGER NOT NULL,           -- 计算时袋目录版本快照
    added_weight    INTEGER NOT NULL,           -- 方案增重（标称）
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS plan_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id          INTEGER NOT NULL REFERENCES plans(id),
    bag_id           INTEGER NOT NULL REFERENCES bags(id),
    seq              INTEGER NOT NULL,
    state            TEXT NOT NULL DEFAULT 'waiting',
        -- waiting/picked/permitted/reported
    station_id       INTEGER,                   -- 占用工位（1/2）；旧库待报袋为 NULL
    picked_at        TEXT,
    actual_total     INTEGER,                   -- 登记的实称总重（克）
    actual_colorant  INTEGER,                   -- 登记的实称色料重（克）
    permit_token     TEXT,                      -- 投料许可号
    permitted_at     TEXT,
    reported_at      TEXT
);
CREATE TABLE IF NOT EXISTS stations (
    id               INTEGER PRIMARY KEY CHECK (id IN (1, 2)),
    current_item_id  INTEGER REFERENCES plan_items(id)
);
"""


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def init_db(db_path):
    """建表并把旧库迁移到双工位结构（幂等）。"""
    with sqlite3.connect(db_path) as conn:
        conn.executescript(SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(plan_items)")}
        if "station_id" not in cols:
            conn.execute("ALTER TABLE plan_items ADD COLUMN station_id INTEGER")
        if "permit_token" not in cols:
            conn.execute("ALTER TABLE plan_items ADD COLUMN permit_token TEXT")
        if "permitted_at" not in cols:
            conn.execute("ALTER TABLE plan_items ADD COLUMN permitted_at TEXT")
        for sid in STATION_IDS:
            conn.execute("INSERT OR IGNORE INTO stations (id) VALUES (?)", (sid,))


def create_app(test_config=None):
    app = Flask(__name__)
    db_path = os.environ.get(
        "DATABASE", os.path.join(os.path.dirname(__file__), "data", "glaze.db"))
    app.config["DATABASE"] = db_path
    if test_config:
        app.config.update(test_config)

    db_dir = os.path.dirname(os.path.abspath(app.config["DATABASE"]))
    os.makedirs(db_dir, exist_ok=True)
    init_db(app.config["DATABASE"])

    # ---------- 基础设施 ----------

    def get_db():
        if "db" not in g:
            g.db = sqlite3.connect(app.config["DATABASE"], isolation_level=None)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
            g.db.execute("PRAGMA busy_timeout = 5000")
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @contextmanager
    def tx(db):
        """写事务：BEGIN IMMEDIATE 串行化并发写，异常即回滚。"""
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            db.execute("ROLLBACK")
            raise
        else:
            db.execute("COMMIT")

    @app.errorhandler(ApiError)
    def handle_api_error(err):
        return jsonify(ok=False, error=err.message), err.status

    # ---------- 查询助手 ----------

    def current_barrel(db):
        return db.execute("SELECT * FROM barrels ORDER BY id DESC LIMIT 1").fetchone()

    def require_open_barrel(db):
        barrel = current_barrel(db)
        if barrel is None:
            raise ApiError(409, "尚未建桶，请先填写桶况")
        if barrel["status"] != "OPEN":
            raise ApiError(409, "桶已封存，操作被拒绝")
        return barrel

    def active_plan(db, barrel_id):
        return db.execute(
            "SELECT * FROM plans WHERE barrel_id = ? AND status = 'active' "
            "ORDER BY id DESC LIMIT 1",
            (barrel_id,),
        ).fetchone()

    def active_work_items(db, barrel_id):
        """所有占用中的方案条目（已领/已获准，含两个工位与旧库待报袋）。"""
        return db.execute(
            """
            SELECT pi.*, b.code AS bag_code
            FROM plan_items pi
            JOIN plans p ON p.id = pi.plan_id
            JOIN bags b ON b.id = pi.bag_id
            WHERE p.barrel_id = ? AND pi.state IN ('picked', 'permitted')
            ORDER BY pi.id
            """,
            (barrel_id,),
        ).fetchall()

    def reserved_weight(db, barrel_id, exclude_item=None):
        """已获准但尚未入桶的袋预留的实称总重（容量占用）。"""
        row = db.execute(
            """
            SELECT COALESCE(SUM(pi.actual_total), 0) AS s
            FROM plan_items pi JOIN plans p ON p.id = pi.plan_id
            WHERE p.barrel_id = ? AND pi.state = 'permitted' AND pi.id IS NOT ?
            """,
            (barrel_id, exclude_item),
        ).fetchone()
        return row["s"]

    def reported_sums(db, plan_id):
        row = db.execute(
            "SELECT COALESCE(SUM(actual_total), 0) AS t, "
            "COALESCE(SUM(actual_colorant), 0) AS c "
            "FROM plan_items WHERE plan_id = ? AND state = 'reported'",
            (plan_id,),
        ).fetchone()
        return row["t"], row["c"]

    def get_station(db, station_no):
        if station_no not in STATION_IDS:
            raise ApiError(404, "工位不存在：只有 1、2 号工位")
        return db.execute("SELECT * FROM stations WHERE id = ?", (station_no,)).fetchone()

    def station_item(db, station):
        if station["current_item_id"] is None:
            return None
        return db.execute(
            """
            SELECT pi.*, b.code AS bag_code, b.total_weight AS nom_t,
                   b.colorant_weight AS nom_c
            FROM plan_items pi JOIN bags b ON b.id = pi.bag_id
            WHERE pi.id = ?
            """,
            (station["current_item_id"],),
        ).fetchone()

    def check_plan_fresh(db, barrel, plan):
        """新领袋/新许可前置：方案快照必须仍与桶况、余袋目录一致。"""
        if barrel["bags_version"] != plan["bags_version"]:
            raise ApiError(
                409, "余袋目录已变化（增删过袋），新领袋和新许可已暂停；"
                     "请待两工位清空后重新计算方案")
        rep_t, rep_c = reported_sums(db, plan["id"])
        if (barrel["total_weight"] != plan["base_total"] + rep_t
                or barrel["colorant_weight"] != plan["base_colorant"] + rep_c):
            raise ApiError(409, "桶况与方案快照不符，新领袋和新许可已暂停，请重新计算方案")

    def parse_int(data, key, lo=None, hi=None):
        v = data.get(key)
        if isinstance(v, bool) or not isinstance(v, int):
            raise ApiError(400, f"{key} 必须为整数（克）")
        if lo is not None and v < lo:
            raise ApiError(400, f"{key} 不能小于 {lo}")
        if hi is not None and v > hi:
            raise ApiError(400, f"{key} 不能大于 {hi}")
        return v

    # ---------- 页面 ----------

    @app.get("/")
    def index():
        return render_template("index.html")

    # ---------- 状态 ----------

    def station_payload(db, station):
        item = station_item(db, station)
        # 防御：指向的条目若已入账（异常残留），视为工位已空
        if item is not None and item["state"] == "reported":
            item = None
        payload = {"id": station["id"], "busy": item is not None, "item": None}
        if item is not None:
            payload["item"] = {
                "item_id": item["id"],
                "seq": item["seq"],
                "code": item["bag_code"],
                "state": item["state"],
                "nominal_total": item["nom_t"],
                "nominal_colorant": item["nom_c"],
                "actual_total": item["actual_total"],
                "actual_colorant": item["actual_colorant"],
                "permit_token": item["permit_token"],
                "permitted_at": item["permitted_at"],
            }
        return payload

    @app.get("/api/state")
    def api_state():
        db = get_db()
        barrel = current_barrel(db)
        if barrel is None:
            return jsonify(ok=True, barrel=None)

        bags = [dict(r) for r in db.execute(
            "SELECT id, code, total_weight, colorant_weight, state FROM bags "
            "WHERE barrel_id = ? ORDER BY code",
            (barrel["id"],),
        )]
        plan = active_plan(db, barrel["id"])
        plan_json = None
        paused = None
        if plan is not None:
            items = [dict(r) for r in db.execute(
                """
                SELECT pi.id AS item_id, pi.seq, pi.state, pi.station_id,
                       pi.actual_total, pi.actual_colorant, pi.permit_token,
                       b.code, b.total_weight, b.colorant_weight
                FROM plan_items pi JOIN bags b ON b.id = pi.bag_id
                WHERE pi.plan_id = ? ORDER BY pi.seq
                """,
                (plan["id"],),
            )]
            plan_json = {
                "id": plan["id"], "status": plan["status"],
                "added_weight": plan["added_weight"],
                "base_total": plan["base_total"],
                "base_colorant": plan["base_colorant"],
                "items": items,
            }
            if barrel["bags_version"] != plan["bags_version"]:
                paused = "余袋目录已变化（增删过袋）：新领袋和新许可暂停，已发许可仍可倒入或退袋；两工位清空后重新计算方案恢复"
            else:
                rep_t, rep_c = reported_sums(db, plan["id"])
                if (barrel["total_weight"] != plan["base_total"] + rep_t
                        or barrel["colorant_weight"] != plan["base_colorant"] + rep_c):
                    paused = "桶况与方案快照不符：新领袋和新许可暂停，请重新计算方案"

        stations = [station_payload(db, get_station(db, sid)) for sid in STATION_IDS]

        legacy = db.execute(
            """
            SELECT pi.id AS item_id, b.code AS bag_code
            FROM plan_items pi JOIN plans p ON p.id = pi.plan_id
            JOIN bags b ON b.id = pi.bag_id
            WHERE p.barrel_id = ? AND pi.state = 'picked' AND pi.station_id IS NULL
            ORDER BY pi.id LIMIT 1
            """,
            (barrel["id"],),
        ).fetchone()
        legacy_json = None if legacy is None else {
            "item_id": legacy["item_id"], "code": legacy["bag_code"]}

        log = [dict(r) for r in db.execute(
            """
            SELECT b.code, pi.actual_total, pi.actual_colorant, pi.reported_at,
                   pi.permit_token
            FROM plan_items pi
            JOIN plans p ON p.id = pi.plan_id
            JOIN bags b ON b.id = pi.bag_id
            WHERE p.barrel_id = ? AND pi.state = 'reported'
            ORDER BY pi.reported_at, pi.id
            """,
            (barrel["id"],),
        )]
        reserved = reserved_weight(db, barrel["id"])
        ratio_ok = 100 * barrel["colorant_weight"] == barrel["target_percent"] * barrel["total_weight"]
        return jsonify(ok=True, barrel={
            "id": barrel["id"],
            "total_weight": barrel["total_weight"],
            "colorant_weight": barrel["colorant_weight"],
            "weight_cap": barrel["weight_cap"],
            "target_percent": barrel["target_percent"],
            "status": barrel["status"],
            "seal_token": barrel["seal_token"],
            "sealed_at": barrel["sealed_at"],
            "ratio_ok": ratio_ok,
            "current_percent": round(100.0 * barrel["colorant_weight"] / barrel["total_weight"], 3)
            if barrel["total_weight"] else None,
        }, bags=bags, bag_count=len(bags),
            bag_weight_sum=sum(b["total_weight"] for b in bags),
            plan=plan_json, stations=stations, paused=paused,
            reserved_weight=reserved,
            free_capacity=barrel["weight_cap"] - barrel["total_weight"] - reserved,
            legacy_pending=legacy_json, reported_log=log)

    # ---------- 建桶 ----------

    @app.post("/api/barrel")
    def api_create_barrel():
        data = request.get_json(silent=True) or {}
        total = parse_int(data, "total_weight", 0)
        colorant = parse_int(data, "colorant_weight", 0)
        cap = parse_int(data, "weight_cap", 1)
        target = parse_int(data, "target_percent", 0, 100)
        if colorant > total:
            raise ApiError(400, "色料重不能超过桶内总重")
        if total > cap:
            raise ApiError(400, "桶内总重已超过总重上限")
        db = get_db()
        with tx(db):
            existing = current_barrel(db)
            if existing is not None and existing["status"] == "OPEN":
                raise ApiError(409, "已有进行中的桶，请先封桶")
            cur = db.execute(
                "INSERT INTO barrels (total_weight, colorant_weight, weight_cap, target_percent) "
                "VALUES (?, ?, ?, ?)",
                (total, colorant, cap, target),
            )
        return jsonify(ok=True, barrel_id=cur.lastrowid)

    # ---------- 录袋 / 删袋（增删即令方案快照失效，暂停新领袋/新许可） ----------

    @app.post("/api/bags")
    def api_add_bag():
        data = request.get_json(silent=True) or {}
        code = str(data.get("code", "")).strip()
        if not code or len(code) > 32:
            raise ApiError(400, "袋号必填且不超过 32 字符")
        total = parse_int(data, "total_weight", 1)
        colorant = parse_int(data, "colorant_weight", 0)
        if colorant > total:
            raise ApiError(400, "色料重不能超过标称总重")
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            row = db.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(total_weight), 0) AS s "
                "FROM bags WHERE barrel_id = ?",
                (barrel["id"],),
            ).fetchone()
            if row["n"] >= MAX_BAGS:
                raise ApiError(409, f"最多录入 {MAX_BAGS} 袋")
            if row["s"] + total > MAX_BAG_WEIGHT:
                raise ApiError(409, f"釉粉合计不能超过 {MAX_BAG_WEIGHT} 克（10 千克）")
            try:
                db.execute(
                    "INSERT INTO bags (barrel_id, code, total_weight, colorant_weight) "
                    "VALUES (?, ?, ?, ?)",
                    (barrel["id"], code, total, colorant),
                )
            except sqlite3.IntegrityError:
                raise ApiError(409, f"袋号 {code} 已存在")
            db.execute(
                "UPDATE barrels SET bags_version = bags_version + 1 WHERE id = ?",
                (barrel["id"],),
            )
        return jsonify(ok=True)

    @app.post("/api/bags/<int:bag_id>/delete")
    def api_delete_bag(bag_id):
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            bag = db.execute(
                "SELECT * FROM bags WHERE id = ? AND barrel_id = ?",
                (bag_id, barrel["id"]),
            ).fetchone()
            if bag is None:
                raise ApiError(404, "袋不存在")
            if bag["state"] != "available":
                raise ApiError(409, "该袋已入方案或在工位上，不能删除")
            db.execute("DELETE FROM bags WHERE id = ?", (bag_id,))
            db.execute(
                "UPDATE barrels SET bags_version = bags_version + 1 WHERE id = ?",
                (barrel["id"],),
            )
        return jsonify(ok=True)

    # ---------- 计算/重算方案（必须两工位清空） ----------

    @app.post("/api/plan")
    def api_make_plan():
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            if active_work_items(db, barrel["id"]):
                raise ApiError(409, "工位上还有未倒/未退的袋，两工位清空后才能重算方案")
            bags = db.execute(
                "SELECT id, code, total_weight, colorant_weight FROM bags "
                "WHERE barrel_id = ? AND state = 'available' ORDER BY code",
                (barrel["id"],),
            ).fetchall()
            capacity = barrel["weight_cap"] - barrel["total_weight"]
            result = find_min_weight_subset(
                [(b["id"], b["total_weight"], b["colorant_weight"]) for b in bags],
                barrel["target_percent"],
                barrel["total_weight"],
                barrel["colorant_weight"],
                capacity,
            )
            if result is None:
                return jsonify(ok=False,
                               error="无解：现有余袋配不到目标比例或总重超限"), 200
            chosen_ids, added = result

            old = active_plan(db, barrel["id"])
            if old is not None:
                db.execute(
                    "UPDATE plans SET status = 'superseded' WHERE id = ?", (old["id"],))
                db.execute(
                    "UPDATE bags SET state = 'available' WHERE state = 'planned' AND id IN "
                    "(SELECT bag_id FROM plan_items WHERE plan_id = ? AND state = 'waiting')",
                    (old["id"],),
                )
                db.execute(
                    "DELETE FROM plan_items WHERE plan_id = ? AND state = 'waiting'",
                    (old["id"],))

            cur = db.execute(
                "INSERT INTO plans (barrel_id, base_total, base_colorant, bags_version, "
                "added_weight, status) VALUES (?, ?, ?, ?, ?, ?)",
                (barrel["id"], barrel["total_weight"], barrel["colorant_weight"],
                 barrel["bags_version"], added,
                 "completed" if not chosen_ids else "active"),
            )
            plan_id = cur.lastrowid
            by_id = {b["id"]: b for b in bags}
            codes = []
            for seq, bag_id in enumerate(
                    sorted(chosen_ids, key=lambda i: by_id[i]["code"]), start=1):
                db.execute(
                    "INSERT INTO plan_items (plan_id, bag_id, seq) VALUES (?, ?, ?)",
                    (plan_id, bag_id, seq),
                )
                db.execute("UPDATE bags SET state = 'planned' WHERE id = ?", (bag_id,))
                codes.append(by_id[bag_id]["code"])
        return jsonify(ok=True, plan_id=plan_id, added_weight=added, bag_codes=codes)

    # ---------- 工位领袋 ----------

    @app.post("/api/stations/<int:station_no>/pick")
    def api_pick(station_no):
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            station = get_station(db, station_no)
            held = station_item(db, station)
            if held is not None and held["state"] in ("picked", "permitted"):
                raise ApiError(409, f"{station_no} 号工位正占用袋 {held['bag_code']}，请先倒入或退袋")
            plan = active_plan(db, barrel["id"])
            if plan is None:
                raise ApiError(409, "请先计算方案")
            check_plan_fresh(db, barrel, plan)
            item = db.execute(
                """
                SELECT pi.*, b.code AS bag_code, b.total_weight AS nom_t,
                       b.colorant_weight AS nom_c
                FROM plan_items pi JOIN bags b ON b.id = pi.bag_id
                WHERE pi.plan_id = ? AND pi.state = 'waiting'
                ORDER BY pi.seq LIMIT 1
                """,
                (plan["id"],),
            ).fetchone()
            if item is None:
                raise ApiError(409, "方案袋已领完")
            db.execute(
                "UPDATE plan_items SET state = 'picked', station_id = ?, "
                "picked_at = datetime('now') WHERE id = ?",
                (station_no, item["id"]),
            )
            db.execute("UPDATE bags SET state = 'picked' WHERE id = ?", (item["bag_id"],))
            db.execute(
                "UPDATE stations SET current_item_id = ? WHERE id = ?",
                (item["id"], station_no),
            )
        return jsonify(ok=True, station=station_no, item_id=item["id"],
                       code=item["bag_code"], nominal_total=item["nom_t"],
                       nominal_colorant=item["nom_c"])

    # ---------- 工位录实称 ----------

    @app.post("/api/stations/<int:station_no>/weigh")
    def api_weigh(station_no):
        data = request.get_json(silent=True) or {}
        actual_total = parse_int(data, "actual_total", 1)
        actual_colorant = parse_int(data, "actual_colorant", 0)
        if actual_colorant > actual_total:
            raise ApiError(400, "实称色料重不能超过实称总重")
        db = get_db()
        with tx(db):
            require_open_barrel(db)
            station = get_station(db, station_no)
            item = station_item(db, station)
            if item is None:
                raise ApiError(409, f"{station_no} 号工位没有在办的袋，请先领袋")
            if item["station_id"] != station_no:
                raise ApiError(409, "该袋不在本工位办理")
            if item["state"] == "permitted":
                raise ApiError(409, "已发投料许可，实称数据已锁定；如需更改请先退袋")
            if item["state"] != "picked":
                raise ApiError(409, "当前袋状态不能录入实称")
            db.execute(
                "UPDATE plan_items SET actual_total = ?, actual_colorant = ? WHERE id = ?",
                (actual_total, actual_colorant, item["id"]),
            )
        return jsonify(ok=True, item_id=item["id"],
                       actual_total=actual_total, actual_colorant=actual_colorant)

    # ---------- 工位申请投料许可（容量校验，幂等取回原许可） ----------

    @app.post("/api/stations/<int:station_no>/permit")
    def api_permit(station_no):
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            station = get_station(db, station_no)
            item = station_item(db, station)
            if item is None:
                raise ApiError(409, f"{station_no} 号工位没有在办的袋，请先领袋")
            if item["station_id"] != station_no:
                raise ApiError(409, "该袋不在本工位办理")
            if item["state"] == "permitted":
                # 待倒袋重复申请：取回原许可
                return jsonify(ok=True, duplicate=True,
                               permit_token=item["permit_token"],
                               message="该袋已发过许可，取回原许可号",
                               actual_total=item["actual_total"],
                               actual_colorant=item["actual_colorant"])
            if item["state"] != "picked":
                raise ApiError(409, "当前袋状态不能申请许可")
            if item["actual_total"] is None:
                raise ApiError(409, "请先录入实称总重和色料重，再申请许可")
            plan = active_plan(db, barrel["id"])
            if plan is not None:
                check_plan_fresh(db, barrel, plan)
            reserved = reserved_weight(db, barrel["id"])
            projected = barrel["total_weight"] + reserved + item["actual_total"]
            if projected > barrel["weight_cap"]:
                raise ApiError(
                    409,
                    f"容量不足，拒发许可：桶内 {barrel['total_weight']} + 已获准未入账预留 "
                    f"{reserved} + 本袋 {item['actual_total']} = {projected} 克，"
                    f"超过上限 {barrel['weight_cap']} 克")
            token = f"TK-{barrel['id']:04d}-{secrets.token_hex(3).upper()}"
            db.execute(
                "UPDATE plan_items SET state = 'permitted', permit_token = ?, "
                "permitted_at = datetime('now') WHERE id = ?",
                (token, item["id"]),
            )
            db.execute("UPDATE bags SET state = 'permitted' WHERE id = ?", (item["bag_id"],))
        return jsonify(ok=True, duplicate=False, permit_token=token,
                       actual_total=item["actual_total"],
                       actual_colorant=item["actual_colorant"])

    # ---------- 凭许可倒袋入桶（按登记实称记账，重报只记一次） ----------

    @app.post("/api/stations/<int:station_no>/pour")
    def api_pour(station_no):
        data = request.get_json(silent=True) or {}
        token = str(data.get("permit_token", "")).strip()
        if not token:
            raise ApiError(400, "请提交投料许可号")
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            get_station(db, station_no)  # 校验工位号合法
            item = db.execute(
                """
                SELECT pi.*, b.code AS bag_code FROM plan_items pi
                JOIN plans p ON p.id = pi.plan_id JOIN bags b ON b.id = pi.bag_id
                WHERE pi.permit_token = ? AND p.barrel_id = ?
                """,
                (token, barrel["id"]),
            ).fetchone()
            if item is None:
                raise ApiError(404, "许可号无效，找不到对应的待倒袋")
            if item["state"] == "reported":
                # 重报：只记一次，返回当前桶况
                return jsonify(ok=True, duplicate=True,
                               message="该许可已倒过，重报只记账一次",
                               total_weight=barrel["total_weight"],
                               colorant_weight=barrel["colorant_weight"])
            if item["state"] != "permitted":
                raise ApiError(409, "该许可对应袋不在待倒状态")
            actual_total, actual_colorant = item["actual_total"], item["actual_colorant"]
            db.execute(
                "UPDATE plan_items SET state = 'reported', reported_at = datetime('now') "
                "WHERE id = ?",
                (item["id"],),
            )
            db.execute("UPDATE bags SET state = 'reported' WHERE id = ?", (item["bag_id"],))
            db.execute(
                "UPDATE barrels SET total_weight = total_weight + ?, "
                "colorant_weight = colorant_weight + ? WHERE id = ?",
                (actual_total, actual_colorant, barrel["id"]),
            )
            db.execute(
                "UPDATE stations SET current_item_id = NULL WHERE current_item_id = ?",
                (item["id"],),
            )
            left = db.execute(
                "SELECT COUNT(*) AS n FROM plan_items WHERE plan_id = ? AND state != 'reported'",
                (item["plan_id"],),
            ).fetchone()["n"]
            if left == 0:
                db.execute(
                    "UPDATE plans SET status = 'completed' WHERE id = ?", (item["plan_id"],))
            new_total = barrel["total_weight"] + actual_total
            new_color = barrel["colorant_weight"] + actual_colorant
        return jsonify(ok=True, duplicate=False, code=item["bag_code"],
                       total_weight=new_total, colorant_weight=new_color)

    # ---------- 退袋（没倒就能退，立即腾出工位与预留容量） ----------

    @app.post("/api/stations/<int:station_no>/return")
    def api_return_bag(station_no):
        db = get_db()
        with tx(db):
            require_open_barrel(db)
            station = get_station(db, station_no)
            item = station_item(db, station)
            if item is None:
                raise ApiError(409, f"{station_no} 号工位没有在办的袋")
            if item["station_id"] != station_no:
                raise ApiError(409, "该袋不在本工位办理")
            if item["state"] not in ("picked", "permitted"):
                raise ApiError(409, "当前袋状态不能退袋")
            db.execute(
                "UPDATE plan_items SET state = 'waiting', station_id = NULL, picked_at = NULL, "
                "actual_total = NULL, actual_colorant = NULL, permit_token = NULL, "
                "permitted_at = NULL WHERE id = ?",
                (item["id"],),
            )
            db.execute("UPDATE bags SET state = 'planned' WHERE id = ?", (item["bag_id"],))
            db.execute(
                "UPDATE stations SET current_item_id = NULL WHERE id = ?", (station_no,))
        return jsonify(ok=True, code=item["bag_code"])

    # ---------- 旧库待报袋：沿原流程补报（重报只算一次） ----------

    @app.post("/api/report")
    def api_legacy_report():
        data = request.get_json(silent=True) or {}
        item_id = parse_int(data, "item_id", 1)
        actual_total = parse_int(data, "actual_total", 1)
        actual_colorant = parse_int(data, "actual_colorant", 0)
        if actual_colorant > actual_total:
            raise ApiError(400, "实称色料重不能超过实称总重")
        db = get_db()
        with tx(db):
            barrel = require_open_barrel(db)
            item = db.execute(
                """
                SELECT pi.*, b.code AS bag_code FROM plan_items pi
                JOIN plans p ON p.id = pi.plan_id JOIN bags b ON b.id = pi.bag_id
                WHERE pi.id = ? AND p.barrel_id = ?
                """,
                (item_id, barrel["id"]),
            ).fetchone()
            if item is None:
                raise ApiError(404, "方案条目不存在")
            if item["state"] == "reported":
                if (item["actual_total"] == actual_total
                        and item["actual_colorant"] == actual_colorant):
                    return jsonify(ok=True, duplicate=True,
                                   message="重报已忽略，只记账一次",
                                   total_weight=barrel["total_weight"],
                                   colorant_weight=barrel["colorant_weight"])
                raise ApiError(409, "该袋已上报，重报数值不一致，已拒绝")
            if item["station_id"] is not None:
                raise ApiError(409, "新流程袋请在工位上凭许可倒入，不走补报接口")
            if item["state"] != "picked":
                raise ApiError(409, "该袋尚未领用，不能上报")
            db.execute(
                "UPDATE plan_items SET state = 'reported', actual_total = ?, "
                "actual_colorant = ?, reported_at = datetime('now') WHERE id = ?",
                (actual_total, actual_colorant, item_id),
            )
            db.execute("UPDATE bags SET state = 'reported' WHERE id = ?", (item["bag_id"],))
            db.execute(
                "UPDATE barrels SET total_weight = total_weight + ?, "
                "colorant_weight = colorant_weight + ? WHERE id = ?",
                (actual_total, actual_colorant, barrel["id"]),
            )
            left = db.execute(
                "SELECT COUNT(*) AS n FROM plan_items WHERE plan_id = ? AND state != 'reported'",
                (item["plan_id"],),
            ).fetchone()["n"]
            if left == 0:
                db.execute(
                    "UPDATE plans SET status = 'completed' WHERE id = ?", (item["plan_id"],))
            new_total = barrel["total_weight"] + actual_total
            new_color = barrel["colorant_weight"] + actual_colorant
        return jsonify(ok=True, duplicate=False,
                       total_weight=new_total, colorant_weight=new_color)

    # ---------- 封桶（工位清空、方案报完、配比达标、不超限） ----------

    @app.post("/api/seal")
    def api_seal():
        db = get_db()
        with tx(db):
            barrel = current_barrel(db)
            if barrel is None:
                raise ApiError(409, "尚未建桶")
            if barrel["status"] == "SEALED":
                return jsonify(ok=True, seal_token=barrel["seal_token"],
                               sealed_at=barrel["sealed_at"], duplicate=True)
            active = active_work_items(db, barrel["id"])
            if active:
                codes = "、".join(r["bag_code"] for r in active)
                raise ApiError(409, f"工位上还有未倒/未退的袋（{codes}），两工位清空后才能封桶")
            plan = active_plan(db, barrel["id"])
            if plan is not None:
                waiting = db.execute(
                    "SELECT COUNT(*) AS n FROM plan_items WHERE plan_id = ? AND state != 'reported'",
                    (plan["id"],),
                ).fetchone()["n"]
                if waiting:
                    raise ApiError(409, "方案袋尚未全部入桶，不能封桶")
            if 100 * barrel["colorant_weight"] != barrel["target_percent"] * barrel["total_weight"]:
                raise ApiError(409, "实际配比未达标，请补配（重新计算方案）")
            if barrel["total_weight"] > barrel["weight_cap"]:
                raise ApiError(409, "总重超限，不能封桶")
            token = f"QG-{barrel['id']:04d}-{secrets.token_hex(3).upper()}"
            db.execute(
                "UPDATE barrels SET status = 'SEALED', seal_token = ?, "
                "sealed_at = datetime('now') WHERE id = ?",
                (token, barrel["id"]),
            )
        return jsonify(ok=True, seal_token=token)

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
