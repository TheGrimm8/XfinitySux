"use strict";

// All URLs are relative so they work under HA's ingress prefix.
const api = async (path, opts = {}) => {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch (_) { /* empty body */ }
  if (!res.ok) throw new Error((data && data.error) || `HTTP ${res.status}`);
  return data;
};

const $ = (sel) => document.querySelector(sel);
const el = (tag, attrs = {}, ...kids) => {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (v !== undefined && v !== null && v !== false) n.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids) if (kid != null) n.append(kid);
  return n;
};
const svgEl = (tag, attrs = {}) => {
  const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  return n;
};

// ---------------------------------------------------------------- formatting
const fmtMbps = (v) => {
  if (v === null || v === undefined) return "—";
  if (v < 0.01) return "<0.01";
  if (v < 1) return v.toFixed(2);
  if (v < 10) return v.toFixed(1);
  return Math.round(v).toLocaleString();
};
const fmtTime = (ts, withDate = false) => {
  const d = new Date(ts * 1000);
  const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (!withDate) return t;
  return d.toLocaleDateString([], { month: "short", day: "numeric" }) + " " + t;
};
const fmtAgo = (sec) => {
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return `${sec}s ago`;
  if (sec < 3600) return `${Math.round(sec / 60)} min ago`;
  if (sec < 86400) return `${Math.round(sec / 3600)} h ago`;
  return `${Math.round(sec / 86400)} d ago`;
};
const fmtDur = (sec) => {
  sec = Math.max(0, Math.round(sec));
  const m = Math.floor(sec / 60), s = sec % 60;
  if (m >= 60) return `${Math.floor(m / 60)}h ${m % 60}m`;
  return m ? `${m}:${String(s).padStart(2, "0")}` : `${s}s`;
};

// ------------------------------------------------------------------- state
let status = null;
let clockOffset = 0;      // server time - client time (s)
let hours = 24;
let history = null;
let settings = null;
const serverNow = () => Date.now() / 1000 + clockOffset;

// ------------------------------------------------------------------ status
const PHASE_STYLE = {
  starting: ["", "…"],
  healthy: ["good", "✓"],
  suspect: ["warning", "!"],
  confirming: ["warning", "!"],
  degraded: ["critical", "✕"],
  lan_issue: ["critical", "✕"],
  backoff: ["serious", "‖"],
  restarting: ["info", "↻"],
  waiting_boot: ["info", "↻"],
  waiting_recovery: ["info", "↻"],
  settling: ["info", "↻"],
};

function renderStatus(st) {
  const [cls, icon] = PHASE_STYLE[st.phase] || ["", "?"];
  const pill = $("#status-pill");
  pill.className = "pill " + cls;
  pill.querySelector(".pill-icon").textContent = icon;
  pill.querySelector(".pill-label").textContent = st.phase_label;
  $("#status-detail").textContent = st.phase_detail || defaultDetail(st);
  renderCountdown();

  $("#auto-toggle").checked = st.auto_restart;
  $("#setup-banner").hidden = st.configured;
  $("#btn-restart").disabled = !st.configured || st.cycling;

  // Throughput tile
  const lf = st.last_full;
  $("#t-mbps").textContent = lf && lf.mbps != null ? `${fmtMbps(lf.mbps)} Mbit/s` : "—";
  $("#t-mbps-sub").textContent = lf
    ? `${fmtAgo(serverNow() - lf.ts)} · threshold ${st.threshold_mbps} Mbit/s` + (lf.error && lf.error !== "timeout" ? ` · ${lf.error}` : "")
    : "Waiting for first test";

  // Quick-check strip (oldest → newest, padded on the left)
  const strip = $("#canary-strip");
  strip.replaceChildren();
  const c = st.canaries || [];
  for (let i = 0; i < 60 - c.length; i++) strip.append(el("i"));
  let okN = 0, failN = 0, msSum = 0, msN = 0;
  for (const x of c) {
    strip.append(el("i", { class: x.result, title: `${fmtTime(x.ts)} — ${x.result}${x.ms ? ` (${x.ms} ms)` : ""}` }));
    if (x.result === "ok") { okN++; msSum += x.ms; msN++; }
    if (x.result === "fail") failN++;
  }
  strip.setAttribute("aria-label", `Last ${c.length} quick checks: ${okN} passed, ${failN} failed`);
  $("#t-canary-sub").textContent = !st.canary_enabled
    ? "Disabled in settings"
    : `✓ ${okN} passed · ✕ ${failN} failed` + (msN ? ` · avg ${Math.round(msSum / msN)} ms` : "");

  // Restarts tile
  $("#t-restarts").textContent = `${st.restarts_24h} today`;
  $("#t-restarts-sub").textContent =
    `${st.restarts_7d} in 7 days · ${st.total_restarts} total` +
    (st.last_restart_ts ? ` · last ${fmtAgo(serverNow() - st.last_restart_ts)}` : "");

  // Switch tile
  $("#t-switch").textContent = st.switch_entity || "Not set";
  $("#t-switch-sub").textContent = st.switch_entity
    ? `State: ${st.switch_state || "unknown"}`
    : "Choose it in Settings";

  $("#settings-summary").textContent =
    (st.worst_case_detect_s ? `Worst-case detection ≈ ${st.worst_case_detect_s} s · ` : "") +
    `≈ ${st.data_gb_month} GB/month of test traffic`;
}

