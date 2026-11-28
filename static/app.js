/* Drill console for the dual-uplink graceful-restart page. */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const PRESETS = [
  {
    id: "basic",
    name: "A 重启 → 逐条重报 → 报齐",
    hint: "观察旧通告沿用，然后 A-only 前缀在 EOR 时被整批撤下",
    steps: [
      { label: "重启 A", action: { type: "restart", side: "A" } },
      { label: "推进 10s", action: { type: "advance", seconds: 10 } },
      { label: "A 重连", action: { type: "reconnect", side: "A" } },
      { label: "A 重报 203.0.113.0/24", action: { type: "readvertise", side: "A", prefix: "203.0.113.0/24" } },
      { label: "A 报齐", action: { type: "complete", side: "A" } },
    ],
  },
  {
    id: "batch",
    name: "报齐时整批撤下未重报前缀",
    hint: "重报 2 条后报齐，其余未重报前缀在一次批量撤下后重新选路",
    steps: [
      { label: "重启 A", action: { type: "restart", side: "A" } },
      { label: "A 重连", action: { type: "reconnect", side: "A" } },
      { label: "A 重报 198.51.100.0/24", action: { type: "readvertise", side: "A", prefix: "198.51.100.0/24" } },
      { label: "A 重报 192.0.2.0/24", action: { type: "readvertise", side: "A", prefix: "192.0.2.0/24" } },
      { label: "A 报齐", action: { type: "complete", side: "A" } },
    ],
  },
  {
    id: "redrop",
    name: "宽限期内再次掉线 + 迟到消息",
    hint: "第二次掉线会让上一会话通告重新变旧；计时仍从首次重启算起",
    steps: [
      { label: "重启 A", action: { type: "restart", side: "A" } },
      { label: "推进 8s", action: { type: "advance", seconds: 8 } },
      { label: "A 重连", action: { type: "reconnect", side: "A" } },
      { label: "A 重报 203.0.113.0/24（会话 2）", action: { type: "readvertise", side: "A", prefix: "203.0.113.0/24" } },
      { label: "推进 8s", action: { type: "advance", seconds: 8 } },
      { label: "A 再次掉线", action: { type: "drop", side: "A" } },
      { label: "迟到消息（旧会话 2）", action: { type: "readvertise", side: "A", prefix: "203.0.113.0/24", session_id: 2 } },
      { label: "A 第三次重连", action: { type: "reconnect", side: "A" } },
      { label: "A 重报 203.0.113.0/24", action: { type: "readvertise", side: "A", prefix: "203.0.113.0/24" } },
      { label: "A 报齐", action: { type: "complete", side: "A" } },
    ],
  },
  {
    id: "expiry",
    name: "宽限期到期（未报齐）",
    hint: "到期时整批撤下全部旧通告，仅重选受影响前缀",
    steps: [
      { label: "重启 A", action: { type: "restart", side: "A" } },
      { label: "推进 20s", action: { type: "advance", seconds: 20 } },
      { label: "A 重连", action: { type: "reconnect", side: "A" } },
      { label: "A 重报 203.0.113.0/24", action: { type: "readvertise", side: "A", prefix: "203.0.113.0/24" } },
      { label: "推进 10s（到期）", action: { type: "advance", seconds: 10 } },
    ],
  },
  {
    id: "otherside",
    name: "重启 A 期间改 B 的通告",
    hint: "B 侧通告立即生效；A 侧旧通告继续沿用",
    steps: [
      { label: "重启 A", action: { type: "restart", side: "A" } },
      { label: "B 将 203.0.113.0/24 提到 900", action: { type: "advertise", side: "B", prefix: "203.0.113.0/24", priority: 900 } },
      { label: "B 新增 192.0.2.0/24=140", action: { type: "advertise", side: "B", prefix: "192.0.2.0/24", priority: 140 } },
      { label: "A 重连", action: { type: "reconnect", side: "A" } },
      { label: "A 报齐", action: { type: "complete", side: "A" } },
    ],
  },
  {
    id: "install",
    name: "选路与转发表分离：下发、失败重试、等待期切回",
    hint: "选路先变、FIB 不变；下发后等回执，失败可重试，等待期选路切回会提示恢复改动",
    steps: [
      { label: "重启 A（203.0.113.0/24 选路 A→B，FIB 仍是 A）", action: { type: "restart", side: "A" } },
      { label: "下发 203.0.113.0/24 的差异（进入等待回执）", action: { type: "install", prefixes: ["203.0.113.0/24"] } },
      { label: "模拟失败回执（FIB 不变，可重新下发）", action: { type: "install_receipt", success: false } },
      { label: "重新下发同一差异", action: { type: "install", prefixes: ["203.0.113.0/24"] } },
      { label: "A 重连并以 300 重报（等待期选路切回 A）", action: { type: "reconnect", side: "A" } },
      { label: "A 重报 203.0.113.0/24 优先级 300", action: { type: "readvertise", side: "A", prefix: "203.0.113.0/24", priority: 300 } },
      { label: "模拟成功回执（仍按提交时目标 B 装表）", action: { type: "install_receipt", success: true } },
      { label: "再下发恢复改动 B→A", action: { type: "install", prefixes: ["203.0.113.0/24"] } },
      { label: "模拟成功回执（FIB 恢复 A）", action: { type: "install_receipt", success: true } },
    ],
  },
];

