import os
import sqlite3
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "glaze.db")


@pytest.fixture()
def client(db_path):
    return create_app({"DATABASE": db_path, "TESTING": True}).test_client()


# ---------- 小助手 ----------

def make_barrel(c, total=1000, colorant=50, cap=2000, target=10):
    r = c.post("/api/barrel", json={
        "total_weight": total, "colorant_weight": colorant,
        "weight_cap": cap, "target_percent": target})
    assert r.status_code == 200, r.get_json()


def add_bag(c, code, w, col):
    r = c.post("/api/bags", json={"code": code, "total_weight": w, "colorant_weight": col})
    assert r.status_code == 200, r.get_json()


def plan(c):
    return c.post("/api/plan", json={})


def pick(c, station):
    return c.post(f"/api/stations/{station}/pick", json={})


def weigh(c, station, item_id, total, colorant):
    return c.post(f"/api/stations/{station}/weigh", json={
        "item_id": item_id, "actual_total": total, "actual_colorant": colorant})


def permit(c, station):
    return c.post(f"/api/stations/{station}/permit", json={})


def pour(c, station, token):
    return c.post(f"/api/stations/{station}/pour", json={"permit_token": token})


def return_bag(c, station):
    return c.post(f"/api/stations/{station}/return", json={})


def seal(c):
    return c.post("/api/seal", json={})


def setup_demo(c):
    """偏差补配演示数据：目标 10%，桶 1000/50，上限 2000。方案应选 X+Y（300 克）。"""
    make_barrel(c)
    for code, w, col in [("X", 100, 40), ("Y", 200, 40), ("Z", 600, 110),
                         ("N1", 70, 5), ("N2", 30, 2), ("N3", 45, 7), ("N4", 10, 3)]:
        add_bag(c, code, w, col)


def do_pick_weigh_permit(c, station, total=None, colorant=None):
    """领袋 -> 按标称（或指定值）称重 -> 申请许可，返回 (item_id, token)。"""
    r = pick(c, station)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    item_id = body["item_id"]
    wt = body["nominal_total"] if total is None else total
    col = body["nominal_colorant"] if colorant is None else colorant
    assert weigh(c, station, item_id, wt, col).status_code == 200
    r = permit(c, station)
    assert r.status_code == 200, r.get_json()
    return item_id, r.get_json()["permit_token"], body["code"]


# ---------- 主流程：双工位并行 + 偏差补配 + 封桶 ----------

def test_full_workflow_two_stations_with_deviation_and_replan(client):
    setup_demo(client)
    r = plan(client)
    assert r.status_code == 200 and r.get_json()["ok"]
    assert r.get_json()["added_weight"] == 300
    assert sorted(r.get_json()["bag_codes"]) == ["X", "Y"]

    # 两个工位各领一袋，互不等待
    r1 = pick(client, 1)
    assert r1.status_code == 200 and r1.get_json()["code"] == "X"
    r2 = pick(client, 2)
    assert r2.status_code == 200 and r2.get_json()["code"] == "Y"
    item_x, item_y = r1.get_json()["item_id"], r2.get_json()["item_id"]

    # 工位被占用，不能再领
    assert pick(client, 1).status_code == 409
    assert pick(client, 2).status_code == 409

    # 未录实称不能申请许可
    assert permit(client, 1).status_code == 409

    # 1 号工位实称有偏差（色料 38），2 号工位按标称
    assert weigh(client, 1, item_x, 100, 38).status_code == 200
    assert weigh(client, 2, item_y, 200, 40).status_code == 200

    rp1 = permit(client, 1)
    assert rp1.status_code == 200 and rp1.get_json()["permit_token"].startswith("TK-")
    token_x = rp1.get_json()["permit_token"]
    rp2 = permit(client, 2)
    token_y = rp2.get_json()["permit_token"]

    # 待倒袋重复申请许可：取回原许可号（幂等）
    r = permit(client, 1)
    assert r.status_code == 200 and r.get_json()["duplicate"] is True
    assert r.get_json()["permit_token"] == token_x

    # 许可锁定后不能再改实称
    assert weigh(client, 1, item_x, 100, 37).status_code == 409

    # 凭许可倒入；重报（同许可号）只记一次
    r = pour(client, 1, token_x)
    assert r.status_code == 200 and r.get_json()["total_weight"] == 1100
    assert r.get_json()["colorant_weight"] == 88
    r = pour(client, 1, token_x)
    assert r.status_code == 200 and r.get_json()["duplicate"] is True
    assert r.get_json()["total_weight"] == 1100

    # 1 号工位已空，可立即领下一袋；2 号工位仍可独立倒入，无需等待
    r = pour(client, 2, token_y)
    assert r.status_code == 200
    st = client.get("/api/state").get_json()
    assert st["barrel"]["total_weight"] == 1300
    assert st["barrel"]["colorant_weight"] == 128
    assert all(not s["busy"] for s in st["stations"])
    assert st["barrel"]["ratio_ok"] is False

    # 偏差导致配比未达标：封桶被拒
    r = seal(client)
    assert r.status_code == 409 and "配比未达标" in r.get_json()["error"]

    # 补配：用余袋重算，应得 N4（增重 10）
    r = plan(client)
    assert r.status_code == 200 and r.get_json()["bag_codes"] == ["N4"]
    _, token_n4, _ = do_pick_weigh_permit(client, 1)
    r = pour(client, 1, token_n4)
    assert r.status_code == 200

    # 全部报完、配比达标、总重未超限：发合格签并封桶
    r = seal(client)
    assert r.status_code == 200
    token = r.get_json()["seal_token"]
    assert token.startswith("QG-")
    r = seal(client)  # 重复封桶幂等，签号不变
    assert r.status_code == 200 and r.get_json()["seal_token"] == token

    st = client.get("/api/state").get_json()
    assert st["barrel"]["status"] == "SEALED"
    assert st["barrel"]["total_weight"] == 1310
    assert st["barrel"]["colorant_weight"] == 131
    assert st["barrel"]["ratio_ok"] is True
    # 封桶后拒绝再操作
    assert pick(client, 1).status_code == 409
    assert plan(client).status_code == 409
    assert client.post("/api/bags", json={"code": "L8", "total_weight": 1, "colorant_weight": 0}).status_code == 409


