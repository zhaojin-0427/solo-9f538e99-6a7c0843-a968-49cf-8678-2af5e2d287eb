const $ = (sel) => document.querySelector(sel);

function showMsg(text, isError) {
  const el = $("#msg");
  el.textContent = text;
  el.className = "msg " + (isError ? "err" : "ok");
  el.hidden = false;
  clearTimeout(showMsg._t);
  showMsg._t = setTimeout(() => { el.hidden = true; }, 6000);
}

async function api(path, body) {
  const opt = body === undefined
    ? {}
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const resp = await fetch(path, opt);
  const data = await resp.json().catch(() => ({ ok: false, error: "响应解析失败" }));
  if (!resp.ok || data.ok === false) {
    throw new Error(data.error || `请求失败（${resp.status}）`);
  }
  return data;
}

const BAG_STATE = {
  available: "在库", planned: "已入方案", picked: "工位称重中",
  permitted: "已获准待倒", reported: "已入桶",
};
const ITEM_STATE = {
  waiting: "待领", picked: "称重中", permitted: "已获准待倒", reported: "已入桶",
};

function stationBodyHtml(s, paused, sealed) {
  if (!s.busy) {
    return `
      <p class="muted">工位空闲，可从当前方案领一袋。</p>
      <button data-act="pick" data-station="${s.id}" ${paused || sealed ? "disabled" : ""}>
        领下一袋
      </button>`;
  }
  const it = s.item;
  const weighed = it.actual_total !== null;
  if (it.state === "picked") {
    return `
      <table class="kv">
        <tr><th>袋号</th><td>${it.code}（第 ${it.seq} 袋，标称 ${it.nominal_total} 克 / 色料 ${it.nominal_colorant} 克）</td></tr>
        <tr><th>实称登记</th><td>${weighed
          ? `${it.actual_total} 克 / 色料 ${it.actual_colorant} 克（可重新录入覆盖）`
          : '<span class="muted">尚未录入</span>'}</td></tr>
      </table>
      <form class="grid-form" data-act="weigh" data-station="${s.id}">
        <label>实称总重（克）<input name="actual_total" type="number" min="1" step="1" required
          value="${weighed ? it.actual_total : ""}"></label>
        <label>实称色料重（克）<input name="actual_colorant" type="number" min="0" step="1" required
          value="${weighed ? it.actual_colorant : ""}"></label>
        <button type="submit">登记实称</button>
      </form>
      <div class="btn-row">
        <button data-act="permit" data-station="${s.id}" ${(!weighed || paused || sealed) ? "disabled" : ""}>
          申请投料许可
        </button>
        <button class="ghost" data-act="return" data-station="${s.id}">退袋</button>
      </div>`;
  }
  // permitted：已获准待倒
  return `
    <table class="kv">
      <tr><th>袋号</th><td>${it.code}（第 ${it.seq} 袋）</td></tr>
      <tr><th>登记实称</th><td>${it.actual_total} 克 / 色料 ${it.actual_colorant} 克（已锁定）</td></tr>
      <tr><th>投料许可</th><td class="seal">${it.permit_token}</td></tr>
      <tr><th>许可时间</th><td>${it.permitted_at || ""}</td></tr>
    </table>
    <div class="btn-row">
      <button data-act="pour" data-station="${s.id}" data-token="${it.permit_token}" ${sealed ? "disabled" : ""}>
        凭许可倒入入桶
      </button>
      <button class="ghost" data-act="return" data-station="${s.id}">没倒，退袋</button>
    </div>`;
}