const state = {
  snapshot: null,
  busy: false,
  lastSeq: null,
  timeline: [],
  timelineKeys: new Set(),
  preset: null,
  // Diff prefixes the operator has ticked.  The page polls every 5s and
  // re-renders, so the selection lives here rather than in the DOM nodes.
  checkedDiff: new Set(),
};

function fmtTime(seconds) {
  const sign = seconds < 0 ? "-" : "";
  const s = Math.abs(seconds);
  const m = Math.floor(s / 60);
  const rest = s % 60;
  return `${sign}T+${m > 0 ? `${m}m` : ""}${rest}s`;
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    cache: "no-store",
    ...options,
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(body.error || `HTTP ${res.status}`);
    err.status = res.status;
    throw err;
  }
  return body;
}

async function sendAction(action) {
  if (state.busy) return;
  state.busy = true;
  setBusy(true);
  try {
    const body = await api("/api/action", { method: "POST", body: JSON.stringify(action) });
    applySnapshot(body.state);
    setFlash(`已执行：${describeAction(action)}`, "ok");
  } catch (err) {
    if (err.status === 409) {
      setFlash(`被拒绝：${err.message}`, "warn");
    } else {
      setFlash(`失败：${err.message}`, "error");
    }
    await refresh();
  } finally {
    state.busy = false;
    setBusy(false);
  }
}

function describeAction(action) {
  switch (action.type) {
    case "restart": return `${action.side} 侧重启`;
    case "reconnect": return `${action.side} 侧重连`;
    case "drop": return `${action.side} 侧再次掉线`;
    case "readvertise": return `${action.side} 重报 ${action.prefix}`;
    case "complete": return `${action.side} 侧报齐`;
    case "advertise": return `${action.side} 侧更新 ${action.prefix}`;
    case "advance": return `时钟推进 ${action.seconds}s`;
    case "reset": return "重置演练";
    case "install": return `下发 ${action.prefixes.length} 条差异`;
    case "install_receipt": return action.success ? "模拟成功回执" : "模拟失败回执";
    default: return action.type;
  }
}

async function refresh() {
  try {
    const snap = await api("/api/state");
    applySnapshot(snap);
  } catch (err) {
    setFlash(`无法读取状态：${err.message}`, "error");
  }
}

function applySnapshot(snap) {
  state.snapshot = snap;
  render(snap);
}

let flashTimer = null;
function setFlash(message, kind = "ok") {
  const el = $("#flash");
  el.textContent = message;
  el.className = `flash ${kind}`;
  el.hidden = false;
  clearTimeout(flashTimer);
  flashTimer = setTimeout(() => { el.hidden = true; }, 6000);
}

