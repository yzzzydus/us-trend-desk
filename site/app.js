"use strict";

const $ = (id) => document.getElementById(id);
const isNum = (v) => typeof v === "number" && Number.isFinite(v);

const RUN_LABEL = {
  pre_market: "pre-market research",
  us_open: "market open",
  us_mid: "midday check",
  us_close: "before close",
  daily_review: "daily review",
};
const SIGNAL_LABEL = {
  trend: "trend",
  macd: "MACD",
  rsi: "RSI",
  relative_strength: "relative strength",
  volume: "volume",
};
const INFO = {
  "Sessions recorded": "How many end-of-day account values the statistics use.",
  "Max drawdown": "The largest fall from an earlier peak, as a share of that peak.",
  "Annualised Sharpe": "Average return above cash divided by how much it moves around, scaled to a year. Hidden until there are 10 daily returns, unless the final session has closed.",
  "Daily Sharpe": "The same ratio for one day, before scaling to a year.",
  "Beta to SPY": "How much of each day's move SPY explains. Above 1 means the desk tends to move more than the market; below 0 means it moved the other way.",
  "Market part of return": "Each daily return split into the part explained by SPY (beta x SPY's move), summed since the window started.",
  "Own edge (residual)": "The part of each daily return SPY does not explain, summed since the window started. The desk's own edge.",
  "Chance Sharpe is above zero": "A probability estimate from the returns so far. Low confidence means it can move a lot as more days arrive.",
  "Annualised Sortino": "Like Sharpe, but only counts downside moves.",
  "Calmar": "Return since the start divided by the worst drawdown.",
  "1-day VaR at 95%": "On a normal day, the loss that should not be exceeded 95% of the time.",
  "Expected shortfall": "The average loss on the worst 5% of days.",
  "Risk per trade": "The most a new position may lose if its stop is hit.",
  "Guard multiplier": "A desk-wide brake set by the risk rules. It scales every new position.",
  "Defensive names below trend": "Defensive funds get half the normal risk while the market is below both averages.",
};

let CURRENCY = "USD";
let BENCH = "SPY";
let CURRENT = null;
let PENDING = null;
let STORIES = new Map();
const WATCH = { filter: "all", sort: "score", showAll: false, open: new Set() };
const RUNS_OPEN = new Set();
let CHART = null;
let dragging = false;
let PREV = null;
let DRAW_FRAME = null;
let COUNTDOWN_TIMER = null;