async function refresh() {
  const st = await api("/api/state");
  const barrel = st.barrel;

  $("#new-barrel-card").hidden = !!(barrel && barrel.status === "OPEN");
  const open = barrel && barrel.status === "OPEN";
  $("#bags-card").hidden = !open;
  $("#plan-card").hidden = !open;
  $("#seal-card").hidden = !barrel;
  $("#station-1-card").hidden = !open;
  $("#station-2-card").hidden = !open;
  $("#legacy-card").hidden = !open;
  $("#log-card").hidden = !barrel || st.reported_log.length === 0;

  const banner = $("#pause-banner");
  if (st.paused) {
    banner.textContent = "⏸ " + st.paused;
    banner.hidden = false;
  } else {
    banner.hidden = true;
  }

  if (!barrel) {
    $("#barrel-info").innerHTML = "<p>尚未建桶。</p>";
    return;
  }

  const sealed = barrel.status === "SEALED";
  const pct = barrel.current_percent === null ? "—" : barrel.current_percent + "%";
  $("#barrel-info").innerHTML = `
    <table class="kv">
      <tr><th>状态</th><td>${sealed ? "已封桶" : "调配中"}</td></tr>
      <tr><th>桶内总重</th><td>${barrel.total_weight} 克（上限 ${barrel.weight_cap} 克）</td></tr>
      <tr><th>已获准未入账预留</th><td>${st.reserved_weight} 克（当前还可放行容量 ${st.free_capacity} 克）</td></tr>
      <tr><th>色料重</th><td>${barrel.colorant_weight} 克</td></tr>
      <tr><th>当前色料比</th><td>${pct}（目标 ${barrel.target_percent}%，${barrel.ratio_ok ? "已达标" : "未达标"}）</td></tr>
      ${barrel.seal_token ? `<tr><th>合格签</th><td class="seal">${barrel.seal_token}</td></tr>` : ""}
    </table>`;

  $("#bags-stats").textContent = `（${st.bag_count}/28 袋，合计 ${st.bag_weight_sum}/10000 克）`;
  $("#bags-table tbody").innerHTML = st.bags.map(b => `
    <tr>
      <td>${b.code}</td><td>${b.total_weight}</td><td>${b.colorant_weight}</td>
      <td>${BAG_STATE[b.state] || b.state}</td>
      <td>${b.state === "available" ? `<button data-del="${b.id}">删除</button>` : ""}</td>
    </tr>`).join("");
  document.querySelectorAll("[data-del]").forEach(btn => {
    btn.onclick = async () => {
      try {
        await api(`/api/bags/${btn.dataset.del}/delete`, {});
        showMsg("已删除；新领袋和新许可暂停，待工位清空后重算方案", false);
      } catch (e) { showMsg(e.message, true); }
      refresh();
    };
  });

  const plan = st.plan;
  if (plan) {
    const done = plan.items.filter(i => i.state === "reported").length;
    const activeCnt = plan.items.filter(i => i.state !== "reported").length;
    $("#plan-info").innerHTML = `
      <p>方案 #${plan.id}：增重 ${plan.added_weight} 克，共 ${plan.items.length} 袋，
         已入桶 ${done} 袋，未完成 ${activeCnt} 袋。</p>
      <ol>${plan.items.map(i => `
        <li>袋 ${i.code}（标称 ${i.total_weight} 克 / 色料 ${i.colorant_weight} 克）— ${ITEM_STATE[i.state] || i.state}
          ${i.station_id ? `（${i.station_id} 号工位）` : ""}
          ${i.state === "reported" ? `（实称 ${i.actual_total} 克 / ${i.actual_colorant} 克）` : ""}
          ${i.permit_token ? ` 许可 ${i.permit_token}` : ""}</li>`).join("")}
      </ol>`;
  } else {
    $("#plan-info").innerHTML = "<p class='muted'>尚无方案，请点击“计算 / 重算方案”。</p>";
  }

  for (const s of st.stations) {
    $(`#station-${s.id}-badge`).textContent = s.busy
      ? (s.item.state === "permitted" ? "已获准待倒" : "称重中")
      : "空闲";
    $(`#station-${s.id}-badge`).className = "badge " + (s.busy ? "busy" : "idle");
    $(`#station-${s.id}-body`).innerHTML = stationBodyHtml(s, !!st.paused, sealed);
  }

  // 旧流程待报袋（旧库迁移来的、无工位的 picked 条目）
  const legacy = st.legacy_pending;
  $("#legacy-info").innerHTML = legacy
    ? `<p class="warn">旧库待报袋：袋 ${legacy.code}（条目 #${legacy.item_id}），沿原流程实称补报。</p>`
    : "<p class='muted'>无旧流程待报袋。</p>";
  $("#legacy-form").hidden = !legacy;
  $("#legacy-form").dataset.itemId = legacy ? legacy.item_id : "";

  $("#seal-info").innerHTML = barrel.seal_token
    ? `<p class="seal">已封桶，合格签：${barrel.seal_token}（${barrel.sealed_at}）</p>` : "";

  $("#log-table tbody").innerHTML = st.reported_log.map(r => `
    <tr><td>${r.code}</td><td>${r.actual_total}</td><td>${r.actual_colorant}</td>
    <td>${r.permit_token || "—（旧流程补报）"}</td><td>${r.reported_at}</td></tr>`).join("");
}