function setBusy(busy) {
  $$("main button").forEach((b) => {
    if (b.id === "btn-reset") return;
    b.disabled = busy;
  });
  if (!busy && state.snapshot) {
    // Full re-render re-applies every state-driven rule the blanket enable
    // above would clobber (pending batch locks, in-flight checkboxes, ...).
    // Nothing is lost: ticked diffs live in state.checkedDiff, not in the DOM.
    render(state.snapshot);
  }
}

/* ------------------------------------------------------------------ render */

function render(snap) {
  $("#clock").textContent = fmtTime(snap.now);
  $("#grace-len").textContent = `${snap.grace_seconds}s`;
  $("#publish-seq").textContent = `#${snap.publish_seq}`;
  $("#event-total").textContent = snap.event_total;

  renderSides(snap);
  renderPrefixes(snap);
  renderInstall(snap);
  renderYard(snap);
  renderEvents(snap);
  renderMetrics(snap);
  renderTimeline(snap);
}

function badge(text, kind) {
  const span = document.createElement("span");
  span.className = `badge ${kind}`;
  span.textContent = text;
  return span;
}

function stateLabel(st, short = false) {
  if (st.state === "GRACE") {
    return short ? `宽限期 ${st.grace_remaining}s` : `宽限期，剩余 ${st.grace_remaining}s`;
  }
  if (st.state === "DOWN") return short ? "已超时" : "宽限期已过，离线";
  return short ? "正常" : "会话正常";
}

function renderSides(snap) {
  for (const name of ["A", "B"]) {
    const st = snap.sides[name];
    const card = $(`#side-${name}`);
    card.dataset.state = st.state;
    const kind = st.state === "UP" ? "up" : st.state === "GRACE" ? "grace" : "down";
    const session = st.session_up ? st.session_id : "—";
    const ended = st.last_ended_session_id ?? "—";
    const remaining = st.state === "GRACE" ? `${st.grace_remaining}s` : "—";

    $(".side-state", card).replaceChildren(badge(stateLabel(st, true), kind));
    $(".side-detail", card).innerHTML = `
      <dl>
        <dt>当前会话</dt><dd>${session}</dd>
        <dt>上次结束会话</dt><dd>${ended}</dd>
        <dt>旧通告</dt><dd>${st.stale_count} 条</dd>
        <dt>宽限剩余</dt><dd>${remaining}</dd>
      </dl>
      <div class="counts">
        <span>重启 ${st.counts.restart}</span>
        <span>重连 ${st.counts.reconnect}</span>
        <span>掉线 ${st.counts.drop}</span>
        <span>重报 ${st.counts.readvertise}</span>
        <span>报齐 ${st.counts.eor}</span>
        <span>过期 ${st.counts.grace_expiry}</span>
        <span>迟到丢弃 ${st.counts.stale_ignored}</span>
      </div>`;
    if (st.state === "GRACE") {
      const pct = Math.max(0, Math.min(100, (st.grace_remaining / snap.grace_seconds) * 100));
      $(".grace-bar", card).hidden = false;
      $(".grace-fill", card).style.width = `${pct}%`;
    } else {
      $(".grace-bar", card).hidden = true;
    }
  }

  // Guard buttons against invalid states so the UI teaches the state machine.
  const a = snap.sides.A;
  toggleDisabled($('#btn-restart'), a.state !== "UP");
  toggleDisabled($('#btn-down'), a.state !== "GRACE" || !a.session_up);
  toggleDisabled($('#btn-connect'), a.session_up);
  toggleDisabled($('#btn-eor'), a.state !== "GRACE" || !a.session_up);
  toggleDisabled($('#btn-readv'), !a.session_up);

  const b = snap.sides.B;
  toggleDisabled($('#btn-b-drop'), b.state !== "GRACE" || !b.session_up);
  toggleDisabled($('#btn-b-connect'), b.session_up);
  toggleDisabled($('#btn-b-restart'), b.state !== "UP");
  toggleDisabled($('#btn-b-eor'), b.state !== "GRACE" || !b.session_up);
  toggleDisabled($('#btn-b-adv'), !b.session_up);
}

