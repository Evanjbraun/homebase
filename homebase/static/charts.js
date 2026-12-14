// Tiny inline-SVG charts. No library. Every chart has <title>/<desc> and a table view.

const NS = "http://www.w3.org/2000/svg";

function svg(tag, attrs = {}, ...children) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null) el.setAttribute(k, String(v));
  for (const c of children) if (c != null) el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return el;
}

// One consistent color per provider family across the whole app.
const FIXED = {
  claude_cli: "#c15f3c", claude_code: "#d97757", anthropic_api: "#a34a2a",
  codex_cli: "#0e8a6a", codex: "#10a37f", openai_api: "#0b6e55",
  fake: "#8c959f", homebase: "#2557d6", agent_session: "#d97757",
  triage: "#2557d6", digest: "#7c4dce", draft: "#bc4c00", ask: "#1a7f37", prep: "#9a6700", agent: "#d97757",
};
const PALETTE = ["#2557d6", "#d97757", "#10a37f", "#7c4dce", "#bc4c00", "#1a7f37", "#9a6700", "#cf222e", "#57606a"];

export function colorFor(key) {
  if (FIXED[key]) return FIXED[key];
  let h = 0;
  for (const ch of String(key)) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return PALETTE[h % PALETTE.length];
}

export function fmtTokens(n) {
  if (n == null) return "—";
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)}B`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(n >= 1e7 ? 1 : 2)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(n >= 1e4 ? 0 : 1)}k`;
  return String(n);
}

export function fmtUsd(n) {
  if (n == null) return "—";
  return n >= 100 ? `$${n.toFixed(0)}` : n >= 1 ? `$${n.toFixed(2)}` : `$${n.toFixed(3)}`;
}

export function sparkline(values, { width = 160, height = 36, title = "Trend", desc = "" } = {}) {
  const max = Math.max(1, ...values);
  const step = values.length > 1 ? width / (values.length - 1) : width;
  const pts = values.map((v, i) => [i * step, height - 2 - (v / max) * (height - 4)]);
  const line = pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  return svg("svg", { viewBox: `0 0 ${width} ${height}`, width, height, role: "img", class: "spark" },
    svg("title", {}, title), svg("desc", {}, desc),
    svg("polygon", { points: `0,${height} ${line} ${width},${height}`, class: "spark-area" }),
    svg("polyline", { points: line, class: "spark-line", fill: "none" }));
}

// rows: [{ label, total, by: {key: value} }]
export function stackedBars(rows, keys, { height = 220, title = "Daily tokens", desc = "" } = {}) {
  const width = Math.max(320, rows.length * 22);
  const pad = { l: 44, r: 8, t: 8, b: 24 };
  const max = Math.max(1, ...rows.map((r) => r.total));
  const bw = (width - pad.l - pad.r) / Math.max(1, rows.length);
  const y = (v) => pad.t + (height - pad.t - pad.b) * (1 - v / max);
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, role: "img", class: "bars", preserveAspectRatio: "none" },
    svg("title", {}, title), svg("desc", {}, desc));
  for (const frac of [0, 0.5, 1]) {
    const v = max * frac;
    root.append(svg("line", { x1: pad.l, x2: width - pad.r, y1: y(v), y2: y(v), class: "grid-line" }),
      svg("text", { x: pad.l - 6, y: y(v) + 4, class: "axis", "text-anchor": "end" }, fmtTokens(v)));
  }
  rows.forEach((r, i) => {
    let base = 0;
    const x = pad.l + i * bw + 2;
    for (const k of keys) {
      const v = r.by[k] || 0;
      if (!v) continue;
      root.append(svg("rect", { x, y: y(base + v), width: Math.max(1, bw - 4), height: Math.max(0, y(base) - y(base + v)), fill: colorFor(k) },
        svg("title", {}, `${r.label} · ${k}: ${fmtTokens(v)} tokens`)));
      base += v;
    }
    if (i % Math.ceil(rows.length / 8) === 0) {
      root.append(svg("text", { x: x + bw / 2 - 2, y: height - 6, class: "axis", "text-anchor": "middle" }, r.label.slice(5)));
    }
  });
  return root;
}

export function legend(keys, labels = {}) {
  const ul = document.createElement("ul");
  ul.className = "legend";
  for (const k of keys) {
    const li = document.createElement("li");
    const sw = document.createElement("span");
    sw.className = "swatch";
    sw.style.background = colorFor(k);
    li.append(sw, document.createTextNode(labels[k] || k));
    ul.append(li);
  }
  return ul;
}

// Wrap a chart with a "Show as table" toggle (accessible alternative).
export function withTable(chart, table, label = "chart") {
  const wrap = document.createElement("div");
  wrap.className = "chart-wrap";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "btn table-toggle";
  btn.textContent = "Show as table";
  btn.setAttribute("aria-label", `Show ${label} as a table`);
  table.hidden = true;
  btn.addEventListener("click", () => {
    table.hidden = !table.hidden;
    chart.style.display = table.hidden ? "" : "none";
    btn.textContent = table.hidden ? "Show as table" : "Show as chart";
  });
  wrap.append(btn, chart, table);
  return wrap;
}