function defaultDetail(st) {
  if (st.phase === "healthy") return "Internet is working normally.";
  if (st.phase === "starting") return "Running the first tests…";
  return "";
}

function renderCountdown() {
  if (!status) return;
  const parts = [];
  if (status.outage) {
    parts.push(`Internet down for ${fmtDur(serverNow() - status.outage.start)}`);
  }
  const dq = status.discord_enabled ? status.discord_pending : 0;
  if (dq) parts.push(`${dq} Discord message${dq > 1 ? "s" : ""} waiting to send`);
  if (status.phase_until) {
    const left = status.phase_until - serverNow();
    if (left > 0) parts.push(`${fmtDur(left)} remaining`);
  }
  if (status.next_restart_allowed && status.phase !== "backoff") {
    parts.push(`Next automatic restart allowed in ${fmtDur(status.next_restart_allowed - serverNow())}`);
  }
  if (status.phase !== "starting" && !status.cycling) {
    parts.push(`Next full test in ${fmtDur(status.next_full - serverNow())}`);
  }
  $("#status-countdown").textContent = parts.join(" · ");
}

async function refreshStatus() {
  try {
    const st = await api("api/status");
    clockOffset = st.now - Date.now() / 1000;
    const phaseChanged = !status || status.phase !== st.phase || status.total_restarts !== st.total_restarts;
    status = st;
    renderStatus(st);
    $("#error-banner").hidden = true;
    if (phaseChanged) { refreshHistory(); refreshEvents(); }
  } catch (e) {
    const b = $("#error-banner");
    b.textContent = `Can't reach the add-on: ${e.message}`;
    b.hidden = false;
  }
}

// ------------------------------------------------------------------- chart
const KIND_LABEL = { full: "Full test", confirm: "Confirmation", recovery: "Recovery test", canary: "Quick check" };
const VERDICT_LABEL = {
  ok: ["good", "OK"], slow: ["critical", "Slow"], lan: ["warning", "LAN issue"],
  inconclusive: ["", "Inconclusive"], confirmed: ["critical", "Confirmed degraded"],
  primary_only: ["warning", "Primary provider only"], false_alarm: ["good", "False alarm"],
  fail: ["critical", "Failed"],
};

async function refreshHistory() {
  try {
    history = await api(`api/history?hours=${hours}`);
    renderChart();
    renderTestsTable();
  } catch (_) { /* status banner covers connectivity */ }
}

function niceTimeStep(spanSec, widthPx) {
  const target = Math.max(2, Math.floor(widthPx / 110));
  const steps = [600, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800];
  return steps.find((s) => spanSec / s <= target) || steps[steps.length - 1];
}