function toggleDisabled(el, disabled) {
  if (el) el.disabled = disabled;
}

function renderPrefixes(snap) {
  const tbody = $("#prefix-body");
  const rows = [];
  const pendingPrefixes = new Set(
    snap.install ? snap.install.items.map((it) => it.prefix) : []
  );
  for (const row of snap.prefixes) {
    const sel = row.selected;
    const fib = row.fib;
    const a = row.routes.A;
    const b = row.routes.B;
    const tr = document.createElement("tr");
    tr.dataset.egress = sel.egress || "none";
    tr.classList.toggle("row-diff", !fib.matches_selection);
    tr.classList.toggle("row-inflight", pendingPrefixes.has(row.prefix));

    // Checkbox column: only diff prefixes can be selected; in-flight ones are
    // locked until their receipt resolves.  Checked state is held in
    // state.checkedDiff so the 5s poll/re-render does not clear the selection.
    const checkCell = document.createElement("td");
    if (!fib.matches_selection) {
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "diff-check";
      cb.value = row.prefix;
      cb.dataset.prefix = row.prefix;
      if (pendingPrefixes.has(row.prefix)) {
        cb.checked = true;
        cb.disabled = true;
        cb.title = "已在等待回执的批次中";
      } else {
        cb.checked = state.checkedDiff.has(row.prefix);
        cb.onchange = () => {
          if (cb.checked) state.checkedDiff.add(row.prefix);
          else state.checkedDiff.delete(row.prefix);
        };
      }
      checkCell.appendChild(cb);
    } else {
      checkCell.innerHTML = `<span class="muted">—</span>`;
    }
    tr.appendChild(checkCell);
    tr.appendChild(cell(row.prefix));

    const builtin = document.createElement("td");
    const aBuiltin = row.builtin.A ?? "—";
    const bBuiltin = row.builtin.B ?? "—";
    builtin.textContent = `A ${aBuiltin} / B ${bBuiltin}`;
    tr.appendChild(builtin);

    tr.appendChild(routeCell(a, "A"));
    tr.appendChild(routeCell(b, "B"));
    tr.appendChild(egressCell(sel));
    tr.appendChild(fibCell(fib, sel));

    const gen = document.createElement("td");
    gen.className = "num";
    gen.textContent = row.generation;
    tr.appendChild(gen);

    rows.push(tr);
  }
  tbody.replaceChildren(...rows);
}

function egressCell(sel) {
  const td = document.createElement("td");
  if (sel.egress) {
    const e = document.createElement("span");
    e.className = `egress ${sel.egress.toLowerCase()} ${sel.via_stale ? "stale" : ""}`;
    e.textContent = `出口 ${sel.egress}`;
    td.appendChild(e);
    if (sel.via_stale) td.appendChild(badge("旧通告", "stale"));
    if (sel.tie_break) td.appendChild(badge("并列取 A", "tie"));
  } else {
    const e = document.createElement("span");
    e.className = "egress none";
    e.textContent = "不可达";
    td.appendChild(e);
  }
  return td;
}

function fibCell(fib, sel) {
  const td = document.createElement("td");
  if (fib.reachable) {
    const e = document.createElement("span");
    e.className = `egress ${fib.egress.toLowerCase()}`;
    e.textContent = `出口 ${fib.egress}`;
    td.appendChild(e);
  } else {
    const e = document.createElement("span");
    e.className = "egress none";
    e.textContent = "不可达";
    td.appendChild(e);
  }
  if (!fib.matches_selection) {
    const want = sel.egress ? `出口 ${sel.egress}` : "不可达";
    td.appendChild(badge(`与选路不一致（期望 ${want}）`, "warn"));
  }
  return td;
}

function egressText(egress) {
  return egress ? `出口 ${egress}` : "不可达（撤销）";
}

