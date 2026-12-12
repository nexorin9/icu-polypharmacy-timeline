/* ICU 多药联合时序工作台 · 前端
 * 依赖：浏览器原生 WebSocket / fetch / DOM API（零外部库）
 *
 * 行为契约
 *  - /patients           → 左侧列表
 *  - /timeline/<id>      → 中间时间轴（按 drug_code 分行）
 *  - /fhir-preview/<row> → 右侧 FHIR 预览
 *  - /confirm /fail      → 写回（操作员 = 浏览器默认 operator）
 *  - /ws/timeline/<id>   → 增量推送
 */

const state = {
  currentPatient: null,
  selectedRowId: null,
  rows: [],            // 当前患者 timeline rows
  operators: "icu-px-01",  // TODO: 接入真实登录后取工号
  doseJumpPct: 0.30,   // 与后端 DOSE_JUMP_THRESHOLD_PCT 保持一致
};

const $ = (sel) => document.querySelector(sel);
const elPatientList = $("#patientList");
const elTimeline = $("#timeline");
const elFhirBox = $("#fhirBox");
const elFhirActions = $("#fhirActions");
const elClock = $("#clock");
const elStats = $("#stats");
const elWsState = $("#wsState");
const elStateContainer = $("#state-container");

/* --- 三态互斥管理（loading / empty / error）---
 * 单一入口 set_state(name, detail)
 *  - name: 'loading' | 'empty' | 'error'
 *  - detail: { error_code?: string, error_message?: string }
 * 保证同一时刻只有一种 .state-* 状态显示（CSS 互斥 + JS 守卫）。
 */
const STATE_NAMES = ["loading", "empty", "error"];
let _currentState = null;  // 跟踪当前态，校验互斥
function set_state(name, detail) {
  if (!elStateContainer) return;
  if (!STATE_NAMES.includes(name)) {
    console.warn(`[state] unknown state name: ${name}`);
    return;
  }
  // 互斥守卫：清掉其他两个 class
  for (const s of STATE_NAMES) elStateContainer.classList.remove(`state-${s}`);
  elStateContainer.classList.add(`state-${name}`);
  elStateContainer.dataset.state = name;
  _currentState = name;

  // error 态写入 error_code / error_detail
  if (name === "error") {
    const codeEl = elStateContainer.querySelector('[data-role="error-code"]');
    const detEl = elStateContainer.querySelector('[data-role="error-detail"]');
    const code = (detail && detail.error_code) || "UNKNOWN";
    const msg = (detail && detail.error_message) || "";
    if (codeEl) codeEl.textContent = code;
    if (detEl) detEl.textContent = msg;
  }
  // 列表只在 loading/empty/error 之一时隐藏；有内容时由 renderPatients 单独切换
  if (elPatientList) {
    elPatientList.style.display = name ? "none" : "";
  }
}
function get_state() { return _currentState; }

let ws = null;
let wsReconnectAttempt = 0;            // 当前重连次数（指数退避依据）
let wsReconnectTimer = null;           // 退避定时器
let wsCurrentPatient = null;           // 记录当前订阅的 patient（断线重连用）
const WS_RECONNECT_SCHEDULE = [1000, 2000, 4000, 8000, 16000, 30000]; // 1s/2s/4s/8s/16s/30s 上限

function setWsState(text, kind = "info") {
  elWsState.textContent = text;
  elWsState.style.background = kind === "error"
    ? "var(--alert)"
    : kind === "ok"
      ? "var(--confirmed)"
      : "rgba(255,255,255,0.18)";
}

function renderPatients(patients) {
  if (!patients.length) {
    elPatientList.innerHTML = '<li class="timeline-empty">暂无患者</li>';
    set_state("empty");
    return;
  }
  elPatientList.innerHTML = patients
    .map((p) => `<li data-pid="${p}">${p}</li>`)
    .join("");
  elPatientList.querySelectorAll("li[data-pid]").forEach((li) => {
    li.addEventListener("click", () => selectPatient(li.dataset.pid));
  });
  // 列表有内容：清掉三态容器
  for (const s of STATE_NAMES) elStateContainer.classList.remove(`state-${s}`);
  elStateContainer.dataset.state = "ready";
  _currentState = null;
  elPatientList.style.display = "";
}