function renderChart() {
  const svg = $("#chart");
  const wrap = $("#chart-wrap");
  svg.replaceChildren();
  $("#tooltip").hidden = true;
  if (!history || !status) return;

  const W = wrap.clientWidth, H = wrap.clientHeight;
  const m = { l: 48, r: 14, t: 20, b: 26 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  if (iw <= 50) return;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);

  const thr = status.threshold_mbps;
  const t1 = serverNow(), t0 = history.since;
  const tests = history.tests.filter((d) => d.primary != null);
  const fails = history.canary_fails;
  const restarts = history.events.filter((e) => e.kind === "restart");

  $("#chart-empty").hidden = tests.length + fails.length + restarts.length > 0;

  // Log y scale, whole decades. Values ≤ 0.01 sit on the floor ("<0.01").
  const FLOOR = 0.01;
  const maxV = Math.max(thr * 10, 10, ...tests.map((d) => d.primary));
  const lo = Math.log10(FLOOR), hi = Math.ceil(Math.log10(maxV));
  const y = (v) => m.t + ih - ((Math.log10(Math.max(v, FLOOR)) - lo) / (hi - lo)) * ih;
  const x = (ts) => m.l + ((ts - t0) / (t1 - t0)) * iw;

  const g = svgEl("g");
  svg.append(g);

  // Gridlines + y ticks
  for (let p = lo; p <= hi; p++) {
    const v = 10 ** p, yy = y(v);
    g.append(svgEl("line", { x1: m.l, x2: m.l + iw, y1: yy, y2: yy, class: p === lo ? "baseline" : "grid" }));
    const t = svgEl("text", { x: m.l - 8, y: yy + 4, "text-anchor": "end" });
    t.textContent = v >= 1 ? v.toLocaleString() : String(+v.toFixed(2));
    g.append(t);
  }
  // X ticks
  const step = niceTimeStep(t1 - t0, iw);
  const tz = new Date().getTimezoneOffset() * 60;
  for (let ts = Math.ceil((t0 - tz) / step) * step + tz; ts <= t1; ts += step) {
    const xx = x(ts);
    if (xx < m.l + 16 || xx > m.l + iw - 16) continue;
    const t = svgEl("text", { x: xx, y: m.t + ih + 18, "text-anchor": "middle" });
    const d = new Date(ts * 1000);
    t.textContent = step >= 86400
      ? d.toLocaleDateString([], { month: "short", day: "numeric" })
      : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    g.append(t);
  }

  // Threshold reference line + label
  const ty = y(thr);
  g.append(svgEl("line", { x1: m.l, x2: m.l + iw, y1: ty, y2: ty, class: "threshold" }));
  // Label at the left edge: the newest data (and restart markers) live on the right.
  const tl = svgEl("text", { x: m.l + 6, y: ty - 5, "text-anchor": "start" });
  tl.textContent = `Threshold ${thr} Mbit/s`;
  g.append(tl);

  // Restart markers
  for (const r of restarts) {
    const xx = x(r.ts);
    if (xx < m.l || xx > m.l + iw) continue;
    g.append(svgEl("line", { x1: xx, x2: xx, y1: m.t, y2: m.t + ih, class: "restart" }));
    const lab = svgEl("text", { x: xx, y: m.t - 6, "text-anchor": "middle", class: "restart-label" });
    lab.textContent = "↻";
    g.append(lab);
  }

  // Line, broken where the add-on wasn't testing (gaps > 3 intervals).
  const gapLimit = Math.max(3 * (settings ? settings.values.full_interval_min : 10) * 60, 900);
  let path = "", prev = null;
  for (const d of tests) {
    const cmd = !prev || d.ts - prev.ts > gapLimit ? "M" : "L";
    path += `${cmd}${x(d.ts).toFixed(1)},${y(d.primary).toFixed(1)}`;
    prev = d;
  }
  if (path) g.append(svgEl("path", { d: path, class: "line" }));

  // Bad points: slow tests + failed quick-check buckets, one dot per ~4px.
  const seen = new Set();
  const bad = [
    ...tests.filter((d) => d.primary < thr).map((d) => ({ ts: d.ts, v: d.primary })),
    ...fails.map((f) => ({ ts: f.ts, v: f.mbps ?? FLOOR })),
  ];
  for (const b of bad) {
    const xx = x(b.ts), yy = y(b.v);
    const key = `${Math.round(xx / 4)}:${Math.round(yy / 4)}`;
    if (seen.has(key)) continue;
    seen.add(key);
    g.append(svgEl("circle", { cx: xx, cy: yy, r: 4, class: "bad" }));
  }

  // Hover layer
  const cross = svgEl("line", { y1: m.t, y2: m.t + ih, class: "crosshair", visibility: "hidden" });
  const dot = svgEl("circle", { r: 5, class: "hover-dot", visibility: "hidden" });
  const hit = svgEl("rect", { x: m.l, y: 0, width: iw, height: H, fill: "transparent" });
  svg.append(cross, dot, hit);

  const tip = $("#tooltip");
  const hide = () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); };
  hit.addEventListener("mouseleave", hide);
  hit.addEventListener("mousemove", (ev) => {
    const rect = svg.getBoundingClientRect();
    const mx = ev.clientX - rect.left;
    const ts = t0 + ((mx - m.l) / iw) * (t1 - t0);
    const pxToSec = (t1 - t0) / iw;

    let near = null, best = Infinity;
    for (const d of tests) { const dd = Math.abs(d.ts - ts); if (dd < best) { best = dd; near = d; } }
    const nearFail = fails.filter((f) => Math.abs(f.ts - ts) < 6 * pxToSec);
    const nearRestart = restarts.filter((r) => Math.abs(r.ts - ts) < 6 * pxToSec);
    if (near && best > 40 * pxToSec) near = null;
    if (!near && !nearFail.length && !nearRestart.length) return hide();

    tip.replaceChildren();
    const anchorTs = near ? near.ts : (nearRestart[0] || nearFail[0]).ts;
    tip.append(el("div", { class: "tt-time", text: fmtTime(anchorTs, hours > 24) }));
    if (near) {
      tip.append(el("div", { class: "tt-row" }, el("span", { text: KIND_LABEL[near.kind] || near.kind }), el("b", { text: `${fmtMbps(near.primary)} Mbit/s` })));
      if (near.secondary != null) tip.append(el("div", { class: "tt-row" }, el("span", { text: "Secondary" }), el("b", { text: `${fmtMbps(near.secondary)} Mbit/s` })));
      const v = VERDICT_LABEL[near.verdict];
      if (v) tip.append(el("div", { class: "tt-note", text: v[1] + (near.detail ? ` · ${near.detail}` : "") }));
      cross.setAttribute("x1", x(near.ts)); cross.setAttribute("x2", x(near.ts));
      dot.setAttribute("cx", x(near.ts)); dot.setAttribute("cy", y(near.primary));
      cross.setAttribute("visibility", "visible"); dot.setAttribute("visibility", "visible");
    } else {
      cross.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden");
    }
    const nf = nearFail.reduce((a, f) => a + f.count, 0);
    if (nf) tip.append(el("div", { class: "tt-note", text: `${nf} failed quick check${nf > 1 ? "s" : ""}` }));
    for (const r of nearRestart) tip.append(el("div", { class: "tt-note", text: `↻ ${r.message}` }));

    tip.hidden = false;
    const tw = tip.offsetWidth;
    let left = mx + 14;
    if (left + tw > W) left = mx - tw - 14;
    tip.style.left = `${Math.max(0, left)}px`;
    tip.style.top = `${m.t}px`;
  });
}