function renderInstall(snap) {
  const tbody = $("#install-body");
  const rows = [];
  const pending = snap.install;
  const inflight = new Set(pending ? pending.items.map((it) => it.prefix) : []);
  // Drop remembered ticks whose prefix is no longer part of the diff.
  const liveDiff = new Set(snap.diff.map((d) => d.prefix));
  for (const prefix of Array.from(state.checkedDiff)) {
    if (!liveDiff.has(prefix) || inflight.has(prefix)) state.checkedDiff.delete(prefix);
  }

  if (!snap.diff.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 6;
    td.className = "muted";
    td.textContent = "当前选路与实际转发表完全一致，没有待下发差异。";
    tr.appendChild(td);
    rows.push(tr);
  }
  for (const item of snap.diff) {
    const tr = document.createElement("tr");
    tr.classList.toggle("row-inflight", item.in_flight);

    const checkCell = document.createElement("td");
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.className = "install-check";
    cb.value = item.prefix;
    cb.dataset.prefix = item.prefix;
    if (item.in_flight) {
      cb.checked = true;
      cb.disabled = true;
    } else {
      cb.checked = state.checkedDiff.has(item.prefix);
      cb.onchange = () => {
        if (cb.checked) state.checkedDiff.add(item.prefix);
        else state.checkedDiff.delete(item.prefix);
      };
    }
    checkCell.appendChild(cb);
    tr.appendChild(checkCell);

    tr.appendChild(cell(item.prefix));
    tr.appendChild(cell(egressText(item.fib)));
    tr.appendChild(cell(egressText(item.selected)));
    const actionCell = cell(
      item.action === "withdraw"
        ? "撤销转发表项"
        : item.action === "in_flight"
          ? "本批处理中（选路已切回现出口）"
          : `改走出口 ${item.selected}`
    );
    tr.appendChild(actionCell);

    const status = document.createElement("td");
    if (item.in_flight) {
      status.appendChild(badge("等待回执", "grace"));
    } else {
      status.appendChild(badge("待下发", "neutral"));
    }
    tr.appendChild(status);
    rows.push(tr);
  }
  tbody.replaceChildren(...rows);

  // Summary line + submit button state.
  const summary = $("#install-summary");
  const pendingCount = snap.diff.filter((d) => d.in_flight).length;
  if (pending) {
    summary.textContent =
      `第 ${pending.id} 批（${pending.items.length} 条）等待回执，期间可照常改通告、推进时钟；` +
      `另有 ${snap.diff.length - pendingCount} 条最新差异需等本批回执后再下发。`;
  } else if (snap.diff.length) {
    summary.textContent = `共 ${snap.diff.length} 条前缀的当前选路与实际转发表不一致，勾选后整批下发。`;
  } else {
    summary.textContent = "待下发清单始终对照最新选路与实际转发表；当前无差异。";
  }
  $("#btn-install").disabled = pending !== null;

  renderPending(pending, snap);
}

function renderPending(pending, snap) {
  const box = $("#install-pending");
  if (!pending) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  $("#pending-id").textContent = pending.id;
  $("#pending-at").textContent = pending.submitted_at;

  const list = $("#pending-items");
  list.replaceChildren(
    ...pending.items.map((it) => {
      const li = document.createElement("li");
      li.classList.toggle("drifted", it.drifted);
      li.innerHTML =
        `<span class="pending-prefix">${escapeHtml(it.prefix)}</span>` +
        `<span>提交时目标：<b>${egressText(it.target)}</b></span>` +
        `<span class="muted">原转发表：${egressText(it.fib_before)}</span>` +
        (it.drifted
          ? `<span class="drift-note">等待期间选路已变为：${egressText(it.current_selected)}</span>`
          : "");
      return li;
    })
  );

  const driftBox = $("#pending-drift");
  if (pending.drifted_prefixes.length) {
    driftBox.hidden = false;
    driftBox.textContent =
      `注意：${pending.drifted_prefixes.join("、")} 在等待期间选路发生变化；` +
      "本批成功后仍按提交时目标装表，恢复最新选路所需改动会继续出现在待下发清单里。";
  } else {
    driftBox.hidden = true;
    driftBox.textContent = "";
  }
}

function cell(text) {
  const td = document.createElement("td");
  td.textContent = text;
  return td;
}

