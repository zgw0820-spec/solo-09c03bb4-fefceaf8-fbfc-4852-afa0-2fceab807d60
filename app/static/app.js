/* 值班台换订控制台前端：原生 JS，无构建步骤。 */
"use strict";

const $ = (id) => document.getElementById(id);

const state = {
  sample: { old_sites: ["EAST", "RIVERSIDE"], new_sites: ["RIVERSIDE", "WEST"], overlap_sites: ["RIVERSIDE"] },
  reassignAlertNo: null,
  dsSiteOptions: [],
};

/* ---------------- 工具 ---------------- */

function esc(v) {
  if (v === null || v === undefined) return "";
  return String(v)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function fmtTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return esc(iso);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function severityPill(s) {
  return `<span class="pill ${esc(s)}">${esc(s)}</span>`;
}
function statusPill(s) {
  return `<span class="pill ${esc(s)}">${s === "revoked" ? "revoked 已撤销" : "active 有效"}</span>`;
}
function resultPill(r) {
  return `<span class="pill ${esc(r)}">${r === "committed" ? "已提交" : "失败回滚"}</span>`;
}
function rosterReasonPill(reason) {
  const map = { baseline: "V1 基线", sync: "同步批次", switch: "换订" };
  return `<span class="pill reason-${esc(reason)}">${esc(map[reason] || reason)}</span>`;
}
function changeKindPill(kind) {
  return `<span class="pill ${esc(kind)}">${kind === "enter" ? "进入 enter" : "退出 exit"}</span>`;
}

let toastTimer = null;
function toast(msg, kind = "") {
  const el = $("toast");
  el.textContent = msg;
  el.className = `toast ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 3600);
}

async function api(path, options = {}) {
  const opts = { headers: { "Content-Type": "application/json" }, ...options };
  if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
  let resp;
  try {
    resp = await fetch(path, opts);
  } catch ( networkErr) {
    throw new Error(`网络请求失败：${networkErr.message}`);
  }
  let data = null;
  try { data = await resp.json(); } catch (_) { /* 非 JSON */ }
  if (!resp.ok) {
    const detail = data && data.detail ? data.detail : `HTTP ${resp.status}`;
    const err = new Error(detail);
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

function showResultBox(el, ok, text) {
  el.className = `result-box ${ok ? "ok" : "err"}`;
  el.textContent = text;
}
function hideResultBox(el) { el.className = "result-box hidden"; el.textContent = ""; }

/* ---------------- 健康状态 ---------------- */

async function loadHealth() {
  try {
    const h = await api("/api/health");
    setBadge($("healthSource"), h.source_db.ok ? "ok" : "bad",
      `源库：${h.source_db.ok ? "已连接" : "断开"}`);
    setBadge($("healthDownstream"), h.downstream_db.ok ? "ok" : "bad",
      `下游库：${h.downstream_db.ok ? "已连接" : "断开"}`);
    const s = h.sync || {};
    if (s.running) setBadge($("healthSync"), "warn", "同步：进行中…");
    else if (s.ok === true) setBadge($("healthSync"), "ok", `同步：正常（水位 ${s.cursor ?? 0}）`);
    else if (s.ok === false) setBadge($("healthSync"), "bad", "同步：失败");
    else setBadge($("healthSync"), "muted", "同步：—");
  } catch (_) {
    setBadge($("healthSource"), "bad", "源库：检测失败");
    setBadge($("healthDownstream"), "bad", "下游库：检测失败");
  }
}

function setBadge(el, state, text) {
  el.textContent = text;
  el.classList.remove("ok", "bad", "warn", "badge-muted");
  el.classList.add("badge");
  if (state === "ok") el.classList.add("ok");
  else if (state === "bad") el.classList.add("bad");
  else if (state === "warn") el.classList.add("warn");
  else el.classList.add("badge-muted");
}

/* ---------------- 订阅面板 ---------------- */

async function loadSampleMeta() {
  try {
    const m = await api("/api/meta/sample");
    state.sample = m;
  } catch (_) { /* 用内置默认 */ }
}

async function loadSubscription() {
  const box = $("subPanel");
  try {
    const data = await api("/api/downstream/subscription");
    const sub = data.subscription;
    if (!sub) {
      box.innerHTML = `<div class="empty-row">下游尚无订阅（等待启动播种或调用重置）</div>`;
      return;
    }
    const sites = sub.site_codes || [];
    state.dsSiteOptions = sites;
    const tags = sites.map((s) => {
      const overlap = state.sample.overlap_sites.includes(s) ? " overlap" : "";
      const title = overlap ? ' title="重叠站点：换订前后都在订阅内"' : "";
      return `<span class="site-tag${overlap}"${title}>${esc(s)}</span>`;
    }).join("");
    const counts = (data.site_counts || []).map((c) =>
      `<div class="sub-meta"><div class="v">${c.total}</div><div class="k">${esc(c.site_code)} 告警（有效 ${c.active} / 撤销 ${c.revoked}）</div></div>`
    ).join("");
    box.innerHTML = `
      <div class="sub-row"><span class="k">生效站点</span><div class="site-tags">${tags}</div></div>
      <div class="sub-meta-grid">
        <div class="sub-meta"><div class="v">代次 G${sub.generation}</div><div class="k">subscription.generation</div></div>
        <div class="sub-meta"><div class="v">水位 #${sub.cursor_change_id}</div><div class="k">已消费 source_changes id</div></div>
        <div class="sub-meta"><div class="v">${esc(sub.status)}</div><div class="k">订阅状态</div></div>
      </div>
      ${counts ? `<div class="sub-row" style="margin-top:2px">${counts}</div>` : ""}
      <div class="sub-row"><span class="k">切换时间</span><span>${fmtTime(sub.switched_at || sub.updated_at)}</span></div>
      ${sub.note ? `<div class="sub-row"><span class="k">备注</span><span>${esc(sub.note)}</span></div>` : ""}
    `;
    populateSiteSelect($("dsFilterSite"), sites, "全部站点");
    loadSyncStatus();
  } catch (err) {
    box.innerHTML = `<div class="empty-row" style="color:#b3261e">无法读取下游订阅：${esc(err.message)}</div>`;
  }
}

function populateSiteSelect(selectEl, sites, allLabel) {
  const current = selectEl.value;
  const opts = [`<option value="">${allLabel}</option>`].concat(
    sites.map((s) => `<option value="${esc(s)}">${esc(s)}</option>`)
  );
  selectEl.innerHTML = opts.join("");
  if ([...selectEl.options].some((o) => o.value === current)) selectEl.value = current;
}

async function loadSyncStatus() {
  const box = $("syncStatusBox");
  try {
    const s = await api("/api/sync/status");
    $("syncLastAt").textContent = s.at ? `最近一轮：${fmtTime(s.at)}` : "";
    if (s.running) {
      box.className = "sync-status idle";
      box.textContent = "同步线程正在执行…";
    } else if (s.ok === true) {
      box.className = "sync-status ok";
      box.innerHTML = `最近同步成功：处理变更 <b>${s.processed_changes}</b> 条， upsert <b>${s.upserted}</b>， 越界删除 <b>${s.deleted}</b>， 水位 <b>#${s.cursor ?? 0}</b>（轮询间隔 ${s.interval_seconds}s）`;
    } else if (s.ok === false) {
      box.className = "sync-status err";
      box.textContent = `最近同步失败（后台会继续重试，下游已收到的数据不受影响）：${s.error}`;
    } else {
      box.className = "sync-status idle";
      box.textContent = "同步线程尚未执行过一轮。";
    }
  } catch (err) {
    box.className = "sync-status err";
    box.textContent = `读取同步状态失败：${err.message}`;
  }
}