# ---------- 并行放行：容量预留校验 ----------

def test_parallel_permits_capacity_reservation(client, db_path):
    # 桶 1000/90（need=1000），每袋 d=500：方案取两袋（共 200 克）。
    # 计划阶段上限 1200 可解；随后收紧到 1150，第一张许可后第二张必被容量挡住
    make_barrel(client, total=1000, colorant=90, cap=1200, target=10)
    add_bag(client, "A", 100, 15)
    add_bag(client, "B", 100, 15)
    add_bag(client, "C", 100, 15)
    r = plan(client)
    assert r.get_json()["ok"] and len(r.get_json()["bag_codes"]) == 2

    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE barrels SET weight_cap = 1150")
    conn.commit()
    conn.close()

    _, token_a, _ = do_pick_weigh_permit(client, 1, total=100, colorant=15)
    st = client.get("/api/state").get_json()
    assert st["reserved_weight"] == 100
    assert st["free_capacity"] == 50

    r = pick(client, 2)
    assert r.status_code == 200  # 领袋不受容量限制
    item_b = r.get_json()["item_id"]
    assert weigh(client, 2, item_b, 100, 15).status_code == 200
    r = permit(client, 2)  # 1000 + 100(预留) + 100 = 1200 > 1150
    assert r.status_code == 409 and "容量不足" in r.get_json()["error"]

    # 第一张许可仍可正常倒入
    r = pour(client, 1, token_a)
    assert r.status_code == 200 and r.get_json()["total_weight"] == 1100

    # 2 号工位此时仍称重中，重算/封桶都被挡住（工位未清空）
    assert plan(client).status_code == 409
    assert seal(client).status_code == 409


def test_rejected_then_returned_then_allowed(client, db_path):
    # “退袋后再放行”：B 先被容量挡住，A 退袋释放预留后 B 拿到许可
    make_barrel(client, total=1000, colorant=90, cap=1200, target=10)
    add_bag(client, "A", 100, 15)
    add_bag(client, "B", 100, 15)
    assert plan(client).get_json()["ok"]

    _, token_a, _ = do_pick_weigh_permit(client, 1, total=100, colorant=15)
    r = pick(client, 2)
    item_b = r.get_json()["item_id"]
    assert weigh(client, 2, item_b, 100, 15).status_code == 200

    # 上限收紧到 1150：1000 + 预留100 + 本袋100 = 1200 超限，B 被拒
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE barrels SET weight_cap = 1150")
    conn.commit()
    conn.close()
    r = permit(client, 2)
    assert r.status_code == 409 and "容量不足" in r.get_json()["error"]

    # 1 号工位退袋 -> 预留清零 -> 2 号工位许可通过（1000+0+100=1100 ≤ 1150）
    r = return_bag(client, 1)
    assert r.status_code == 200 and r.get_json()["code"] == "A"
    st = client.get("/api/state").get_json()
    assert st["reserved_weight"] == 0
    assert st["stations"][0]["busy"] is False

    r = permit(client, 2)
    assert r.status_code == 200
    token_b = r.get_json()["permit_token"]
    r = pour(client, 2, token_b)
    assert r.status_code == 200 and r.get_json()["total_weight"] == 1100

    # A 退回后变为待领，可在 1 号工位重新领取并办理
    r = pick(client, 1)
    assert r.status_code == 200 and r.get_json()["code"] == "A"