function routeCell(route, side) {
  const td = document.createElement("td");
  td.className = "route";
  if (!route) {
    td.innerHTML = `<span class="muted">未通告</span>`;
    return td;
  }
  const bits = [`优先级 ${route.priority}`];
  if (route.fresh) {
    bits.push(`正常 · 会话 ${route.session_id}`);
  } else {
    bits.push(`旧通告 ${route.stale_age ?? 0}s · 会话 ${route.session_id}`);
  }
  const div = document.createElement("div");
  div.className = `route-pill ${route.fresh ? "fresh" : "stale"}`;
  div.innerHTML = `<strong>${side}</strong> ${bits.join(" · ")}`;
  td.appendChild(div);
  return td;
}

function renderYard(snap) {
  $("#yard-now").textContent = fmtTime(snap.now);
  const maxDeadline = Math.max(
    snap.grace_seconds,
    ...["A", "B"].map((s) => snap.sides[s].grace_deadline ?? 0)
  );
  const span = maxDeadline + 10;
  $("#yard-scale").textContent = `刻度 0 → ${span}s`;

  for (const name of ["A", "B"]) {
    const st = snap.sides[name];
    const lane = $(`.lane[data-side="${name}"]`);
    const bar = $(".lane-bar", lane);
    if (st.grace_deadline === null) {
      bar.hidden = true;
    } else {
      bar.hidden = false;
      const start = st.first_restart_at ?? 0;
      bar.style.left = `${(start / span) * 100}%`;
      bar.style.width = `${((st.grace_deadline - start) / span) * 100}%`;
    }
    const marker = $(".lane-marker", lane);
    marker.style.left = `${(Math.min(snap.now, span) / span) * 100}%`;
    $(".lane-state", lane).textContent = stateLabel(st, true);
  }
  $("#yard-now-line").style.left = `${(Math.min(snap.now, span) / span) * 100}%`;
}

function renderEvents(snap) {
  const tbody = $("#event-body");
  const rows = [].concat(snap.events).reverse().map((ev) => {
    const tr = document.createElement("tr");
    tr.dataset.type = ev.type;
    const time = document.createElement("td");
    time.className = "num";
    time.textContent = fmtTime(ev.time);
    tr.appendChild(time);
    const type = document.createElement("td");
    type.appendChild(badge(eventLabel(ev.type), eventKind(ev.type)));
    tr.appendChild(type);
    const side = document.createElement("td");
    side.textContent = ev.side || "—";
    tr.appendChild(side);
    const message = document.createElement("td");
    message.className = "event-message";
    message.textContent = ev.message;
    tr.appendChild(message);
    const affected = document.createElement("td");
    affected.className = "event-affected";
    affected.textContent = ev.affected && ev.affected.length ? ev.affected.join(", ") : "—";
    tr.appendChild(affected);
    return tr;
  });
  tbody.replaceChildren(...rows);
}

const EVENT_LABELS = {
  init: "初始化", reset: "重置", restart: "重启", reconnect: "重连",
  drop: "再次掉线", readvertise: "重报", eor: "报齐", withdraw: "撤销",
  advertise: "通告", advance: "推进时钟", grace_expired: "宽限到期",
  stale_ignored: "丢弃迟到消息", noop: "无操作",
  install_submit: "下发批次", install_success: "下发成功", install_failed: "下发失败",
};
function eventLabel(type) { return EVENT_LABELS[type] || type; }
function eventKind(type) {
  if (["restart", "drop", "grace_expired", "install_failed"].includes(type)) return "danger";
  if (["reconnect", "readvertise", "eor", "install_success"].includes(type)) return "info";
  if (type === "stale_ignored" || type === "install_submit") return "warn";
  return "neutral";
}

function renderMetrics(snap) {
  $("#metric-batches").textContent = snap.metrics.recompute_batches;
  $("#metric-prefixes").textContent = snap.metrics.recomputed_prefixes;
  $("#metric-last").textContent = snap.metrics.last_recomputed.length
    ? `${snap.metrics.last_recomputed.join(", ")}（${snap.metrics.last_reason}）`
    : "—";
}

/* ---------------------------------------------------------------- timeline */