function renderTestsTable() {
  const tb = $("#tests-table tbody");
  tb.replaceChildren();
  const rows = [...history.tests].reverse().slice(0, 300);
  for (const d of rows) {
    const [cls, label] = VERDICT_LABEL[d.verdict] || ["", d.verdict || ""];
    tb.append(el("tr", {},
      el("td", { class: "time", text: fmtTime(d.ts, true) }),
      el("td", { text: KIND_LABEL[d.kind] || d.kind }),
      el("td", { class: "num", text: fmtMbps(d.primary) }),
      el("td", { class: "num", text: fmtMbps(d.secondary) }),
      el("td", {}, el("span", { class: `tag ${cls}`, text: label })),
      el("td", { text: d.detail || "" }),
    ));
  }
  if (!rows.length) tb.append(el("tr", {}, el("td", { colspan: 6, text: "No tests in this range." })));
}

// ------------------------------------------------------------------ events
const EVENT_STYLE = {
  restart: ["info", "Restart"], restart_ok: ["good", "Back online"], restart_failed: ["critical", "Restart didn't help"],
  recovered: ["good", "Recovered"], degraded: ["critical", "Degraded"], backoff: ["warning", "Backing off"],
  failsafe: ["warning", "Failsafe"], error: ["critical", "Error"], info: ["", "Info"],
  config: ["", "Config"], start: ["", "Started"],
};