def test_capacity_blocks_when_tightened(db_path, client):
    # 用数据库直接收紧上限，验证 桶内+预留+本袋>上限 的硬性拦截
    make_barrel(client, total=1000, colorant=90, cap=1200, target=10)
    add_bag(client, "A", 100, 15)
    add_bag(client, "B", 100, 15)
    assert plan(client).get_json()["ok"]
    _, token_a, _ = do_pick_weigh_permit(client, 1, total=100, colorant=15)

    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE barrels SET weight_cap = 1150")
    conn.commit()
    conn.close()

    r = pick(client, 2)
    item_b = r.get_json()["item_id"]
    assert weigh(client, 2, item_b, 100, 15).status_code == 200
    r = permit(client, 2)
    assert r.status_code == 409 and "1200" in r.get_json()["error"]

    # 已发的许可仍然有效，可以倒入
    r = pour(client, 1, token_a)
    assert r.status_code == 200 and r.get_json()["total_weight"] == 1100


# ---------- 退袋：释放工位与预留容量 ----------

def test_return_picked_bag_frees_station(client):
    setup_demo(client)
    assert plan(client).get_json()["ok"]
    r = pick(client, 1)
    item_id = r.get_json()["item_id"]
    assert weigh(client, 1, item_id, 100, 40).status_code == 200
    assert return_bag(client, 1).status_code == 200

    st = client.get("/api/state").get_json()
    assert st["stations"][0]["busy"] is False
    plan_item = next(i for i in st["plan"]["items"] if i["item_id"] == item_id)
    assert plan_item["state"] == "waiting"
    assert plan_item["actual_total"] is None
    # 退回后可重新领取（同袋回到方案队列）
    r = pick(client, 1)
    assert r.status_code == 200 and r.get_json()["item_id"] == item_id


def test_return_permitted_bag_releases_reservation(client):
    setup_demo(client)
    assert plan(client).get_json()["ok"]
    _, token, code = do_pick_weigh_permit(client, 1)
    st = client.get("/api/state").get_json()
    assert st["reserved_weight"] == 100
    r = return_bag(client, 1)
    assert r.status_code == 200 and r.get_json()["code"] == code
    st = client.get("/api/state").get_json()
    assert st["reserved_weight"] == 0
    assert st["stations"][0]["busy"] is False
    # 退回后许可作废：用旧许可号倒入应 404
    assert pour(client, 1, token).status_code == 404


def test_cannot_return_empty_station(client):
    setup_demo(client)
    assert plan(client).get_json()["ok"]
    assert return_bag(client, 1).status_code == 409


def test_pour_from_other_window_frees_holding_station(client):
    # 许可号是全局凭证：在 2 号窗口提交 1 号工位持有袋的许可，
    # 倒入成功且 1 号工位被释放（不允许留下悬空占用）
    setup_demo(client)
    assert plan(client).get_json()["ok"]
    r = pick(client, 1)
    item_id = r.get_json()["item_id"]
    assert weigh(client, 1, item_id, 100, 40).status_code == 200
    token = permit(client, 1).get_json()["permit_token"]
    r = pour(client, 2, token)  # 从另一工位窗口提交许可
    assert r.status_code == 200 and r.get_json()["total_weight"] == 1100
    st = client.get("/api/state").get_json()
    assert all(not s["busy"] for s in st["stations"])


# ---------- 增删余袋：暂停新领袋/新许可，已发许可仍可用 ----------