function selectPatient(patientId) {
  state.currentPatient = patientId;
  state.selectedRowId = null;
  document.querySelectorAll("nav.patients li").forEach((li) => {
    li.classList.toggle("active", li.dataset.pid === patientId);
  });
  elTimeline.innerHTML = '<div class="timeline-loading">加载中…</div>';
  elFhirBox.innerHTML = '<div class="empty">选中时间轴任一行查看预览</div>';
  elFhirActions.style.display = "none";
  loadTimeline(patientId);
  openWs(patientId);
}

function fmtTime(iso) {
  if (!iso) return "--";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  return d.toISOString().replace("T", " ").slice(0, 19) + "Z";
}

function renderTimeline(rows) {
  if (!rows.length) {
    elTimeline.innerHTML = '<div class="timeline-empty">该患者 24h 内无用药事件</div>';
    return;
  }
  // 按 drug_code_atc 分行：相同 ATC 用同一行连续展示
  const byDrug = new Map();
  for (const r of rows) {
    const key = r.drug_code_atc || r.drug_name || "(未分类)";
    if (!byDrug.has(key)) byDrug.set(key, []);
    byDrug.get(key).push(r);
  }
  const parts = [];
  for (const [drug, items] of byDrug) {
    parts.push(`<h3 style="margin:14px 0 4px;font-size:12px;color:var(--text-mute)">${drug}</h3>`);
    for (const r of items) {
      const isAlert = Number(r.dose_delta_pct || 0) >= state.doseJumpPct;
      const cls = ["timeline-row"];
      if (isAlert) cls.push("alert");
      if (r.state === "PENDING_CONFIRM") cls.push("pending-confirm");
      if (r.state === "CONFIRMED") cls.push("confirmed");
      if (r.state === "WRITE_FAILED") cls.push("failed");
      const delta = r.dose_delta_pct == null
        ? ""
        : `<span class="delta">${(Number(r.dose_delta_pct) * 100).toFixed(0)}%</span>`;
      parts.push(
        `<div class="${cls.join(" ")}" data-row="${r.id}">
          <div class="time">${fmtTime(r.effective_at)}</div>
          <div class="drug">
            <strong>${r.drug_name || ""}</strong>
            ${r.dose_value ?? ""} ${r.dose_unit || ""}
            <span style="color:var(--text-mute)">${r.source_type || ""} ${r.route_code || ""}</span>
            ${delta}
          </div>
          <div class="state">${r.state || ""}</div>
        </div>`
      );
    }
  }
  elTimeline.innerHTML = parts.join("");
  elTimeline.querySelectorAll(".timeline-row").forEach((row) => {
    row.addEventListener("click", () => previewFhir(Number(row.dataset.row)));
  });
}

async function loadTimeline(patientId) {
  try {
    const r = await fetch(`/timeline/${encodeURIComponent(patientId)}`);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const data = await r.json();
    state.rows = data.rows;
    renderTimeline(data.rows);
  } catch (err) {
    elTimeline.innerHTML = `<div class="timeline-error">加载失败：${err.message}</div>`;
  }
}

async function previewFhir(rowId) {
  state.selectedRowId = rowId;
  try {
    const r = await fetch(`/fhir-preview/${rowId}`);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const data = await r.json();
    elFhirBox.innerHTML = `<pre>${escapeHtml(JSON.stringify(data, null, 2))}</pre>`;
    elFhirActions.style.display = "flex";
  } catch (err) {
    elFhirBox.innerHTML = `<div class="timeline-error">FHIR 预览失败：${err.message}</div>`;
    elFhirActions.style.display = "none";
  }
}

async function postAction(endpoint) {
  if (!state.selectedRowId) return;
  const body = endpoint === "/confirm"
    ? { row_id: state.selectedRowId, operator: state.operators }
    : { row_id: state.selectedRowId, operator: state.operators, reason: "operator_reject" };
  try {
    const r = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      alert(`操作失败：${err.detail || r.statusText}`);
      return;
    }
    if (state.currentPatient) await loadTimeline(state.currentPatient);
  } catch (err) {
    alert(`请求失败：${err.message}`);
  }
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
}