async function refreshEvents() {
  try {
    const evs = await api("api/events?limit=200");
    const tb = $("#events-table tbody");
    tb.replaceChildren();
    for (const e of evs) {
      const [cls, label] = EVENT_STYLE[e.kind] || ["", e.kind];
      tb.append(el("tr", {},
        el("td", { class: "time", text: fmtTime(e.ts, true) }),
        el("td", {}, el("span", { class: `tag ${cls}`, text: label })),
        el("td", { text: e.message }),
      ));
    }
    if (!evs.length) tb.append(el("tr", {}, el("td", { colspan: 3, text: "Nothing yet." })));
  } catch (_) { /* ignore */ }
}

// ---------------------------------------------------------------- settings
async function loadSettings() {
  settings = await api("api/settings");
  let switches = [];
  let switchErr = null;
  try { switches = await api("api/switches"); } catch (e) { switchErr = e.message; }
  buildForm(settings, switches, switchErr);
}

function buildForm({ schema, values }, switches, switchErr) {
  const form = $("#settings-form");
  form.replaceChildren();
  const groups = new Map();
  for (const f of schema) {
    if (!groups.has(f.group)) groups.set(f.group, []);
    groups.get(f.group).push(f);
  }
  for (const [name, fields] of groups) {
    const box = el("div", { class: "fields" });
    for (const f of fields) box.append(buildField(f, values[f.key], switches, switchErr));
    form.append(el("fieldset", {}, el("legend", { class: "group", text: name }), box));
  }
}

function buildField(f, value, switches, switchErr) {
  const id = `f-${f.key}`;
  const wrap = el("div", { class: "field" + (f.key.endsWith("_url") ? " wide" : "") });
  if (f.type === "bool") {
    const cb = el("input", { type: "checkbox", id, name: f.key, checked: !!value });
    wrap.append(el("div", { class: "field-check" }, cb, el("label", { for: id, text: f.label })));
  } else {
    wrap.append(el("label", { for: id, text: f.label }));
    let input;
    if (f.type === "entity") {
      input = el("select", { id, name: f.key });
      input.append(el("option", { value: "", text: "— Choose your modem's switch —" }));
      const ids = new Set(switches.map((s) => s.entity_id));
      if (value && !ids.has(value)) input.append(el("option", { value, text: `${value} (not found)` }));
      for (const s of switches) {
        input.append(el("option", { value: s.entity_id, text: `${s.name} (${s.entity_id}) — ${s.state}` }));
      }
      input.value = value || "";
    } else if (f.type === "secret") {
      const secret = el("input", { type: "password", id, name: f.key, spellcheck: "false", autocomplete: "off" });
      secret.value = value ?? "";
      const show = el("button", { type: "button", class: "btn btn-small", text: "Show" });
      show.addEventListener("click", () => {
        const hidden = secret.type === "password";
        secret.type = hidden ? "text" : "password";
        show.textContent = hidden ? "Hide" : "Show";
      });
      const test = el("button", { type: "button", class: "btn btn-small", text: "Send test message" });
      const res = el("span", { class: "form-msg" });
      test.addEventListener("click", async () => {
        test.disabled = true; res.className = "form-msg"; res.textContent = "Sending…";
        const mention = document.getElementById("f-discord_mention");
        try {
          await api("api/discord/test", { method: "POST", body: { url: secret.value, mention: mention ? mention.value : "" } });
          res.textContent = "Sent! Check your Discord channel.";
        } catch (e) {
          res.className = "form-msg error"; res.textContent = e.message;
        } finally { test.disabled = false; }
      });
      wrap.append(el("div", { class: "secret-row" }, secret, show));
      wrap.append(el("div", { class: "secret-row" }, test, res));
    } else if (f.type === "int" || f.type === "float") {
      input = el("input", { type: "number", id, name: f.key, min: f.min, max: f.max, step: f.type === "int" ? 1 : "any" });
      input.value = value;
    } else {
      input = el("input", { type: "text", id, name: f.key, spellcheck: "false" });
      input.value = value ?? "";
    }
    if (input) wrap.append(input);
  }
  const help = f.type === "entity" && switchErr ? `Couldn't list switches: ${switchErr}` : f.help;
  if (help) wrap.append(el("div", { class: "help", text: help }));
  return wrap;
}