def test_catalog_change_pauses_pick_and_permit_but_permit_holds(client):
    setup_demo(client)
    assert plan(client).get_json()["ok"]
    _, token_x, _ = do_pick_weigh_permit(client, 1)  # X 按标称 100/40
    r = pick(client, 2)
    item_y = r.get_json()["item_id"]
    assert weigh(client, 2, item_y, 200, 40).status_code == 200

    add_bag(client, "EXTRA", 50, 5)   # 中性袋 d=0，仅触发目录变化
    add_bag(client, "FIX", 200, 40)   # 与 Y 同规格，保证重算仍有解
    st = client.get("/api/state").get_json()
    assert st["paused"] is not None

    # 新领袋暂停（1 号工位还占着 X，先报占用；倒入清空后再领即报暂停）
    r = pour(client, 1, token_x)
    assert r.status_code == 200
    r = pick(client, 1)
    assert r.status_code == 409 and "暂停" in r.get_json()["error"]
    # 新许可暂停（2 号工位的 Y 还在称重）
    r = permit(client, 2)
    assert r.status_code == 409 and "暂停" in r.get_json()["error"]
    # 称重中的袋仍可退袋
    assert return_bag(client, 2).status_code == 200

    # 两工位清空后重算：按当前目录刷新快照、解除暂停（FIX 保证有解）
    r = plan(client)
    assert r.status_code == 200 and r.get_json()["ok"]
    st = client.get("/api/state").get_json()
    assert st["paused"] is None
    # 恢复后可正常领袋
    r = pick(client, 1)
    assert r.status_code == 200


# ---------- 重启后从原工位接着办 ----------

def test_restart_resumes_at_same_station(db_path):
    c1 = create_app({"DATABASE": db_path, "TESTING": True}).test_client()
    setup_demo(c1)
    assert plan(c1).get_json()["ok"]
    r = pick(c1, 2)  # 2 号工位领袋
    assert r.status_code == 200
    item_id = r.get_json()["item_id"]
    assert weigh(c1, 2, item_id, 100, 40).status_code == 200
    r = permit(c1, 2)
    token = r.get_json()["permit_token"]

    # 模拟重启：同一数据库文件新建应用实例
    c2 = create_app({"DATABASE": db_path, "TESTING": True}).test_client()
    st = c2.get("/api/state").get_json()
    s2 = next(s for s in st["stations"] if s["id"] == 2)
    assert s2["busy"] is True
    assert s2["item"]["item_id"] == item_id
    assert s2["item"]["permit_token"] == token
    assert s2["item"]["actual_total"] == 100
    s1 = next(s for s in st["stations"] if s["id"] == 1)
    assert s1["busy"] is False

    # 接着凭许可倒入
    r = pour(c2, 2, token)
    assert r.status_code == 200 and r.get_json()["total_weight"] == 1100


# ---------- 旧库迁移：待报袋沿原 /api/report 流程补报 ----------

def test_legacy_db_pending_bag_backfill(db_path):
    # 先在新结构上造一个正常方案并领袋
    c1 = create_app({"DATABASE": db_path, "TESTING": True}).test_client()
    setup_demo(c1)
    assert plan(c1).get_json()["ok"]
    r = pick(c1, 1)
    item_id = r.get_json()["item_id"]

    # 模拟旧库：抹掉工位/许可字段并释放工位占用，恢复成旧版“已领待报”形态
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE plan_items SET station_id = NULL, permit_token = NULL, "
                 "permitted_at = NULL WHERE id = ?", (item_id,))
    conn.execute("UPDATE stations SET current_item_id = NULL")
    conn.commit()
    conn.close()

    c2 = create_app({"DATABASE": db_path, "TESTING": True}).test_client()
    st = c2.get("/api/state").get_json()
    assert st["legacy_pending"] is not None
    assert st["legacy_pending"]["item_id"] == item_id
    # 两工位均空闲（旧待报袋不占工位）
    assert all(not s["busy"] for s in st["stations"])

    # 旧接口补报
    r = c2.post("/api/report", json={
        "item_id": item_id, "actual_total": 100, "actual_colorant": 40})
    assert r.status_code == 200 and r.get_json()["total_weight"] == 1100
    # 同值重报只记一次，异值重报拒绝
    r = c2.post("/api/report", json={
        "item_id": item_id, "actual_total": 100, "actual_colorant": 40})
    assert r.get_json()["duplicate"] is True
    r = c2.post("/api/report", json={
        "item_id": item_id, "actual_total": 100, "actual_colorant": 41})
    assert r.status_code == 409
    # 新流程袋不能走旧接口
    st = c2.get("/api/state").get_json()
    assert st["legacy_pending"] is None