/* A client-side read-only trace of *what was displayed* after each action, so
   a reviewer can see the UI never rendered a half-withdrawn table. It is not
   authoritative state. */
function renderTimeline(snap) {
  if (!state.lastSeq || snap.publish_seq <= state.lastSeq) {
    state.lastSeq = snap.publish_seq;
    return;
  }
  state.lastSeq = snap.publish_seq;
  const lastEvent = snap.events[snap.events.length - 1];
  const key = `${snap.publish_seq}`;
  if (state.timelineKeys.has(key)) return;
  const egressByPrefix = Object.fromEntries(
    snap.prefixes.map((row) => [row.prefix, row.selected.egress || "∅"])
  );
  const entry = {
    seq: snap.publish_seq,
    time: snap.now,
    label: lastEvent ? eventLabel(lastEvent.type) : "初始",
    message: lastEvent ? lastEvent.message : "",
    egressByPrefix,
  };
  state.timeline.push(entry);
  state.timelineKeys.add(key);
  if (state.timeline.length > 25) state.timeline.shift();

  const box = $("#timeline");
  const items = state.timeline
    .slice()
    .reverse()
    .map((item) => {
      const pairs = Object.entries(item.egressByPrefix)
        .map(([p, e]) => `<span class="tl-pair">${p} → <b>${e}</b></span>`)
        .join("");
      return `<li><span class="tl-time">${fmtTime(item.time)}</span>
        <span class="tl-label">${escapeHtml(item.label)}</span>
        <span class="tl-egress">${pairs}</span></li>`;
    })
    .join("");
  box.innerHTML = items || `<li class="muted">还没有操作</li>`;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}

/* ------------------------------------------------------------------ events */

function bindStaticActions() {
  const bind = (selector, action) => {
    const el = $(selector);
    if (el) el.onclick = action;
  };
  bind("#btn-restart", () => sendAction({ type: "restart", side: "A" }));
  bind("#btn-down", () => sendAction({ type: "drop", side: "A" }));
  bind("#btn-connect", () => sendAction({ type: "reconnect", side: "A" }));
  bind("#btn-eor", () => sendAction({ type: "complete", side: "A" }));

  bind("#btn-b-restart", () => sendAction({ type: "restart", side: "B" }));
  bind("#btn-b-drop", () => sendAction({ type: "drop", side: "B" }));
  bind("#btn-b-connect", () => sendAction({ type: "reconnect", side: "B" }));
  bind("#btn-b-eor", () => sendAction({ type: "complete", side: "B" }));

  bind("#btn-readv", () => {
    const prefix = $("#readv-prefix").value;
    const priorityRaw = $("#readv-priority").value.trim();
    const sessionRaw = $("#readv-session").value.trim();
    const action = { type: "readvertise", side: "A", prefix };
    if (priorityRaw) action.priority = Number(priorityRaw);
    if (sessionRaw) action.session_id = Number(sessionRaw);
    sendAction(action);
  });

  bind("#btn-b-adv", () => {
    const prefix = $("#adv-prefix").value;
    const priorityRaw = $("#adv-priority").value.trim();
    const action = { type: "advertise", side: "B", prefix };
    if (priorityRaw) action.priority = Number(priorityRaw);
    sendAction(action);
  });

  $$("button[data-advance]").forEach((btn) => {
    btn.onclick = () => sendAction({ type: "advance", seconds: Number(btn.dataset.advance) });
  });

  bind("#btn-advance-custom", () => {
    const seconds = Number($("#advance-seconds").value);
    if (!Number.isInteger(seconds) || seconds <= 0) {
      setFlash("推进秒数必须是正整数", "warn");
      return;
    }
    sendAction({ type: "advance", seconds });
  });

  bind("#btn-install", () => {
    const prefixes = Array.from(state.checkedDiff);
    if (!prefixes.length) {
      setFlash("请先勾选至少一条存在差异的前缀", "warn");
      return;
    }
    state.checkedDiff.clear();
    sendAction({ type: "install", prefixes });
  });

  bind("#btn-receipt-ok", () => sendAction({ type: "install_receipt", success: true }));
  bind("#btn-receipt-fail", () => sendAction({ type: "install_receipt", success: false }));

  bind("#btn-probe", async () => {
    const prefix = $("#probe-prefix").value;
    try {
      const body = await api("/api/probe", {
        method: "POST",
        body: JSON.stringify({ prefix }),
      });
      const p = body.probe;
      const result = $("#probe-result");
      if (p.reachable) {
        result.className = "probe-result small ok-text";
        result.textContent = `${p.prefix} 按实际转发表 → 出口 ${p.egress}`;
      } else {
        result.className = "probe-result small danger-text";
        result.textContent = `${p.prefix} 按实际转发表 → 不可达（转发表无此条目）`;
      }
    } catch (err) {
      setFlash(`试发失败：${err.message}`, "error");
    }
  });

  bind("#btn-reset", async () => {
    if (!confirm("重置为初始状态？当前演练记录会清空。")) return;
    state.timeline = [];
    state.timelineKeys = new Set();
    state.checkedDiff.clear();
    state.lastSeq = null;
    const body = await api("/api/reset", { method: "POST" });
    applySnapshot(body.state);
    setFlash("已重置", "ok");
  });
}

