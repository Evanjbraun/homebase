// Analytics: tokens, API-equivalent cost, budgets, efficiency, top sessions, CSV export.

import { api } from "../api.js";
import { budgetBar } from "../cards/spend.js";
import { emptyState } from "../cards/card.js";
import { colorFor, fmtTokens, fmtUsd, legend, stackedBars, withTable } from "../charts.js";
import { h, mount, timeAgo } from "../dom.js";
import { state } from "../store.js";

export const staticView = true; // owns its data; refreshes itself on spend updates

const LABELS = {
  claude_cli: "Claude CLI (Homebase)", codex_cli: "Codex CLI (Homebase)", claude_code: "Claude Code",
  codex: "Codex", fake: "Demo provider", homebase: "Homebase jobs", agent_session: "Agent sessions",
};
const label = (k) => LABELS[k] || k || "(none)";
const COST_NOTE = "API-equivalent cost is an estimate of value at API list prices, not a bill.";

let filters = { range: "30", start: "", end: "", provider: "", model: "", origin: "", feature: "", stack: "provider" };
let mounted = null;

function query(extra = {}) {
  const q = new URLSearchParams();
  const f = { ...filters, ...extra };
  if (f.range !== "custom") {
    const end = new Date();
    const start = new Date(end.getTime() - (Number(f.range) - 1) * 86400000);
    const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    q.set("start", iso(start));
    q.set("end", iso(end));
  } else {
    if (f.start) q.set("start", f.start);
    if (f.end) q.set("end", f.end);
  }
  for (const k of ["provider", "model", "origin", "feature"]) if (f[k]) q.set(k, f[k]);
  q.set("stack", f.stack);
  return q.toString();
}

function tile(name, value, hint) {
  return h("div", { class: "tile" }, h("div", { class: "tile-name" }, name), h("div", { class: "tile-value" }, value),
    hint ? h("div", { class: "hint" }, hint) : null);
}

function select(name, options, value, all = "All") {
  return h("select", { class: "input", "aria-label": name, onchange: (e) => { filters[name.toLowerCase()] = e.target.value; load(); } },
    h("option", { value: "" }, `${name}: ${all}`),
    options.map((o) => h("option", { value: o, selected: o === value }, label(o))));
}

// Sortable table: click a header to sort by it.
function table(columns, rows, caption) {
  let sortKey = columns.find((c) => c.numeric)?.key;
  let dir = -1;
  const tbody = h("tbody");
  const fill = () => {
    const sorted = [...rows].sort((a, b) => {
      const x = a[sortKey]; const y = b[sortKey];
      return (typeof x === "number" ? (x - y) : String(x).localeCompare(String(y))) * dir;
    });
    tbody.replaceChildren(...sorted.map((r) => h("tr", {}, columns.map((c) => h("td", { class: c.numeric ? "num" : "" }, c.render ? c.render(r) : r[c.key])))));
  };
  const thead = h("thead", {}, h("tr", {}, columns.map((c) => h("th", { scope: "col", class: c.numeric ? "num" : "" },
    h("button", { type: "button", class: "sort", onclick: () => { dir = sortKey === c.key ? -dir : -1; sortKey = c.key; fill(); } }, c.title)))));
  fill();
  return h("div", { class: "data-scroll", tabindex: "0", role: "region", "aria-label": caption || "Analytics data" },
    h("table", { class: "data" }, caption ? h("caption", {}, caption) : null, thead, tbody));
}

const COLS = (keyTitle, render) => [
  { key: "key", title: keyTitle, render },
  { key: "runs", title: "Runs", numeric: true },
  { key: "tokens", title: "Tokens", numeric: true, render: (r) => fmtTokens(r.tokens) },
  { key: "cost", title: "API-eq. cost", numeric: true, render: (r) => fmtUsd(r.cost) },
];

function agentLink(sessionRef) {
  const live = state.agents.find((a) => a.session_ref && sessionRef && a.session_ref === sessionRef);
  return live ? h("a", { href: `#/agents/${encodeURIComponent(live.id)}` }, live.status === "idle" ? "view" : "view (running)") : null;
}