function motionOK() {
  return !(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}

function animateNumber(node, from, to, format, ms) {
  if (node._countFrame) {
    cancelAnimationFrame(node._countFrame);
    node._countFrame = null;
  }
  if (node._finishTimer) {
    clearTimeout(node._finishTimer);
    node._finishTimer = null;
  }
  if (!motionOK() || !isNum(to) || !isNum(from) || from === to) {
    node.textContent = format(to);
    return;
  }
  node.textContent = format(from);
  node._countDone = false;
  node._finishTimer = window.setTimeout(() => {
    node._countDone = true;
    node._finishTimer = null;
    if (node._countFrame) cancelAnimationFrame(node._countFrame);
    node._countFrame = null;
    node.textContent = format(to);
  }, ms + 150);
  const start = performance.now();
  const step = (now) => {
    if (node._countDone) return;
    const p = Math.min(1, (now - start) / ms);
    const eased = 1 - Math.pow(1 - p, 3);
    node.textContent = format(from + (to - from) * eased);
    if (p < 1) {
      node._countFrame = requestAnimationFrame(step);
    } else {
      node._countDone = true;
      node._countFrame = null;
      if (node._finishTimer) clearTimeout(node._finishTimer);
      node._finishTimer = null;
      node.textContent = format(to);
    }
  };
  node._countFrame = requestAnimationFrame(step);
}

function flashFigure(node, before, after) {
  if (!motionOK() || !isNum(before) || !isNum(after) || before === after) return;
  node.classList.remove("flash-up", "flash-down");
  void node.offsetWidth;
  node.classList.add(after > before ? "flash-up" : "flash-down");
  window.setTimeout(() => node.classList.remove("flash-up", "flash-down"), 650);
}

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function svgEl(tag, attrs) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  Object.keys(attrs || {}).forEach((key) => node.setAttribute(key, String(attrs[key])));
  return node;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function price(value, digits) {
  if (!isNum(value)) return "missing";
  return new Intl.NumberFormat("en-US", { minimumFractionDigits: digits == null ? 2 : digits,
    maximumFractionDigits: digits == null ? 2 : digits }).format(value);
}

function money(value, ccy) {
  if (!isNum(value)) return "missing";
  return new Intl.NumberFormat("en-US", { style: "currency", currency: ccy || CURRENCY,
    minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(value);
}

function signedMoney(value, ccy) {
  if (!isNum(value)) return "missing";
  return (value < 0 ? "-" : "+") + money(Math.abs(value), ccy);
}

function pct(value, digits) {
  if (!isNum(value)) return "missing";
  const d = digits == null ? 2 : digits;
  return price(Math.abs(value), d) + "%";
}

function signedPct(value, digits) {
  if (!isNum(value)) return "missing";
  return (value < 0 ? "-" : "+") + pct(value, digits);
}

function toneClass(value) {
  return isNum(value) && value < 0 ? " down" : isNum(value) && value > 0 ? " up" : "";
}

function betaText(value) {
  if (!isNum(value)) return "missing";
  if (value === 0 || Math.abs(value) >= 0.01) return price(value);
  return value > 0 ? "<0.01" : ">-0.01";
}

function compact(value) {
  if (!isNum(value)) return "missing";
  if (Math.abs(value) >= 1e9) return price(value / 1e9, 1) + "B";
  if (Math.abs(value) >= 1e6) return price(value / 1e6, 1) + "M";
  if (Math.abs(value) >= 1e3) return price(value / 1e3, 1) + "K";
  return price(value, 0);
}

function parseDay(iso) {
  if (!iso) return null;
  const d = new Date(String(iso).slice(0, 10) + "T12:00:00");
  return isNaN(d) ? null : d;
}

function dayMonth(iso) {
  const d = parseDay(iso);
  return d ? d.toLocaleDateString("en-GB", { day: "numeric", month: "short" }) : "missing";
}

function weekdayDay(iso) {
  const d = parseDay(iso);
  return d ? d.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" }) : "missing";
}

function timeOf(iso) {
  if (!iso) return "missing";
  const text = String(iso);
  return text.length >= 16 ? text.slice(11, 16) : "missing";
}

function sectionTitle(text) {
  return el("h3", "story-h", text);
}

function row(label, value, cls) {
  const line = el("div", "srow" + (cls ? " " + cls : ""));
  line.appendChild(el("span", "slabel", label));
  const val = el("span", "svalue");
  if (value instanceof Node) val.appendChild(value);
  else val.textContent = value == null || value === "" ? "missing" : String(value);
  line.appendChild(val);
  return line;
}

function header(s) {
  const state = $("state");
  const control = String(s.desk.control_state || "missing");
  state.classList.remove("run", "halt", "freeze", "stop");
  if (control === "RUN") state.classList.add("run");
  else if (control === "HALT") state.classList.add("halt");
  else if (control === "FROZEN") state.classList.add("freeze");
  else state.classList.add("stop");
  state.textContent = control === "RUN" ? "Running" : control.toLowerCase();

  const generated = Date.parse(s.generated_sgt);
  const minutes = isNaN(generated) ? null : Math.max(0, Math.round((Date.now() - generated) / 60000));
  const hours = minutes == null ? null : Math.round(minutes / 60);
  const ago = minutes == null ? "missing"
    : minutes < 1 ? "just now"
    : minutes < 60 ? minutes + (minutes === 1 ? " minute ago" : " minutes ago")
    : minutes < 1440 ? hours + (hours === 1 ? " hour ago" : " hours ago")
    : Math.round(minutes / 1440) + " days ago";
  const next = s.desk.next_run || {};
  const when = next.run && next.run !== "missing" && next.session_date
    ? " Next run " + weekdayDay(next.session_date) + " " + timeOf(next.time_sgt) + "."
    : "";
  $("fresh").textContent = "Updated " + ago + "." + when;
}

function hero(s, b) {
  $("verdict").textContent = s.desk.verdict || "The market read is unavailable. The desk is not trading.";
  $("rule").textContent = s.desk.rule_state || "missing";
  const needle = $("needle");
  const marks = $("marks");
  const levels = $("levels");
  clear(marks);
  clear(levels);
  if (b.status !== "ok") {
    needle.hidden = true;
    needle.style.left = "0%";
    $("need").textContent = "Levels missing.";
    $("asof").textContent = "";
    return;
  }
  needle.hidden = false;
  needle.style.left = b.position_pct + "%";
  const at = Math.min(Math.max(b.position_pct, 9), 91);
  const now = el("div", "now");
  now.style.left = at + "%";
  now.appendChild(el("b", null, price(b.close)));
  now.appendChild(document.createTextNode(BENCH + " now"));
  marks.appendChild(now);

  levels.appendChild(document.createTextNode("20-day "));
  levels.appendChild(el("b", null, price(b.ma_fast)));
  levels.appendChild(document.createTextNode(" · 50-day "));
  levels.appendChild(el("b", null, price(b.ma_slow)));

  const need = $("need");
  clear(need);
  if (b.state === "below_both" && isNum(b.need_pct)) {
    need.appendChild(document.createTextNode(BENCH + " needs to rise "));
    need.appendChild(el("strong", null, pct(b.need_pct)));
    need.appendChild(document.createTextNode(" to leave the downtrend."));
  } else if (b.state === "above_one") {
    need.textContent = BENCH + " is above one average and below the other.";
  } else {
    need.textContent = BENCH + " is above both averages.";
  }
  $("asof").textContent = "Close and averages as of " + weekdayDay(b.as_of) + " (settled daily bars).";
}

function account(s) {
  const a = s.account || {};
  const b = s.benchmark || {};
  if (a.status !== "ok") {
    $("value").textContent = "missing";
    $("pl").textContent = "No equity record yet.";
    $("cmp").textContent = "";
    PREV = null;
    return;
  }
  const before = PREV;
  animateNumber($("value"), before ? before.value : 0, a.total_value,
    (v) => money(v), 800);
  if (before) flashFigure($("value"), before.value, a.total_value);
  const dd = isNum(a.drawdown_pct) && a.drawdown_pct === 0
    ? " No drawdown."
    : " Drawdown " + pct(a.drawdown_pct) + ".";
  const pl = $("pl");
  pl.textContent = signedMoney(a.total_pnl_usd) + " since " + dayMonth(b.window_start) + "." + dd;
  if (before) flashFigure(pl, before.pnl, a.total_pnl_usd);
  const cmp = $("cmp");
  clear(cmp);
  cmp.appendChild(document.createTextNode("Since " + dayMonth(b.window_start)));
  cmp.appendChild(el("br"));
  const desk = el("span", "d" + (a.total_pnl_pct < 0 ? " down" : a.total_pnl_pct > 0 ? " up" : ""));
  animateNumber(desk, before ? before.desk : 0, a.total_pnl_pct,
    (v) => "Desk " + signedPct(v), 800);
  if (before) flashFigure(desk, before.desk, a.total_pnl_pct);
  cmp.appendChild(desk);
  cmp.appendChild(el("br"));
  const spyTone = isNum(b.change_pct) ? (b.change_pct < 0 ? " down" : b.change_pct > 0 ? " up" : "") : "";
  const spy = el("span", "s" + spyTone);
  animateNumber(spy, before ? before.spy : 0, b.change_pct,
    (v) => BENCH + " " + signedPct(v), 800);
  if (before) flashFigure(spy, before.spy, b.change_pct);
  cmp.appendChild(spy);
  PREV = { value: a.total_value, pnl: a.total_pnl_usd, desk: a.total_pnl_pct, spy: b.change_pct };
}

function chart(s) {
  const svg = $("chart");
  clear(svg);
  CHART = null;
  const b = s.benchmark || {};
  const pts = Array.isArray(b.points) ? b.points : [];
  const benchPct = isNum(b.change_pct) ? b.change_pct : null;
  svg.setAttribute("aria-label", "Desk " + signedPct(s.account && s.account.total_pnl_pct) + " against " +
    BENCH + " " + signedPct(benchPct) + " since " + dayMonth(b.window_start) + ".");
  if (pts.length < 2 || !b.axis) {
    svg.appendChild(svgEl("text", { x: 46, y: 34, class: "lbl" })).textContent = "Not enough days yet.";
    $("chartreadout").textContent = "The chart needs at least two daily closes.";
    return;
  }
  const ax = b.axis;
  const W = Math.max(300, Math.round(svg.clientWidth || 520));
  const H = 190, L = 46, R = 58, T = 18, B = 32;
  svg.setAttribute("viewBox", "0 0 " + W + " " + H);
  const plotR = W - R;
  const span = Math.max(1, pts.length - 1);
  const x = (i) => L + i * (plotR - L) / span;
  const y = (v) => T + (ax.max - v) / (ax.max - ax.min) * (H - T - B);
  const desk = pts.map((p) => p.desk - 100);
  const bench = pts.map((p) => p.benchmark - 100);
  const pointText = (arr) => arr.map((v, i) => x(i).toFixed(1) + "," + y(v).toFixed(1)).join(" ");

  (ax.ticks || []).forEach((t) => {
    const yy = y(t).toFixed(1);
    svg.appendChild(svgEl("line", { class: "grid", x1: L, y1: yy, x2: plotR, y2: yy }));
    const label = svgEl("text", { class: "lbl", x: L - 8, y: (Number(yy) + 4).toFixed(1),
      "text-anchor": "end" });
    label.textContent = t.toFixed(0) + "%";
    svg.appendChild(label);
  });
  const gap = svgEl("polygon", { class: "gap", points: pointText(desk) + " " +
    pointText(bench).split(" ").reverse().join(" ") });
  const drawable = svgEl("g", { class: "draw" });
  drawable.appendChild(gap);
  drawable.appendChild(svgEl("polyline", { class: "bench", points: pointText(bench) }));
  drawable.appendChild(svgEl("polyline", { class: "desk", points: pointText(desk) }));
  svg.appendChild(drawable);
  if (DRAW_FRAME) {
    cancelAnimationFrame(DRAW_FRAME);
    DRAW_FRAME = null;
  }
  if (motionOK()) {
    const clipId = "chartclip-" + Math.random().toString(36).slice(2, 8);
    const clip = svgEl("clipPath", { id: clipId });
    const reveal = svgEl("rect", { x: 0, y: 0, width: 0, height: H });
    clip.appendChild(reveal);
    svg.appendChild(clip);
    drawable.setAttribute("clip-path", "url(#" + clipId + ")");
    let drawn = false;
    window.setTimeout(() => {
      if (drawn) return;
      drawn = true;
      reveal.setAttribute("width", plotR.toFixed(1));
    }, 950);
    const startAt = performance.now();
    const step = (now) => {
      if (drawn) return;
      const p = Math.min(1, (now - startAt) / 900);
      const eased = 1 - Math.pow(1 - p, 3);
      reveal.setAttribute("width", (plotR * eased).toFixed(1));
      if (p < 1) {
        DRAW_FRAME = requestAnimationFrame(step);
      } else {
        drawn = true;
        DRAW_FRAME = null;
      }
    };
    DRAW_FRAME = requestAnimationFrame(step);
  }

  const last = pts.length - 1;
  const deskY = Math.min(Math.max(y(desk[last]), T + 10), H - B - 4);
  let benchY = Math.min(Math.max(y(bench[last]), T + 10), H - B - 4);
  if (Math.abs(deskY - benchY) < 16) benchY = deskY + (deskY > (T + H - B) / 2 ? -16 : 16);
  const deskLbl = svgEl("text", { class: "nowlbl" + toneClass(desk[last]), x: W - 4,
    y: deskY.toFixed(1), "text-anchor": "end" });
  deskLbl.textContent = signedPct(desk[last]);
  const benchLbl = svgEl("text", { class: "benchnote" + toneClass(bench[last]), x: W - 4,
    y: benchY.toFixed(1), "text-anchor": "end" });
  benchLbl.textContent = signedPct(bench[last]);
  svg.appendChild(deskLbl);
  svg.appendChild(benchLbl);

  const idx = [0, last];
  if (pts.length > 2) idx.splice(1, 0, Math.floor(last / 2));
  idx.forEach((i, k) => {
    const anchor = k === 0 ? "start" : k === idx.length - 1 ? "end" : "middle";
    const label = svgEl("text", { class: "lbl", x: x(i).toFixed(1), y: H - 8,
      "text-anchor": anchor });
    label.textContent = dayMonth(pts[i].date);
    svg.appendChild(label);
  });

  const cross = svgEl("g", { class: "cross", hidden: "hidden" });
  const line = svgEl("line", { class: "cross-line", y1: T, y2: H - B });
  const dDot = svgEl("circle", { class: "cross-desk", r: 3.5 });
  const bDot = svgEl("circle", { class: "cross-bench", r: 3.5 });
  cross.appendChild(line);
  cross.appendChild(bDot);
  cross.appendChild(dDot);
  svg.appendChild(cross);

  CHART = { svg, pts, ax, W, H, L, R, T, B, plotR, x, y, desk, bench, cross, line, dDot, bDot,
    idx: null };
  $("chartreadout").textContent = "Tap or drag the chart, or use the left and right arrow keys.";
  $("bench").textContent = BENCH;
}

function chartIndex(clientX) {
  if (!CHART) return null;
  const rect = CHART.svg.getBoundingClientRect();
  const vx = (clientX - rect.left) / Math.max(1, rect.width) * CHART.W;
  let best = 0, bestD = Infinity;
  for (let i = 0; i < CHART.pts.length; i += 1) {
    const d = Math.abs(CHART.x(i) - vx);
    if (d < bestD) { bestD = d; best = i; }
  }
  return best;
}

function setCrosshair(index) {
  if (!CHART) return;
  const i = Math.min(Math.max(index, 0), CHART.pts.length - 1);
  CHART.idx = i;
  const px = CHART.x(i);
  CHART.cross.removeAttribute("hidden");
  CHART.line.setAttribute("x1", px.toFixed(1));
  CHART.line.setAttribute("x2", px.toFixed(1));
  CHART.dDot.setAttribute("cx", px.toFixed(1));
  CHART.dDot.setAttribute("cy", CHART.y(CHART.desk[i]).toFixed(1));
  CHART.bDot.setAttribute("cx", px.toFixed(1));
  CHART.bDot.setAttribute("cy", CHART.y(CHART.bench[i]).toFixed(1));
  const gap = CHART.desk[i] - CHART.bench[i];
  const gapText = (gap < 0 ? "-" : "+") + price(Math.abs(gap), 2) + " points";
  $("chartreadout").textContent = weekdayDay(CHART.pts[i].date) + ": desk " +
    signedPct(CHART.desk[i]) + ", " + BENCH + " " + signedPct(CHART.bench[i]) +
    ", gap " + gapText + ".";
}

function clearCrosshair() {
  if (!CHART) return;
  CHART.idx = null;
  CHART.cross.setAttribute("hidden", "hidden");
  $("chartreadout").textContent = "Tap or drag the chart, or use the left and right arrow keys.";
}

function countdown(r) {
  const box = el("span", "countdown");
  const ring = svgEl("svg", { viewBox: "0 0 20 20", "aria-hidden": "true" });
  const C = 2 * Math.PI * 8;
  ring.appendChild(svgEl("circle", { class: "ring-track", cx: 10, cy: 10, r: 8 }));
  const fill = svgEl("circle", { class: "ring-fill", cx: 10, cy: 10, r: 8,
    "stroke-dasharray": C.toFixed(2), "stroke-dashoffset": C.toFixed(2) });
  ring.appendChild(fill);
  box.appendChild(ring);
  const label = el("span", "count-text", "in …");
  box.appendChild(label);
  const target = Date.parse(String(r.session_date) + "T" + String(r.time_sgt || "") + ":00+08:00");
  const tick = () => {
    if (isNaN(target)) {
      label.textContent = "time missing";
      return;
    }
    const left = target - Date.now();
    if (left <= 0) {
      label.textContent = "due now";
    } else {
      const mins = Math.ceil(left / 60000);
      const h = Math.floor(mins / 60);
      const m = mins % 60;
      if (h >= 24) label.textContent = "in " + Math.floor(h / 24) + "d " + (h % 24) + "h";
      else if (h > 0) label.textContent = "in " + h + "h " + m + "m";
      else label.textContent = "in " + m + "m";
    }
    const p = Math.min(1, Math.max(0, 1 - left / (24 * 3600 * 1000)));
    fill.setAttribute("stroke-dashoffset", (C * (1 - p)).toFixed(2));
  };
  tick();
  COUNTDOWN_TIMER = window.setInterval(tick, 60000);
  return box;
}

function tonight(s) {
  const rows = Array.isArray(s.desk.tonight) ? s.desk.tonight : [];
  const list = $("runs");
  if (COUNTDOWN_TIMER) {
    clearInterval(COUNTDOWN_TIMER);
    COUNTDOWN_TIMER = null;
  }
  clear(list);
  if (!rows.length) {
    const li = el("li", "pending");
    li.appendChild(el("span", "st", "No scheduled run left in the window."));
    list.appendChild(li);
    return;
  }
  rows.forEach((r, index) => {
    const note = r.state === "next" ? "next" : r.state === "done" ? "done"
      : r.state === "failed" ? "missed" : "";
    const key = r.session_date + ":" + r.run;
    const open = RUNS_OPEN.has(key);
    const li = el("li", r.state);
    const btn = el("button", "run");
    btn.type = "button";
    btn.setAttribute("aria-expanded", String(open));
    btn.setAttribute("aria-controls", "rundetail-" + index);
    btn.appendChild(el("span", "t", r.time_sgt));
    btn.appendChild(document.createTextNode(r.label));
    if (note) btn.appendChild(el("span", "st", note));
    btn.appendChild(el("span", "spacer"));
    if (r.state === "next") btn.appendChild(countdown(r));
    li.appendChild(btn);
    const fold = el("div", "fold" + (open ? " open" : ""));
    fold.id = "rundetail-" + index;
    fold.setAttribute("aria-hidden", String(!open));
    fold.inert = !open;
    const inner = el("div", "fold-inner");
    const detail = el("div", "run-detail");
    detail.appendChild(runDetail(r));
    inner.appendChild(detail);
    fold.appendChild(inner);
    li.appendChild(fold);
    btn.addEventListener("click", () => {
      const willOpen = !RUNS_OPEN.has(key);
      if (willOpen) RUNS_OPEN.add(key);
      else RUNS_OPEN.delete(key);
      btn.setAttribute("aria-expanded", String(willOpen));
      fold.classList.toggle("open", willOpen);
      fold.setAttribute("aria-hidden", String(!willOpen));
      fold.inert = !willOpen;
    });
    list.appendChild(li);
  });
}

function runDetail(r) {
  const box = el("div", "run-box");
  const d = r.detail || {};
  const status = d.status || (r.state === "done" ? "done" : r.state === "failed" ? "failed" : "not started");
  const lines = [row("Status", status)];
  if (d.started_sgt) lines.push(row("Started", weekdayDay(d.started_sgt) + " " + timeOf(d.started_sgt)));
  if (d.finished_sgt) lines.push(row("Finished", weekdayDay(d.finished_sgt) + " " + timeOf(d.finished_sgt)));
  if (!d.started_sgt && status === "not started") {
    lines.push(row("Scheduled", weekdayDay(r.session_date) + " " + r.time_sgt));
  }
  lines.forEach((line) => box.appendChild(line));
  const rules = Array.isArray(d.rules_fired) ? d.rules_fired : [];
  const rulesBox = el("div", "run-block");
  rulesBox.appendChild(el("h4", null, "Rules fired"));
  if (rules.length) {
    const ul = el("ul", "plain");
    rules.forEach((rule) => ul.appendChild(el("li", null, plainRule(rule))));
    rulesBox.appendChild(ul);
  } else {
    rulesBox.appendChild(el("p", "muted", "No rules recorded for this run."));
  }
  box.appendChild(rulesBox);
  const alerts = Array.isArray(d.alerts) ? d.alerts : [];
  const alertBox = el("div", "run-block");
  alertBox.appendChild(el("h4", null, "Alert"));
  if (alerts.length) {
    const ul = el("ul", "plain");
    alerts.forEach((a) => ul.appendChild(el("li", null, a)));
    alertBox.appendChild(ul);
  } else {
    alertBox.appendChild(el("p", "muted", "No alert recorded."));
  }
  box.appendChild(alertBox);
  return box;
}

function allowedNow(r, regime) {
  return regime !== "below_both" || Boolean(r.defensive);
}

function checkText(key, check) {
  if (!check || typeof check !== "object") return "Value missing.";
  return typeof check.text === "string" && check.text ? check.text : "Value missing.";
}

function sparkline(spark) {
  const wrap = el("div", "spark");
  const svg = svgEl("svg", { viewBox: "0 0 132 34", role: "img", "aria-label": "20-day price line" });
  const closes = spark && Array.isArray(spark.closes) ? spark.closes.filter(isNum) : [];
  if (closes.length < 2) {
    svg.setAttribute("aria-label", "Not enough days for a price line.");
    wrap.appendChild(svg);
    wrap.appendChild(el("span", "spark-note", "Not enough days"));
    return wrap;
  }
  const lo = Math.min.apply(null, closes);
  const hi = Math.max.apply(null, closes);
  const span = hi - lo || 1;
  const points = closes.map((v, i) => {
    const x = 3 + i * 126 / (closes.length - 1);
    const y = 31 - (v - lo) / span * 28;
    return x.toFixed(1) + "," + y.toFixed(1);
  }).join(" ");
  svg.appendChild(svgEl("polyline", { points, class: "sparkline" }));
  svg.setAttribute("aria-label", spark.n + "-day price, " + signedPct((closes[closes.length - 1] / closes[0] - 1) * 100));
  wrap.appendChild(svg);
  wrap.appendChild(el("span", "spark-note", spark.n + " days"));
  return wrap;
}

function watchPanel(r) {
  const box = el("div", "checks");
  const checks = r.checks || {};
  if (checks.status !== "ok") {
    box.appendChild(el("p", "muted", checks.reason || "No check values saved for this name."));
    return box;
  }
  const keys = ["trend", "macd", "rsi", "relative_strength", "volume"];
  const passed = keys.filter((key) => checks[key] && checks[key].pass).length;
  box.appendChild(el("p", "check-note", "As of " + dayMonth(checks.as_of) + ". " + passed + " of 5 pass."));
  const list = el("ul", "check-list");
  keys.forEach((key) => {
    const check = checks[key];
    const li = el("li", check && check.pass ? "pass" : "miss");
    li.appendChild(el("span", "chk", check && check.pass ? "Pass" : "Miss"));
    li.appendChild(el("span", "chk-text", checkText(key, check)));
    list.appendChild(li);
  });
  box.appendChild(list);
  box.appendChild(sparkline(r.spark));
  if (r.skeptic_reason) {
    const vote = r.skeptic_vote ? r.skeptic_vote + ". " : "";
    box.appendChild(el("p", "skep", "Skeptic: " + vote + r.skeptic_reason));
  } else {
    box.appendChild(el("p", "skep muted", "No Skeptic note recorded for this session."));
  }
  return box;
}

const RULE_TEXT = {
  "entry.min_catalyst_score": "blocked by the news check",
  "entry.min_technical_score": "price score below the bar",
  "entry.max_gap_atr": "the opening gap was too wide",
  "regime.below_both": "market below both moving averages",
  "skeptic.vote": "waiting on the Skeptic",
  "skeptic.missing": "Skeptic vote missing",
};

function plainRule(text) {
  const s = String(text || "");
  const at = s.indexOf(":");
  const head = at >= 0 ? s.slice(0, at) : s;
  const tail = at >= 0 ? s.slice(at) : "";
  if (head.indexOf(".") < 0) return s;
  return (RULE_TEXT[head] || head.split(".").pop().replace(/_/g, " ")) + tail;
}

function plainReason(r) {
  const text = String(r.reason_text || "").trim();
  if (text) return text;
  const code = String(r.reason || "").trim();
  if (!code) return "No reason recorded.";
  const mapped = plainRule(code);
  const sentence = mapped.charAt(0).toUpperCase() + mapped.slice(1);
  return /[.!?]$/.test(sentence) ? sentence : sentence + ".";
}

function watchRow(r, index, regime) {
  const li = el("li");
  const open = WATCH.open.has(r.ticker);
  const btn = el("button", "row");
  btn.type = "button";
  btn.setAttribute("aria-expanded", String(open));
  btn.setAttribute("aria-controls", "checkpanel-" + index);
  btn.appendChild(el("span", "tk", r.ticker));
  const dots = el("span", "dots");
  dots.setAttribute("role", "img");
  const keys = ["trend", "macd", "rsi", "relative_strength", "volume"];
  let on = 0;
  keys.forEach((key) => {
    const dot = el("i", r.components && r.components[key] ? "on" : "");
    dot.setAttribute("title", SIGNAL_LABEL[key]);
    if (r.components && r.components[key]) on += 1;
    dots.appendChild(dot);
  });
  dots.setAttribute("aria-label", on + " of 5 signals");
  btn.appendChild(dots);
  const allowed = allowedNow(r, regime);
  const status = String(r.status || "");
  const waiting = String(r.display_status || "") === "waiting";
  const chip = waiting ? ["Waiting", "waiting"]
    : !allowed ? ["Blocked", "blocked"]
    : status === "waiting" ? ["Waiting", "waiting"]
    : status === "candidate" ? ["Candidate", "neutral"]
    : status === "open" ? ["Open", "neutral"]
    : [status ? status.charAt(0).toUpperCase() + status.slice(1) : "No status", "neutral"];
  btn.appendChild(el("span", "wlchip " + chip[1], chip[0]));
  const why = el("span", "why");
  if (waiting) {
    why.appendChild(document.createTextNode(r.reason_text || "Defensive, allowed."));
  } else {
    why.appendChild(el("b", null, isNum(r.score) ? r.score + " of 5." : "No score."));
    why.appendChild(document.createTextNode(" " + plainReason(r)));
  }
  btn.appendChild(why);
  li.appendChild(btn);
  const fold = el("div", "fold" + (open ? " open" : ""));
  fold.id = "checkpanel-" + index;
  fold.setAttribute("aria-hidden", String(!open));
  fold.inert = !open;
  const inner = el("div", "fold-inner");
  inner.appendChild(watchPanel(r));
  fold.appendChild(inner);
  li.appendChild(fold);
  btn.addEventListener("click", () => {
    const willOpen = !WATCH.open.has(r.ticker);
    if (willOpen) WATCH.open.add(r.ticker);
    else WATCH.open.delete(r.ticker);
    btn.setAttribute("aria-expanded", String(willOpen));
    fold.classList.toggle("open", willOpen);
    fold.setAttribute("aria-hidden", String(!willOpen));
    fold.inert = !willOpen;
  });
  if (!allowedNow(r, regime)) li.classList.add("blocked");
  return li;
}

function watch(s) {
  const rows = (s.watchlist && Array.isArray(s.watchlist.rows)) ? s.watchlist.rows : [];
  const regime = (s.desk.baro && s.desk.baro.state) || "";
  let list = rows.filter((r) => {
    if (WATCH.filter === "waiting") return String(r.display_status || "") === "waiting";
    if (WATCH.filter === "allowed") return allowedNow(r, regime);
    if (WATCH.filter === "blocked") return !allowedNow(r, regime);
    return true;
  });
  list = list.slice();
  list.sort((a, b) => {
    const ga = regime === "below_both" && a.defensive ? 0 : 1;
    const gb = regime === "below_both" && b.defensive ? 0 : 1;
    if (ga !== gb) return ga - gb;
    if (WATCH.sort === "name") return String(a.ticker).localeCompare(String(b.ticker));
    const sa = isNum(a.score) ? a.score : -1;
    const sb = isNum(b.score) ? b.score : -1;
    if (sa !== sb) return sb - sa;
    return String(a.ticker).localeCompare(String(b.ticker));
  });
  const shown = WATCH.showAll ? list : list.slice(0, 5);
  const wrap = $("watchrows");
  clear(wrap);
  if (!shown.length) {
    const li = el("li");
    li.appendChild(el("span", "why", "No names match this filter."));
    wrap.appendChild(li);
  }
  shown.forEach((r, index) => wrap.appendChild(watchRow(r, index, regime)));
  $("watchcount").textContent = list.length + " of " + rows.length + " names" +
    (regime === "below_both" ? " · allowed names first" : "") + ".";
  const more = $("watchmore");
  if (list.length > 5) {
    more.hidden = false;
    more.textContent = WATCH.showAll ? "Show top 5" : "See all " + list.length + " names";
    more.setAttribute("aria-expanded", String(WATCH.showAll));
  } else {
    more.hidden = true;
  }
}

function storyButton(label, id, cls) {
  if (!STORIES.has(id)) return el("span", null, label);
  const btn = el("button", "linkrow" + (cls ? " " + cls : ""));
  btn.type = "button";
  btn.textContent = label;
  btn.addEventListener("click", () => openStory(id));
  return btn;
}

function positions(s) {
  const rows = Array.isArray(s.positions) ? s.positions : [];
  const box = $("positions");
  clear(box);
  if (!rows.length) {
    box.appendChild(el("p", "empty", "No open positions. The desk buys only when every check passes."));
  } else {
    const ul = el("ul", "pos");
    rows.forEach((p) => {
      const li = el("li");
      const id = p.trade_id || "pos:" + p.ticker;
      li.appendChild(storyButton(p.ticker + " " + p.shares + " shares", id, "pos-main"));
      const side = el("span", "side");
      side.appendChild(document.createTextNode("Entry " + price(p.entry) + " · Stop " + price(p.stop) +
        " · Last " + price(p.last)));
      side.appendChild(el("br"));
      side.appendChild(document.createTextNode("Unrealised " + signedMoney(p.unrealised_usd) + " (" +
        signedPct(p.unrealised_pct) + ")"));
      li.appendChild(side);
      ul.appendChild(li);
    });
    box.appendChild(ul);
  }

  const orders = $("orders");
  clear(orders);
  const orderRows = Array.isArray(s.orders) ? s.orders : [];
  if (!orderRows.length) {
    orders.appendChild(el("li", "muted", "No orders recorded."));
  }
  orderRows.forEach((o) => {
    const li = el("li");
    const label = (o.side || "") + " " + (o.qty == null ? "missing" : o.qty) + " " + (o.ticker || "") +
      " at " + price(o.price);
    const meta = o.status === "working" ? "Working · " + (o.session_date || "date missing")
      : (o.ts_sgt ? weekdayDay(o.ts_sgt) + " " + timeOf(o.ts_sgt) : "date missing");
    if (o.story_id) li.appendChild(storyButton(label, o.story_id, "order-main"));
    else li.appendChild(el("span", "order-main", label));
    const sub = el("span", "side");
    sub.appendChild(document.createTextNode(meta));
    if (o.order_id) {
      sub.appendChild(el("br"));
      sub.appendChild(document.createTextNode("Order " + o.order_id));
    }
    if (o.remark) {
      sub.appendChild(el("br"));
      sub.appendChild(document.createTextNode(o.remark));
    }
    li.appendChild(sub);
    orders.appendChild(li);
  });

  const test = $("testtrades");
  clear(test);
  const trades = Array.isArray(s.desk.test_trades) ? s.desk.test_trades : [];
  trades.forEach((t) => {
    const line = el("div", "test-line");
    const when = dayMonth(t.exit_date);
    const pnl = isNum(t.pnl_net) ? " for " + signedMoney(t.pnl_net) + " after fees" : "";
    const label = "Earlier: bought and sold " + t.shares + " " + t.ticker + " on " + when + pnl;
    if (t.trade_id) line.appendChild(storyButton(label, t.trade_id, "test-main"));
    else line.appendChild(el("span", null, label));
    line.appendChild(el("span", "tag", "Test trade"));
    test.appendChild(line);
  });
}

function openStory(id) {
  const story = STORIES.get(id);
  const dialog = $("story");
  if (!story) return;
  $("storytitle").textContent = (story.ticker || "Trade") + " · " +
    (story.kind === "closed" ? "closed trade" : story.kind === "open" ? "open position" : "working order") +
    (story.test_fire ? " · Test trade" : "");
  const body = $("storybody");
  clear(body);

  const meta = el("div", "story-meta");
  meta.appendChild(el("span", "tag", story.kind === "closed" ? "Closed" : story.kind === "open" ? "Open" : "Working"));
  if (story.test_fire) meta.appendChild(el("span", "tag", "Test trade"));
  body.appendChild(meta);

  const signalBox = el("section", "story-sec");
  signalBox.appendChild(sectionTitle("Signal"));
  if (story.signal && story.signal.status === "ok") {
    signalBox.appendChild(row("Score", (isNum(story.signal.score) ? story.signal.score : "missing") +
      " of 5" + (story.signal.as_of ? " on " + dayMonth(story.signal.as_of) : "")));
    const parts = Object.keys(SIGNAL_LABEL).map((key) => {
      const on = story.signal.components && story.signal.components[key];
      return SIGNAL_LABEL[key] + " " + (on ? "pass" : "miss");
    });
    signalBox.appendChild(row("Checks", parts.join(", ")));
  } else {
    signalBox.appendChild(row("Score", (story.signal && story.signal.reason) || "Not recorded."));
  }
  body.appendChild(signalBox);

  const scoutBox = el("section", "story-sec");
  scoutBox.appendChild(sectionTitle("Scout catalyst"));
  if (story.scout && story.scout.status === "ok") {
    scoutBox.appendChild(row("Catalyst", (story.scout.label || "No label") + " · score " +
      (isNum(story.scout.score) ? story.scout.score : "missing")));
    scoutBox.appendChild(row("Note", story.scout.note || "No note."));
  } else {
    scoutBox.appendChild(row("Note", (story.scout && story.scout.reason) || "Not recorded."));
  }
  body.appendChild(scoutBox);

  const skepBox = el("section", "story-sec");
  skepBox.appendChild(sectionTitle("Skeptic vote"));
  if (story.skeptic && story.skeptic.status === "ok") {
    skepBox.appendChild(row("Vote", story.skeptic.vote || "missing"));
    skepBox.appendChild(row("Reason", story.skeptic.reason || "No reason."));
  } else {
    skepBox.appendChild(row("Vote", (story.skeptic && story.skeptic.reason) || "Not recorded."));
  }
  body.appendChild(skepBox);

  const risk = story.risk || {};
  const riskBox = el("section", "story-sec");
  riskBox.appendChild(sectionTitle("Risk sizing"));
  riskBox.appendChild(row("Entry", money(risk.entry)));
  riskBox.appendChild(row("Stop", money(risk.stop)));
  riskBox.appendChild(row("Risk per share", risk.risk_per_share == null ? "missing" : money(risk.risk_per_share)));
  riskBox.appendChild(row("Risk at stop", risk.risk_usd == null ? "missing" : money(risk.risk_usd)));
  riskBox.appendChild(row("Share of equity", risk.risk_pct == null ? "missing" : pct(risk.risk_pct, 3)));
  body.appendChild(riskBox);

  const orderBox = el("section", "story-sec");
  orderBox.appendChild(sectionTitle("Orders and fills"));
  const orders = Array.isArray(story.orders) ? story.orders : [];
  if (!orders.length) orderBox.appendChild(el("p", "muted", "No fills recorded."));
  orders.forEach((o) => {
    const card = el("div", "fill");
    card.appendChild(el("p", "fill-head", (o.side || "Order") + " " + (o.qty == null ? "missing" : o.qty) +
      " at " + price(o.price)));
    if (o.fee != null) card.appendChild(el("p", "muted", "Fee " + money(o.fee)));
    if (o.order_id) card.appendChild(el("p", "muted", "Order id " + o.order_id));
    if (o.remark) card.appendChild(el("p", "muted", "Remark " + o.remark));
    if (o.ts_sgt) card.appendChild(el("p", "muted", weekdayDay(o.ts_sgt) + " " + timeOf(o.ts_sgt)));
    orderBox.appendChild(card);
  });
  body.appendChild(orderBox);

  const exitBox = el("section", "story-sec");
  exitBox.appendChild(sectionTitle("Exit"));
  if (story.exit) {
    exitBox.appendChild(row("Type", story.exit.type || "missing"));
    exitBox.appendChild(row("Price", money(story.exit.price)));
    exitBox.appendChild(row("Date", dayMonth(story.exit.date)));
    exitBox.appendChild(row("Profit after fees", story.pnl_net == null ? "missing" : signedMoney(story.pnl_net)));
    exitBox.appendChild(row("R multiple", story.r == null ? "missing" : price(story.r, 3)));
    exitBox.appendChild(row("Reason", story.exit.reason || "No reason recorded."));
  } else {
    exitBox.appendChild(row("Status", story.kind === "pending" ? "Waiting to fill. No exit yet." : "Still open."));
  }
  body.appendChild(exitBox);

  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.setAttribute("open", "open");
  dialog.classList.remove("in");
  void dialog.offsetWidth;
  dialog.classList.add("in");
  $("storyclose").focus();
}

function closeStory() {
  const dialog = $("story");
  dialog.classList.remove("in");
  const shut = () => {
    if (typeof dialog.close === "function") dialog.close();
    else dialog.removeAttribute("open");
  };
  if (motionOK()) window.setTimeout(shut, 200);
  else shut();
}

function showSkeleton() {
  const value = $("value");
  clear(value);
  value.appendChild(el("span", "sk sk-big"));
  const pl = $("pl");
  clear(pl);
  pl.appendChild(el("span", "sk sk-mid"));
  const cmp = $("cmp");
  clear(cmp);
  cmp.appendChild(el("span", "sk sk-mid"));

  const runs = $("runs");
  clear(runs);
  for (let i = 0; i < 4; i += 1) {
    const li = el("li", "sk-li");
    li.appendChild(el("span", "sk"));
    runs.appendChild(li);
  }

  const rows = $("watchrows");
  clear(rows);
  for (let i = 0; i < 5; i += 1) {
    const li = el("li", "sk-li");
    const line = el("div", "sk-row");
    line.appendChild(el("span", "sk sk-tk"));
    line.appendChild(el("span", "sk sk-dots"));
    line.appendChild(el("span", "sk"));
    li.appendChild(line);
    rows.appendChild(li);
  }

  const orders = $("orders");
  clear(orders);
  for (let i = 0; i < 3; i += 1) {
    const li = el("li", "sk-li");
    li.appendChild(el("span", "sk"));
    orders.appendChild(li);
  }
}

function risk(s) {
  const r = s.risk || {};
  const a = s.account || {};
  const rows = [];
  rows.push(["Sessions recorded", isNum(r.sessions) ? String(r.sessions) : "missing"]);
  rows.push(["Max drawdown", isNum(r.max_dd_pct) ? pct(r.max_dd_pct) : "missing"]);

  const sh = r.sharpe || {};
  const gate = isNum(sh.min_returns) ? sh.min_returns : 10;
  const enough = sh.status === "ok";
  if (sh.final === true) {
    const days = isNum(sh.n) ? sh.n : "missing";
    rows.push(["Annualised Sharpe", (isNum(sh.sharpe_annualised) ? price(sh.sharpe_annualised) : "missing") +
      " · n = " + days + " days"]);
    rows.push(["Daily Sharpe", isNum(sh.sharpe_daily) ? price(sh.sharpe_daily, 3) : "missing"]);
  } else {
    rows.push(["Annualised Sharpe", enough ? price(sh.sharpe_annualised) :
      "Not enough days yet (" + (isNum(sh.n) ? sh.n : 0) + " of " + gate + ")"]);
  }
  const psr = r.probabilistic_sharpe || {};
  rows.push(["Chance Sharpe is above zero", psr.status === "ok"
    ? Math.round(psr.psr_vs_zero * 100) + "%" + (enough ? "" : ", low confidence")
    : "missing"]);

  const bt = r.beta || {};
  const betaGate = isNum(bt.min_returns) ? bt.min_returns : 5;
  const betaFull = isNum(bt.full_returns) ? bt.full_returns : 10;
  const betaOk = bt.status === "ok";
  const betaN = isNum(bt.n) ? bt.n : 0;
  const rough = betaOk && betaN < betaFull ? " (rough · " + betaN + " of " + betaFull + " days)" : "";
  rows.push(["Beta to SPY", betaOk ? betaText(bt.desk_beta) + rough : "Not enough days yet"]);
  rows.push(["Market part of return", betaOk ? signedPct(bt.market_sum_pct, 3) + (rough ? " (rough)" : "")
    : "Not enough days yet"]);
  rows.push(["Own edge (residual)", betaOk ? signedPct(bt.residual_sum_pct, 3) + (rough ? " (rough)" : "")
    : "Not enough days yet"]);

  rows.push(["Annualised Sortino", r.sortino && r.sortino.status === "ok"
    ? price(r.sortino.sortino_annualised) : "Not enough days yet"]);
  rows.push(["Calmar", isNum(r.calmar) ? price(r.calmar)
    : (isNum(r.max_dd_pct) && r.max_dd_pct === 0 ? "No drawdown yet" : "missing")]);

  const v = r.var_es || {};
  rows.push(["1-day VaR at 95%", v.status === "ok" ? pct(v.var_1d_pct) :
    "Not enough days yet (" + (isNum(v.n) ? v.n : 0) + " of " + (isNum(v.min_returns) ? v.min_returns : 20) + ")"]);
  rows.push(["Expected shortfall", v.status === "ok" ? pct(v.es_1d_pct) : "Not enough days yet"]);

  const rp = s.desk.risk_per_trade || {};
  rows.push(["Risk per trade", isNum(rp.effective_pct) ? pct(rp.effective_pct) + " of equity" : "missing"]);
  rows.push(["Guard multiplier", isNum(rp.guard_multiplier) ? price(rp.guard_multiplier, 1) + "×" : "missing"]);
  rows.push(["Defensive names below trend", isNum(rp.below_both_multiplier)
    ? "Half size (" + price(rp.below_both_multiplier, 1) + "×)" : "missing"]);

  const box = $("risk");
  clear(box);
  rows.forEach((pair, index) => {
    const item = el("div", "metric");
    item.appendChild(el("span", "mlabel", pair[0]));
    item.appendChild(el("span", "mvalue", pair[1]));
    const helpId = "riskhelp-" + index;
    const btn = el("button", "info", "?");
    btn.type = "button";
    btn.setAttribute("aria-label", "What " + pair[0] + " means");
    btn.setAttribute("aria-expanded", "false");
    btn.setAttribute("aria-controls", helpId);
    const help = el("p", "help", INFO[pair[0]] || "No explanation recorded.");
    help.id = helpId;
    help.hidden = true;
    btn.addEventListener("click", () => {
      const open = help.hidden;
      help.hidden = !open;
      btn.setAttribute("aria-expanded", String(open));
    });
    item.appendChild(btn);
    item.appendChild(help);
    box.appendChild(item);
  });
  if (isNum(a.total_value)) {
    box.appendChild(el("p", "note", "Percentages are of the competition paper account value shown above."));
  }
  box.appendChild(el("p", "note", "Beta splits each daily return into the part explained by " + BENCH +
    " and the desk's own edge. Beta and the split show from " + betaGate +
    " paired daily returns; below " + betaFull + " they are marked rough."));
}

function alerts(s) {
  const rows = Array.isArray(s.desk.alerts) ? s.desk.alerts : [];
  const box = $("alerts");
  clear(box);
  if (!rows.length) {
    box.appendChild(el("p", "detail-empty", "No alerts in the last 48 hours."));
    return;
  }
  const ul = el("ul");
  rows.forEach((a) => {
    const li = el("li");
    li.appendChild(document.createTextNode(a.note));
    if (a.ts_sgt) li.appendChild(el("span", "sub", weekdayDay(a.ts_sgt)));
    ul.appendChild(li);
  });
  box.appendChild(ul);
}

function render(s) {
  CURRENCY = (s.site && s.site.currency) || "USD";
  BENCH = (s.benchmark && s.benchmark.benchmark) || "SPY";
  CURRENT = s;
  STORIES = new Map((s.trade_stories || []).map((story) => [story.id, story]));
  header(s);
  hero(s, s.desk.baro || { status: "missing" });
  account(s);
  chart(s);
  tonight(s);
  watch(s);
  positions(s);
  risk(s);
  alerts(s);
}

function loadSnapshot() {
  return fetch("snapshot.json", { cache: "no-store" }).then((response) => {
    if (!response.ok) throw new Error("HTTP " + response.status);
    return response.json();
  });
}

function checkNew() {
  if (document.hidden) return;
  loadSnapshot().then((next) => {
    if (!CURRENT || next.generated_sgt !== CURRENT.generated_sgt) {
      PENDING = next;
      $("newdata").hidden = false;
    }
  }).catch(() => {});
}

function animateDetails() {
  document.querySelectorAll(".details details").forEach((details) => {
    const summary = details.querySelector("summary");
    const content = details.querySelector("div");
    if (!summary || !content) return;
    summary.addEventListener("click", (event) => {
      if (!motionOK()) return;
      event.preventDefault();
      if (details.open) {
        const height = content.offsetHeight;
        content.style.overflow = "hidden";
        const anim = content.animate(
          [{ height: height + "px", opacity: 1 }, { height: "0px", opacity: 0 }],
          { duration: 240, easing: "ease-in" });
        anim.onfinish = () => {
          details.open = false;
          content.style.overflow = "";
          content.style.height = "";
        };
      } else {
        details.open = true;
        const height = content.offsetHeight;
        content.style.overflow = "hidden";
        const anim = content.animate(
          [{ height: "0px", opacity: 0 }, { height: height + "px", opacity: 1 }],
          { duration: 280, easing: "ease-out" });
        anim.onfinish = () => {
          content.style.overflow = "";
          content.style.height = "";
        };
      }
    });
  });
}

function init() {
  showSkeleton();
  animateDetails();
  $("baroinfobtn").addEventListener("click", () => {
    const help = $("barohelp");
    const open = help.hidden;
    help.hidden = !open;
    $("baroinfobtn").setAttribute("aria-expanded", String(open));
  });

  document.querySelectorAll("[data-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      WATCH.filter = btn.getAttribute("data-filter");
      WATCH.showAll = false;
      document.querySelectorAll("[data-filter]").forEach((other) => {
        other.setAttribute("aria-pressed", String(other === btn));
      });
      watch(CURRENT);
    });
  });
  document.querySelectorAll("[data-sort]").forEach((btn) => {
    btn.addEventListener("click", () => {
      WATCH.sort = btn.getAttribute("data-sort");
      document.querySelectorAll("[data-sort]").forEach((other) => {
        other.setAttribute("aria-pressed", String(other === btn));
      });
      watch(CURRENT);
    });
  });
  $("watchmore").addEventListener("click", () => {
    WATCH.showAll = !WATCH.showAll;
    watch(CURRENT);
  });

  const chartNode = $("chart");
  chartNode.addEventListener("pointerdown", (event) => {
    if (!CHART) return;
    dragging = true;
    if (chartNode.setPointerCapture) chartNode.setPointerCapture(event.pointerId);
    const index = chartIndex(event.clientX);
    if (index != null) setCrosshair(index);
    event.preventDefault();
  });
  chartNode.addEventListener("pointermove", (event) => {
    if (!dragging) return;
    const index = chartIndex(event.clientX);
    if (index != null) setCrosshair(index);
  });
  ["pointerup", "pointercancel"].forEach((name) => {
    chartNode.addEventListener(name, (event) => {
      dragging = false;
      if (chartNode.releasePointerCapture && event.pointerId != null) {
        try { chartNode.releasePointerCapture(event.pointerId); } catch (e) { /* already released */ }
      }
    });
  });
  chartNode.addEventListener("keydown", (event) => {
    if (!CHART) return;
    if (event.key === "Escape") {
      clearCrosshair();
      return;
    }
    const start = CHART.idx == null ? CHART.pts.length - 1 : CHART.idx;
    if (event.key === "ArrowLeft" || event.key === "ArrowRight" || event.key === "Home" || event.key === "End") {
      event.preventDefault();
      let next = start;
      if (event.key === "ArrowLeft") next = Math.max(0, start - 1);
      if (event.key === "ArrowRight") next = Math.min(CHART.pts.length - 1, start + 1);
      if (event.key === "Home") next = 0;
      if (event.key === "End") next = CHART.pts.length - 1;
      setCrosshair(next);
    }
  });

  $("storyclose").addEventListener("click", closeStory);
  $("story").addEventListener("click", (event) => {
    if (event.target === $("story")) closeStory();
  });
  $("story").addEventListener("close", () => $("story").classList.remove("in"));
  $("newdatabtn").addEventListener("click", () => {
    if (!PENDING) return;
    const next = PENDING;
    PENDING = null;
    $("newdata").hidden = true;
    render(next);
  });

  loadSnapshot().then(render).catch((error) => {
    ["watchrows", "orders", "positions", "risk", "alerts"].forEach((id) => {
      const node = $(id);
      if (node) clear(node);
    });
    $("value").textContent = "missing";
    $("pl").textContent = "No data loaded.";
    $("fresh").textContent = "Last known data unavailable: " + error.message + ".";
    $("verdict").textContent = "The snapshot could not be loaded.";
    $("rule").textContent = "The desk keeps running; this page only shows its last saved state.";
  });
  setInterval(checkNew, 60000);
}

init();