def test_legacy_report_rejects_new_flow_item(client):
    setup_demo(client)
    assert plan(client).get_json()["ok"]
    r = pick(client, 1)
    item_id = r.get_json()["item_id"]
    assert weigh(client, 1, item_id, 100, 40).status_code == 200
    r = client.post("/api/report", json={
        "item_id": item_id, "actual_total": 100, "actual_colorant": 40})
    assert r.status_code == 409 and "工位" in r.get_json()["error"]


# ---------- 封桶前置条件 ----------

def test_seal_blocked_while_stations_busy(client):
    setup_demo(client)
    assert plan(client).get_json()["ok"]
    r = seal(client)  # 方案袋未全部入桶
    assert r.status_code == 409 and "尚未全部入桶" in r.get_json()["error"]
    pick(client, 1)
    r = seal(client)  # 工位有袋
    assert r.status_code == 409 and "工位" in r.get_json()["error"]


def test_already_on_target_seals_directly(client):
    make_barrel(client, total=1000, colorant=100, target=10)  # 已在目标比例
    r = plan(client)
    assert r.get_json()["ok"] and r.get_json()["added_weight"] == 0
    r = seal(client)
    assert r.status_code == 200 and r.get_json()["seal_token"]


# ---------- 无解 / 录入约束 ----------

def test_no_solution_message(client):
    make_barrel(client, total=1000, colorant=90, target=10)  # 还需 d=+1000
    add_bag(client, "A", 100, 0)  # d = -1000，方向相反
    r = plan(client)
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is False and "无解" in body["error"]


def test_bag_count_and_weight_limits(client):
    make_barrel(client, cap=50000)
    for i in range(28):
        add_bag(client, f"B{i:02d}", 350, 30)
    r = client.post("/api/bags", json={"code": "B28", "total_weight": 1, "colorant_weight": 0})
    assert r.status_code == 409 and "28" in r.get_json()["error"]


def test_bag_total_weight_limit(client):
    make_barrel(client, cap=50000)
    add_bag(client, "BIG", 9500, 100)
    r = client.post("/api/bags", json={"code": "OVER", "total_weight": 501, "colorant_weight": 0})
    assert r.status_code == 409 and "10000" in r.get_json()["error"]


def test_input_validation(client):
    make_barrel(client)
    r = client.post("/api/bags", json={"code": "F", "total_weight": 10.5, "colorant_weight": 1})
    assert r.status_code == 400
    r = client.post("/api/bags", json={"code": "F", "total_weight": 10, "colorant_weight": 11})
    assert r.status_code == 400
    r = client.post("/api/barrel", json={
        "total_weight": 100, "colorant_weight": 200, "weight_cap": 500, "target_percent": 10})
    assert r.status_code == 400
    r = client.post("/api/barrel", json={
        "total_weight": 100, "colorant_weight": 20, "weight_cap": 500, "target_percent": 10.5})
    assert r.status_code == 400


def test_weigh_validation_and_station_guard(client):
    setup_demo(client)
    assert plan(client).get_json()["ok"]
    # 空工位不能称重
    assert weigh(client, 1, 999, 100, 10).status_code == 409
    r = pick(client, 1)
    item_id = r.get_json()["item_id"]
    # 色料超过总重
    assert weigh(client, 1, item_id, 100, 101).status_code == 400
    # 非整数
    assert weigh(client, 1, item_id, 100.5, 10).status_code == 400
    # 不存在的工位
    assert client.post("/api/stations/3/pick", json={}).status_code == 404


# ---------- 并发：两线程同时申请许可，写事务串行不超发 ----------

def test_concurrent_permit_requests_serialized(client, db_path):
    make_barrel(client, total=1000, colorant=90, cap=1200, target=10)
    add_bag(client, "A", 100, 15)
    add_bag(client, "B", 100, 15)
    add_bag(client, "C", 100, 15)
    assert len(plan(client).get_json()["bag_codes"]) == 2

    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE barrels SET weight_cap = 1150")
    conn.commit()
    conn.close()

    r = pick(client, 1)
    item_a = r.get_json()["item_id"]
    weigh(client, 1, item_a, 100, 15)
    r = pick(client, 2)
    item_b = r.get_json()["item_id"]
    weigh(client, 2, item_b, 100, 15)

    results = []
    barrier = threading.Barrier(2)

    def ask(station):
        barrier.wait()
        results.append(permit(client, station).status_code)

    t1 = threading.Thread(target=ask, args=(1,))
    t2 = threading.Thread(target=ask, args=(2,))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert sorted(results) == [200, 409]  # 恰好一张许可，绝不超发
    st = client.get("/api/state").get_json()
    assert st["reserved_weight"] == 100