/* ---------------- 下游告警表 ---------------- */

async function loadDownstream() {
  const tbody = $("dsTbody");
  const params = new URLSearchParams();
  const site = $("dsFilterSite").value;
  const status = $("dsFilterStatus").value;
  const q = $("dsFilterQ").value.trim();
  if (site) params.set("site", site);
  if (status) params.set("status", status);
  if (q) params.set("q", q);
  try {
    const data = await api(`/api/downstream/alerts?${params}`);
    $("dsCount").textContent = data.count;
    if (!data.items.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="8">下游当前订阅范围内没有告警</td></tr>`;
      return;
    }
    tbody.innerHTML = data.items.map((a) => `
      <tr>
        <td><code>${esc(a.alert_no)}</code></td>
        <td><span class="site-tag">${esc(a.site_code)}</span></td>
        <td class="wrap-cell">${esc(a.title)}</td>
        <td>${severityPill(a.severity)}</td>
        <td>${statusPill(a.status)}</td>
        <td>${esc(a.version)}</td>
        <td>${fmtTime(a.source_updated_at)}</td>
        <td>${fmtTime(a.synced_at)}</td>
      </tr>`).join("");
  } catch (err) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="8" style="color:#b3261e">查询下游失败：${esc(err.message)}</td></tr>`;
  }
}

/* ---------------- 源告警表 ---------------- */

async function loadSourceSites() {
  try {
    const data = await api("/api/source/sites");
    populateSiteSelect($("srcFilterSite"), data.sites, "全部站点");
  } catch (_) { /* 忽略 */ }
}

async function loadSource() {
  const tbody = $("srcTbody");
  const params = new URLSearchParams();
  const site = $("srcFilterSite").value;
  const status = $("srcFilterStatus").value;
  const q = $("srcFilterQ").value.trim();
  if (site) params.set("site", site);
  if (status) params.set("status", status);
  if (q) params.set("q", q);
  try {
    const data = await api(`/api/source/alerts?${params}`);
    $("srcCount").textContent = data.count;
    if (!data.items.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="8">源库没有符合条件的告警</td></tr>`;
      return;
    }
    tbody.innerHTML = data.items.map((a) => {
      const revoked = a.status === "revoked";
      return `
      <tr>
        <td><code>${esc(a.alert_no)}</code></td>
        <td><span class="site-tag">${esc(a.site_code)}</span></td>
        <td class="wrap-cell">${esc(a.title)}</td>
        <td>${severityPill(a.severity)}</td>
        <td>${statusPill(a.status)}</td>
        <td>${esc(a.version)}</td>
        <td>${fmtTime(a.updated_at)}</td>
        <td>
          <button class="btn-link" data-act="reassign" data-no="${esc(a.alert_no)}" data-site="${esc(a.site_code)}">改派</button>
          <button class="btn-link danger" data-act="revoke" data-no="${esc(a.alert_no)}" ${revoked ? "disabled" : ""}>撤销</button>
        </td>
      </tr>`;
    }).join("");
  } catch (err) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="8" style="color:#b3261e">读取源告警失败（源库可能断开）：${esc(err.message)}</td></tr>`;
  }
}

/* ---------------- 审计表 ---------------- */

async function loadHistory() {
  const tbody = $("historyTbody");
  try {
    const data = await api("/api/downstream/switch-history?limit=20");
    if (!data.items.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="6">暂无换订记录</td></tr>`;
      return;
    }
    tbody.innerHTML = data.items.map((h) => `
      <tr>
        <td>G${esc(h.generation)}</td>
        <td>${(h.old_sites || []).map((s) => `<span class="site-tag">${esc(s)}</span>`).join(" ")}</td>
        <td>${(h.new_sites || []).map((s) => `<span class="site-tag${state.sample.overlap_sites.includes(s) ? " overlap" : ""}">${esc(s)}</span>`).join(" ")}</td>
        <td>${esc(h.alert_count)}</td>
        <td>${resultPill(h.result)}${h.error ? `<div class="muted" style="max-width:220px;white-space:normal">${esc(h.error)}</div>` : ""}</td>
        <td>${fmtTime(h.created_at)}</td>
      </tr>`).join("");
  } catch (err) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="6" style="color:#b3261e">${esc(err.message)}</td></tr>`;
  }
}

async function loadLog() {
  const tbody = $("logTbody");
  try {
    const data = await api("/api/downstream/sync-log?limit=30");
    if (!data.items.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="4">暂无同步日志</td></tr>`;
      return;
    }
    tbody.innerHTML = data.items.map((l) => `
      <tr>
        <td><span class="pill ${l.direction === "switch" ? "committed" : "info"}">${esc(l.direction)}</span></td>
        <td>${esc(l.action)}</td>
        <td class="wrap-cell" style="white-space:normal">${esc(l.detail || "")}</td>
        <td>${fmtTime(l.created_at)}</td>
      </tr>`).join("");
  } catch (err) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="4" style="color:#b3261e">${esc(err.message)}</td></tr>`;
  }
}

/* ---------------- 清单版号：现行版号 + 流水 + 在册回查 ---------------- */

async function loadCurrentRoster() {
  try {
    const data = await api("/api/roster/current");
    const cur = data.current;
    const badge = $("healthRoster");
    const pill = $("currentRosterPill");
    if (!cur) {
      badge.textContent = "现行版号：未建立";
      badge.className = "badge badge-muted";
      pill.textContent = "现行 —";
      return;
    }
    badge.textContent = `现行版号：V${cur.roster_no}（${cur.reason === "baseline" ? "基线" : cur.reason === "sync" ? "同步" : "换订"}）`;
    badge.className = "badge ok";
    pill.textContent = `现行 V${cur.roster_no} · ${cur.alert_count} 条`;
  } catch (_) {
    $("healthRoster").textContent = "现行版号：读取失败";
    $("healthRoster").className = "badge badge-muted";
  }
}

async function loadRosterVersions() {
  const tbody = $("rosterVersionsTbody");
  try {
    const data = await api("/api/roster/versions?limit=50");
    if (!data.items.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="7">尚无清单版号（等待首轮同步建立 V1）</td></tr>`;
      return;
    }
    tbody.innerHTML = data.items.map((v) => `
      <tr>
        <td><code>V${esc(v.roster_no)}</code></td>
        <td>${rosterReasonPill(v.reason)}</td>
        <td>${(v.site_codes || []).map((s) => `<span class="site-tag">${esc(s)}</span>`).join(" ")}</td>
        <td>${esc(v.alert_count)}</td>
        <td><span class="pill enter">+${esc(v.enters)}</span></td>
        <td><span class="pill exit">-${esc(v.exits)}</span></td>
        <td>${fmtTime(v.created_at)}</td>
      </tr>`).join("");
  } catch (err) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="7" style="color:#b3261e">读取版号流水失败：${esc(err.message)}</td></tr>`;
  }
}

function renderLookupResult(data) {
  const box = $("lookupResult");
  const histTbody = $("lookupHistoryTbody");
  box.classList.remove("hidden");

  if (!data.verifiable) {
    box.className = "result-box err";
    box.innerHTML = `
      <div class="roster-verdict unknown">⚠ 无法核实</div>
      <div>${esc(data.message)}</div>
      <div class="roster-meta-line">首版 V${esc(data.first_roster_no)} · 现行 V${esc(data.current_roster_no)}</div>`;
  } else if (data.on_roster) {
    box.className = "result-box ok";
    box.innerHTML = `
      <div class="roster-verdict in">✓ 在册</div>
      <div>${esc(data.message)}</div>
      <div class="roster-meta-line">查询版号 V${esc(data.query_roster_no)} · 首版 V${esc(data.first_roster_no)} · 现行 V${esc(data.current_roster_no)}</div>`;
  } else {
    box.className = "result-box err";
    box.innerHTML = `
      <div class="roster-verdict out">✗ 不在册</div>
      <div>${esc(data.message)}</div>
      <div class="roster-meta-line">查询版号 V${esc(data.query_roster_no)} · 首版 V${esc(data.first_roster_no)} · 现行 V${esc(data.current_roster_no)}</div>`;
  }

  const history = data.history || [];
  if (!history.length) {
    histTbody.innerHTML = `<tr class="empty-row"><td colspan="6">该告警没有任何进出清单记录（从未进入下游）</td></tr>`;
    return;
  }
  histTbody.innerHTML = history.map((e) => `
    <tr>
      <td><code>V${esc(e.roster_no)}</code></td>
      <td>${changeKindPill(e.change_kind)}</td>
      <td>${rosterReasonPill(e.reason)}</td>
      <td><span class="site-tag">${esc(e.site_code)}</span></td>
      <td>${fmtTime(e.created_at)}</td>
      <td class="wrap-cell" style="white-space:normal">${esc(e.detail || "")}</td>
    </tr>`).join("");
}

$("rosterLookupForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const alertNo = $("lookupAlertNo").value.trim();
  const rosterNo = $("lookupRosterNo").value.trim();
  const box = $("lookupResult");
  if (!alertNo || !rosterNo) return;
  box.className = "result-box";
  box.classList.remove("hidden");
  box.textContent = "正在查询下游留档…";
  try {
    const params = new URLSearchParams({ alert_no: alertNo, roster_no: rosterNo });
    const data = await api(`/api/roster/lookup?${params}`);
    renderLookupResult(data);
  } catch (err) {
    box.className = "result-box err";
    box.textContent = `回查失败：${err.message}`;
    $("lookupHistoryTbody").innerHTML =
      `<tr class="empty-row"><td colspan="6">查询未完成</td></tr>`;
  }
});

$("btnRosterVersionsRefresh").addEventListener("click", loadRosterVersions);

/* ---------------- 动作 ---------------- */

async function refreshAll() {
  await Promise.allSettled([
    loadSubscription(), loadDownstream(), loadSource(), loadSourceSites(),
    loadHistory(), loadLog(), loadHealth(), loadCurrentRoster(), loadRosterVersions(),
  ]);
}

$("createForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const msg = $("createMsg");
  msg.className = "inline-msg";
  msg.textContent = "提交中…";
  const body = {
    alert_no: $("newAlertNo").value.trim() || null,
    site_code: $("newSite").value.trim(),
    title: $("newTitle").value.trim(),
    severity: $("newSeverity").value,
  };
  try {
    const r = await api("/api/source/alerts", { method: "POST", body });
    msg.className = "inline-msg ok";
    msg.textContent = r.message;
    $("newAlertNo").value = "";
    $("newTitle").value = "";
    toast(`已登记 ${r.alert.alert_no}`, "ok");
    await loadSource();
    await loadSourceSites();
  } catch (err) {
    msg.className = "inline-msg err";
    msg.textContent = `登记失败：${err.message}`;
    toast("登记失败", "err");
  }
});

document.addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const no = btn.dataset.no;
  if (btn.dataset.act === "revoke") {
    if (!confirm(`确认撤销源告警 ${no}？撤销会通过同步反映到下游。`)) return;
    btn.disabled = true;
    try {
      const r = await api(`/api/source/alerts/${encodeURIComponent(no)}/revoke`, { method: "POST" });
      toast(r.message, "ok");
      await loadSource();
      await loadSubscription();
    } catch (err) {
      toast(`撤销失败：${err.message}`, "err");
      btn.disabled = false;
    }
  } else if (btn.dataset.act === "reassign") {
    state.reassignAlertNo = no;
    $("reassignTarget").textContent = `告警 ${no}，当前站点：${btn.dataset.site}`;
    $("reassignSite").value = btn.dataset.site;
    $("reassignModal").classList.remove("hidden");
    setTimeout(() => $("reassignSite").focus(), 50);
  }
});

$("reassignCancel").addEventListener("click", () => $("reassignModal").classList.add("hidden"));
$("reassignModal").addEventListener("click", (e) => {
  if (e.target === $("reassignModal")) $("reassignModal").classList.add("hidden");
});
$("reassignConfirm").addEventListener("click", async () => {
  const site = $("reassignSite").value.trim();
  if (!site) { toast("请填写新站点", "err"); return; }
  const no = state.reassignAlertNo;
  const btn = $("reassignConfirm");
  btn.disabled = true;
  try {
    const r = await api(`/api/source/alerts/${encodeURIComponent(no)}/reassign`, {
      method: "POST", body: { site_code: site },
    });
    toast(r.message, "ok");
    $("reassignModal").classList.add("hidden");
    await loadSource();
    await loadSourceSites();
  } catch (err) {
    toast(`改派失败：${err.message}`, "err");
  } finally {
    btn.disabled = false;
  }
});
$("reassignSite").addEventListener("keydown", (e) => {
  if (e.key === "Enter") $("reassignConfirm").click();
});

$("btnSyncNow").addEventListener("click", async () => {
  const btn = $("btnSyncNow");
  btn.disabled = true;
  try {
    const r = await api("/api/sync/run", { method: "POST" });
    toast(`同步完成：处理 ${r.processed_changes || 0} 条变更`, "ok");
    await Promise.allSettled([loadSyncStatus(), loadSubscription(), loadDownstream(), loadLog(), loadCurrentRoster(), loadRosterVersions()]);
  } catch (err) {
    toast(`同步失败：${err.message}`, "err");
    await loadSyncStatus();
  } finally {
    btn.disabled = false;
  }
});

$("btnSwitch").addEventListener("click", async () => {
  const raw = $("switchSites").value.split(/[\s,，;；\n\r]+/).map((s) => s.trim()).filter(Boolean);
  if (!raw.length) { toast("请填写至少一个站点", "err"); return; }
  const inject = $("injectFailure").checked ? "downstream_commit" : null;
  const label = raw.join(" + ");
  if (!inject && !confirm(`确认将下游订阅整体切换为：${label}？\n下游清单将在一个事务内整体替换为这些站点的完整告警。`)) return;
  const btn = $("btnSwitch");
  btn.disabled = true;
  const box = $("switchResult");
  hideResultBox(box);
  box.className = "result-box";
  box.textContent = inject ? "正在执行带故障注入的换订（预期失败回滚）…" : "正在从源库取一致性快照并原子切换…";
  try {
    const r = await api("/api/subscription/switch", {
      method: "POST",
      body: { site_codes: raw, inject_failure: inject },
    });
    showResultBox(box, true,
      `✓ ${r.message}\n代次 G${r.generation}：${r.old_sites.join(" + ")} → ${r.new_sites.join(" + ")}\n快照水位 #${r.snapshot_cursor}`);
    toast("换订成功，新清单已生效", "ok");
    await refreshAll();
  } catch (err) {
    showResultBox(box, false, `✗ 换订未生效，旧订阅维持不变。\n${err.message}`);
    toast("换订失败，已维持旧订阅", "err");
    await Promise.allSettled([loadSubscription(), loadHistory(), loadSyncStatus()]);
  } finally {
    btn.disabled = false;
  }
});

$("btnLoadOld").addEventListener("click", () => {
  $("switchSites").value = state.sample.old_sites.join(", ");
  $("injectFailure").checked = false;
});
$("btnLoadNew").addEventListener("click", () => {
  $("switchSites").value = state.sample.new_sites.join(", ");
  $("injectFailure").checked = false;
});

$("btnRefreshSub").addEventListener("click", loadSubscription);
$("btnDsRefresh").addEventListener("click", loadDownstream);
$("btnSrcRefresh").addEventListener("click", () => { loadSource(); loadSourceSites(); });
$("btnHistoryRefresh").addEventListener("click", loadHistory);
$("btnLogRefresh").addEventListener("click", loadLog);
["dsFilterSite", "dsFilterStatus"].forEach((id) => $(id).addEventListener("change", loadDownstream));
$("dsFilterQ").addEventListener("input", () => { /* 输入抖动由轮询/按钮兜底 */ });
let dsQTimer = null;
$("dsFilterQ").addEventListener("input", () => { clearTimeout(dsQTimer); dsQTimer = setTimeout(loadDownstream, 350); });
["srcFilterSite", "srcFilterStatus"].forEach((id) => $(id).addEventListener("change", loadSource));
let srcQTimer = null;
$("srcFilterQ").addEventListener("input", () => { clearTimeout(srcQTimer); srcQTimer = setTimeout(loadSource, 350); });

/* ---------------- 轮询 ---------------- */

setInterval(() => {
  loadHealth();
  loadSyncStatus();
  loadCurrentRoster();
}, 5000);
setInterval(() => {
  if ($("dsAuto").checked) loadDownstream();
}, 5000);
setInterval(loadSubscription, 10000);
setInterval(loadHistory, 15000);
setInterval(loadRosterVersions, 15000);

/* ---------------- 初始化 ---------------- */

(async function init() {
  $("switchSites").value = state.sample.new_sites.join(", ");
  await loadSampleMeta();
  $("switchSites").value = state.sample.new_sites.join(", ");
  await refreshAll();
})();