async function saveSettings(ev) {
  ev.preventDefault();
  const msg = $("#settings-msg");
  const body = {};
  for (const f of settings.schema) {
    const input = document.getElementById(`f-${f.key}`);
    if (!input) continue;
    body[f.key] = f.type === "bool" ? input.checked : input.value;
  }
  $("#btn-save").disabled = true;
  try {
    const res = await api("api/settings", { method: "POST", body });
    settings.values = res.values;
    msg.className = "form-msg";
    msg.textContent = "Saved.";
    refreshStatus();
  } catch (e) {
    msg.className = "form-msg error";
    msg.textContent = e.message;
  } finally {
    $("#btn-save").disabled = false;
    setTimeout(() => { if (msg.textContent === "Saved.") msg.textContent = ""; }, 4000);
  }
}

// ------------------------------------------------------------------ wiring
function wire() {
  $("#auto-toggle").addEventListener("change", async (e) => {
    try { await api("api/auto", { method: "POST", body: { enabled: e.target.checked } }); }
    catch (err) { alert(err.message); }
    refreshStatus(); refreshEvents();
  });

  $("#btn-check").addEventListener("click", async () => {
    const b = $("#btn-check");
    b.disabled = true; b.textContent = "Testing…";
    try { await api("api/check", { method: "POST" }); } catch (e) { alert(e.message); }
    setTimeout(() => { b.disabled = false; b.textContent = "Test now"; refreshStatus(); refreshHistory(); }, 4000);
  });

  const dlg = $("#confirm-dialog");
  $("#btn-restart").addEventListener("click", () => {
    $("#confirm-entity").textContent = status ? status.switch_entity : "";
    dlg.showModal();
  });
  dlg.addEventListener("close", async () => {
    if (dlg.returnValue !== "ok") return;
    try { await api("api/restart", { method: "POST", body: { reason: "Manual restart from panel" } }); }
    catch (e) { alert(e.message); }
    refreshStatus();
  });

  for (const b of document.querySelectorAll("#range button")) {
    b.addEventListener("click", () => {
      document.querySelectorAll("#range button").forEach((x) => x.classList.toggle("active", x === b));
      hours = +b.dataset.hours;
      refreshHistory();
    });
  }

  $("#settings-form").addEventListener("submit", saveSettings);
  new ResizeObserver(() => renderChart()).observe($("#chart-wrap"));
}

async function init() {
  wire();
  await refreshStatus();
  await loadSettings().catch((e) => { $("#settings-msg").textContent = e.message; });
  refreshHistory();
  refreshEvents();
  setInterval(refreshStatus, 2000);
  setInterval(renderCountdown, 1000);
  setInterval(refreshHistory, 30000);
  setInterval(refreshEvents, 15000);
}

init();