function fillSelect(el, prefixes) {
  el.replaceChildren(
    ...prefixes.map((p) => {
      const opt = document.createElement("option");
      opt.value = p;
      opt.textContent = p;
      return opt;
    })
  );
}

function bindPresets() {
  const select = $("#preset-select");
  PRESETS.forEach((preset) => {
    const opt = document.createElement("option");
    opt.value = preset.id;
    opt.textContent = preset.name;
    select.appendChild(opt);
  });
  const sync = () => {
    state.preset = PRESETS.find((p) => p.id === select.value) || null;
    $("#preset-hint").textContent = state.preset ? state.preset.hint : "";
    const list = $("#preset-steps");
    list.replaceChildren(
      ...(state.preset ? state.preset.steps.map((step, i) => {
        const li = document.createElement("li");
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "step-btn";
        btn.dataset.step = String(i);
        btn.textContent = `${i + 1}. ${step.label}`;
        btn.onclick = () => sendAction(step.action);
        li.appendChild(btn);
        return li;
      }) : [])
    );
  };
  select.onchange = sync;
  $("#preset-run").onclick = async () => {
    if (!state.preset) return;
    const preset = state.preset;
    if (!confirm(`依次执行「${preset.name}」的 ${preset.steps.length} 步？`)) return;
    const steps = preset.steps.slice();
    // Restart the drill from a clean slate so step numbers match the browser.
    await api("/api/reset", { method: "POST" });
    state.timeline = [];
    state.timelineKeys = new Set();
    state.checkedDiff.clear();
    state.lastSeq = null;
    let i = 0;
    const tick = async () => {
      if (i >= steps.length) {
        setFlash(`演示「${preset.name}」执行完毕`, "ok");
        return;
      }
      const step = steps[i++];
      try {
        const body = await api("/api/action", {
          method: "POST",
          body: JSON.stringify(step.action),
        });
        applySnapshot(body.state);
        setFlash(`步骤 ${i}/${steps.length}：${step.label}`, "ok");
      } catch (err) {
        setFlash(`步骤 ${i}/${steps.length} 被拒绝：${err.message}`, "warn");
        await refresh();
      }
      setTimeout(tick, 650);
    };
    tick();
  };
  sync();
}

async function boot() {
  bindStaticActions();
  bindPresets();
  const cfg = await api("/api/config").catch(() => null);
  if (cfg) {
    const prefixes = cfg.prefixes.map((p) => p.prefix);
    fillSelect($("#readv-prefix"), prefixes);
    fillSelect($("#adv-prefix"), prefixes);
    fillSelect($("#probe-prefix"), prefixes);
    $("#grace-len").textContent = `${cfg.grace_seconds}s`;
  }
  await refresh();
  setInterval(refresh, 5000);
}

boot().catch((err) => setFlash(`初始化失败：${err.message}`, "error"));