function draw(root, d) {
  const k = d.kpis;
  const opts = d.options;
  const controls = h("div", { class: "filters" },
    h("select", { class: "input", "aria-label": "Date range", onchange: (e) => { filters.range = e.target.value; load(); } },
      ["7", "30", "90"].map((n) => h("option", { value: n, selected: filters.range === n }, `Last ${n} days`)),
      h("option", { value: "custom", selected: filters.range === "custom" }, "Custom")),
    filters.range === "custom" ? [
      h("input", { class: "input", type: "date", value: filters.start, "aria-label": "Start date", onchange: (e) => { filters.start = e.target.value; load(); } }),
      h("input", { class: "input", type: "date", value: filters.end, "aria-label": "End date", onchange: (e) => { filters.end = e.target.value; load(); } }),
    ] : null,
    select("Provider", opts.provider, filters.provider),
    select("Model", opts.model, filters.model),
    select("Origin", opts.origin, filters.origin),
    select("Feature", opts.feature, filters.feature),
    h("a", { class: "btn", href: `/api/analytics.csv?${query()}`, download: "" }, "Export CSV"));

  const stackToggle = h("div", { class: "chips", role: "group", "aria-label": "Stack daily chart by" },
    ["provider", "origin", "feature", "model"].map((s) => h("button", { type: "button", class: `chip${filters.stack === s ? " active" : ""}`,
      "aria-pressed": String(filters.stack === s), onclick: () => { filters.stack = s; load(); } }, s)));
  const rows = d.daily.map((r) => ({ label: r.date, total: r.total, by: r.by }));
  const chart = stackedBars(rows, d.stack_keys, { title: `Daily tokens by ${d.stack}`,
    desc: rows.map((r) => `${r.label}: ${r.total}`).join("; ") });
  const dailyTable = table([{ key: "date", title: "Date" }, { key: "total", title: "Tokens", numeric: true, render: (r) => fmtTokens(r.total) },
    { key: "cost", title: "API-eq. cost", numeric: true, render: (r) => fmtUsd(r.cost) }], d.daily);

  const eff = d.efficiency;
  const meta = d.meta;
  const rl = meta.rate_limits?.codex?.primary;
  mount(root, h("div", { class: "analytics-content" }, // h() skips nulls; native append wouldn't
    h("div", { class: "topbar" }, h("h1", {}, "Analytics"),
      h("span", { class: "hint" }, meta.last_ingest ? `transcripts read ${timeAgo(meta.last_ingest)}` : meta.tracking_agents ? "reading transcripts…" : "agent tracking off")),
    controls,
    meta.ingest_error ? h("p", { class: "err" }, `Transcript ingestion failed: ${meta.ingest_error}`) : null,
    h("div", { class: "tiles" },
      tile("Tokens today", fmtTokens(k.today.tokens), k.today.pct_estimated > 20 ? `${k.today.pct_estimated}% est.` : null),
      tile("Tokens 7 days", fmtTokens(k.d7.tokens)),
      tile("Tokens 30 days", fmtTokens(k.d30.tokens)),
      tile("API-equivalent cost", fmtUsd(k.range.cost), k.range.pct_unpriced ? `${k.range.pct_unpriced}% of tokens unpriced` : "in range"),
      tile("Runs", String(k.range.runs)),
      tile("Cache hit rate", k.range.cache_hit_rate != null ? `${Math.round(k.range.cache_hit_rate * 100)}%` : "—", "cache reads ÷ (input + cache reads)"),
      tile("Avg tokens / run", fmtTokens(k.range.avg_tokens_per_run)),
      tile("Estimated", `${k.range.pct_estimated}%`, "of tokens; labelled \"est.\"")),
    h("p", { class: "hint" }, COST_NOTE, " Prices from ", h("code", {}, meta.pricing.path),
      meta.pricing.last_verified ? ` (last verified ${meta.pricing.last_verified}). ` : ". ",
      h("button", { class: "btn", type: "button", onclick: async () => { await api("POST", "/api/pricing/reload"); load(); } }, "Reload pricing"),
      meta.pricing.error ? h("span", { class: "err" }, ` pricing.toml error: ${meta.pricing.error}`) : null),
    h("section", { class: "panel section chart-panel" },
      h("h2", { class: "section-head" }, "Daily tokens", stackToggle),
      d.daily.some((r) => r.total) ? withTable(chart, dailyTable, "daily tokens") : emptyState("No usage in this range."),
      legend(d.stack_keys, LABELS)),
    meta.budgets.length || meta.budget_errors.length ? h("section", { class: "panel section pad" },
      h("h2", { class: "section-head" }, "Budgets"),
      meta.budgets.map(budgetBar),
      meta.budget_errors.map((e) => h("p", { class: "err" }, e)),
      h("p", { class: "hint" }, "At 100%, Homebase's own jobs in scope pause (on_exceed = \"pause\"). Agent sessions are reported, never throttled.")) : null,
    rl ? h("p", { class: "hint" }, `Codex rate limit: ${rl.used_percent}% of the ${Math.round(rl.window_minutes / 1440)}-day window used`,
      rl.resets_at ? `, resets ${new Date(rl.resets_at * 1000).toLocaleString()}` : "", ".") : null,
    h("div", { class: "grid-2 breakdowns" },
      h("section", { class: "panel" }, table(COLS("Provider", (r) => h("span", {}, h("span", { class: "swatch inline", dataset: { c: r.key } }), label(r.key))), d.by_provider, "By provider")),
      h("section", { class: "panel" }, table(COLS("Model", (r) => r.key || "(unknown)"), d.by_model, "By model")),
      h("section", { class: "panel" }, table(COLS("Feature", (r) => label(r.key)), d.by_feature, "By feature")),
      h("section", { class: "panel" }, table(COLS("Project"), d.by_project, "By project"))),
    h("section", { class: "panel section" },
      h("h2", { class: "section-head" }, "Efficiency"),
      h("div", { class: "tiles pad" },
        tile("Tokens / triaged item", fmtTokens(eff.tokens_per_triaged_item)),
        tile("Tokens / digest", fmtTokens(eff.tokens_per_digest)),
        tile("Tokens / accepted task", fmtTokens(eff.tokens_per_accepted_task), `${eff.accepted_tasks} accepted`),
        tile("Triage batch fill", eff.triage_batch_fill_pct != null ? `${eff.triage_batch_fill_pct}%` : "—"))),
    h("section", { class: "panel section" },
      h("h2", { class: "section-head" }, "Top agent sessions"),
      d.top_sessions.length ? table([
        { key: "project", title: "Project", render: (r) => r.project || "—" },
        { key: "provider", title: "Agent", render: (r) => label(r.provider) },
        { key: "model", title: "Model" },
        { key: "tokens", title: "Tokens", numeric: true, render: (r) => fmtTokens(r.tokens) },
        { key: "cost", title: "API-eq. cost", numeric: true, render: (r) => fmtUsd(r.cost) },
        { key: "last_at", title: "Last active", render: (r) => timeAgo(r.last_at) },
        { key: "session", title: "Session", render: (r) => agentLink(r.session) || h("code", { title: r.session }, (r.session || "").slice(0, 8)) },
      ], d.top_sessions) : emptyState("No agent sessions in this range."))));
  for (const sw of root.querySelectorAll(".swatch.inline")) sw.style.background = colorFor(sw.dataset.c);
}

async function load() {
  if (!mounted || !mounted.isConnected) return;
  const target = mounted;
  try {
    const d = await api("GET", `/api/analytics?${query()}`);
    if (target !== mounted) return;
    const fresh = document.createElement("div");
    draw(fresh, d);
    target.replaceChildren(...fresh.childNodes);
  } catch (err) {
    target.replaceChildren(h("p", { class: "err" }, `Couldn't load analytics: ${err.message}`));
  }
}

let timer = null;
document.addEventListener("homebase:spend", () => { // live: new usage arrived
  clearTimeout(timer);
  timer = setTimeout(load, 800);
});

export function render(root) {
  mounted = h("div", { class: "analytics" }, h("p", { class: "loading" }, "Loading analytics…"));
  mount(root, mounted);
  setTimeout(load, 0); // after the app attaches this view to the page
}