// ---------- 事件委托：两个工位的全部操作 ----------

document.body.addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const station = btn.dataset.station;
  const act = btn.dataset.act;
  btn.disabled = true;
  try {
    if (act === "pick") {
      const r = await api(`/api/stations/${station}/pick`, {});
      showMsg(`${station} 号工位领到袋 ${r.code}（标称 ${r.nominal_total} 克 / 色料 ${r.nominal_colorant} 克）`, false);
    } else if (act === "permit") {
      const r = await api(`/api/stations/${station}/permit`, {});
      showMsg(r.duplicate ? `取回原许可号：${r.permit_token}` : `投料许可已发：${r.permit_token}`, false);
    } else if (act === "pour") {
      const r = await api(`/api/stations/${station}/pour`, { permit_token: btn.dataset.token });
      showMsg(r.duplicate ? "该许可已倒过，重报只记账一次"
        : `袋 ${r.code} 已按登记实称入桶，桶内总重 ${r.total_weight} 克`, false);
    } else if (act === "return") {
      const r = await api(`/api/stations/${station}/return`, {});
      showMsg(`袋 ${r.code} 已退回，工位与预留容量已释放`, false);
    }
  } catch (err) { showMsg(err.message, true); }
  refresh();
});

document.body.addEventListener("submit", async (e) => {
  const form = e.target.closest("form[data-act]");
  if (!form) return;
  e.preventDefault();
  const station = form.dataset.act === "weigh" ? form.dataset.station : null;
  try {
    if (form.dataset.act === "weigh") {
      await api(`/api/stations/${station}/weigh`, {
        actual_total: +form.actual_total.value,
        actual_colorant: +form.actual_colorant.value,
      });
      showMsg("实称已登记，可申请投料许可", false);
    }
  } catch (err) { showMsg(err.message, true); }
  refresh();
});

// ---------- 建桶 / 录袋 / 方案 / 封桶 / 旧流程补报 ----------

$("#barrel-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/api/barrel", {
      total_weight: +f.total_weight.value,
      colorant_weight: +f.colorant_weight.value,
      weight_cap: +f.weight_cap.value,
      target_percent: +f.target_percent.value,
    });
    showMsg("建桶成功", false); f.reset();
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#bag-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/api/bags", {
      code: f.code.value,
      total_weight: +f.total_weight.value,
      colorant_weight: +f.colorant_weight.value,
    });
    showMsg("已录入；余袋目录变化，新领袋/新许可暂停至重算方案", false); f.reset();
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#plan-btn").onclick = async () => {
  try {
    const r = await api("/api/plan", {});
    showMsg(`方案已生成：增重 ${r.added_weight} 克，袋号 ${r.bag_codes.join("、") || "（无需加袋）"}`, false);
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#seal-btn").onclick = async () => {
  try {
    const r = await api("/api/seal", {});
    showMsg(`封桶完成，合格签：${r.seal_token}`, false);
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#legacy-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    const r = await api("/api/report", {
      item_id: +f.dataset.itemId,
      actual_total: +f.actual_total.value,
      actual_colorant: +f.actual_colorant.value,
    });
    showMsg(r.duplicate ? "重报已忽略，只记账一次" : "旧流程待报袋已补报入账", false);
    f.reset();
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

refresh();
// 两窗口并行操作时，每 2 秒自动同步工位与许可状态；
// 正在输入/聚焦按钮时跳过本轮，避免打断录入
setInterval(() => {
  const el = document.activeElement;
  if (el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "BUTTON")) {
    return;
  }
  refresh();
}, 2000);