function openWs(patientId) {
  // 切换患者时清掉旧重连定时器
  if (wsReconnectTimer) {
    clearTimeout(wsReconnectTimer);
    wsReconnectTimer = null;
  }
  wsCurrentPatient = patientId;
  wsReconnectAttempt = 0;
  _openWsOnce(patientId);
}

function _openWsOnce(patientId) {
  if (ws) {
    try { ws.close(); } catch (_) {}
    ws = null;
  }
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${proto}//${location.host}/ws/timeline/${encodeURIComponent(patientId)}`;
  setWsState(wsReconnectAttempt > 0
    ? `重连中… (#${wsReconnectAttempt})`
    : "连接中…");
  ws = new WebSocket(url);
  ws.onopen = () => {
    // 连接成功，重置退避计数
    wsReconnectAttempt = 0;
    setWsState("已连接", "ok");
  };
  ws.onclose = (ev) => {
    // 仅当还订阅同一患者时重连（用户切了患者就不重连旧连接）
    if (wsCurrentPatient !== patientId) {
      setWsState("已断开", "error");
      set_state("error", {
        error_code: "WS_CLOSED",
        error_message: `WebSocket 已断开 (code=${ev && ev.code != null ? ev.code : "--"})`,
      });
      return;
    }
    setWsState(
      `已断开 · 准备重连 #${wsReconnectAttempt + 1}`,
      "error"
    );
    scheduleReconnect(patientId);
  };
  ws.onerror = () => {
    // 浏览器出于安全不会给 onerror 详细原因；记录重连尝试次数即可
    console.warn(
      `[ws] error reconnect_attempt=${wsReconnectAttempt + 1}`
    );
    set_state("error", {
      error_code: "WS_ERROR",
      error_message: `WebSocket 错误（重连 #${wsReconnectAttempt + 1}）`,
    });
  };
  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "stats" && msg.stats) {
        elStats.innerHTML = Object.entries(msg.stats)
          .map(([k, v]) => `<span class="stat-chip">${k}: ${v}</span>`)
          .join("");
      } else if (msg.type === "merged" && Array.isArray(msg.rows)) {
        // 增量：直接 reload（最简；2s 一次不会爆量）
        if (state.currentPatient) loadTimeline(state.currentPatient);
      } else if (msg.type === "error") {
        setWsState(msg.detail || "error", "error");
      }
    } catch (e) { /* ignore */ }
  };
}

function scheduleReconnect(patientId) {
  // 退避：1s/2s/4s/8s/... 上限 30s
  const idx = Math.min(wsReconnectAttempt, WS_RECONNECT_SCHEDULE.length - 1);
  const delay = WS_RECONNECT_SCHEDULE[idx];
  wsReconnectAttempt += 1;
  if (wsReconnectTimer) clearTimeout(wsReconnectTimer);
  wsReconnectTimer = setTimeout(() => {
    wsReconnectTimer = null;
    // 用户中途切了患者就不再重连
    if (wsCurrentPatient !== patientId) return;
    _openWsOnce(patientId);
  }, delay);
}

async function loadPatients() {
  set_state("loading");
  try {
    const r = await fetch("/patients");
    if (!r.ok) {
      throw Object.assign(new Error(`HTTP ${r.status}`), { error_code: `HTTP_${r.status}` });
    }
    const data = await r.json();
    renderPatients(data.patients || []);
  } catch (err) {
    set_state("error", { error_code: err.error_code || "FETCH_FAILED", error_message: err.message });
  }
}

function tickClock() {
  const d = new Date();
  elClock.textContent = d.toISOString().replace("T", " ").slice(0, 19) + "Z";
}

document.addEventListener("DOMContentLoaded", () => {
  loadPatients();
  tickClock();
  setInterval(tickClock, 1000);
  $("#btnConfirm").addEventListener("click", () => postAction("/confirm"));
  $("#btnFail").addEventListener("click", () => postAction("/fail"));
  // 三态容器按钮：刷新 / 重试都重新拉一次患者列表
  if (elStateContainer) {
    elStateContainer.querySelectorAll("button[data-action]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.preventDefault();
        const action = btn.dataset.action;
        if (action === "refresh" || action === "retry") {
          loadPatients();
        }
      });
    });
  }
});
