// Jobs: schedules, providers, Run now, and the recent run log with token usage.

import { api } from "../api.js";
import { emptyState } from "../cards/card.js";
import { h, mount, timeAgo } from "../dom.js";

// Wraps between parts, never inside a cron expression.
function scheduleText(s) {
  const part = (text) => h("span", { class: "nowrap" }, text);
  if (s.every_minutes) return [part(`every ${s.every_minutes} min`), s.working_hours_only ? [" ", part("(working hours)")] : null];
  if (s.cron) return s.cron.map((c, i) => [i ? " · " : null, part(c)]);
  if (s.after) return "after new items come in";
  return "manual";
}

// A run that failed. "partial" (some sources failed, the rest were read) isn't one.
const failed = (status) => ["error", "rate_limited", "cancelled"].includes(status);

function statusPill(status) {
  if (!status) return h("span", { class: "pill pill-muted" }, "never run");
  const cls = status === "ok" ? "pill-ok" : status === "running" ? "pill-muted" : failed(status) ? "pill-bad" : "pill-warn";
  return h("span", { class: `pill ${cls}`, title: status === "partial" ? "Some sources failed; the rest were read" : null },
    status.replace(/_/g, " "));
}

// A run's error, in red only when the run failed; otherwise it's a note (what was skipped, found, or added).
const noteClass = (status) => failed(status) ? "err" : "hint run-note";

function tokens(u) {
  if (!u) return "—";
  const n = u.total_tokens.toLocaleString();
  const cost = u.cost_usd != null ? ` · $${u.cost_usd.toFixed(4)}` : "";
  return h("span", {}, n, u.estimated ? h("span", { class: "est", title: "Estimated from character count" }, " est.") : null, cost);
}

function providerSelect(job, providers, defaultProvider) {
  const sel = h("select", { class: "input", "aria-label": `Provider for ${job.name}`, onchange: () =>
    api("PATCH", `/api/jobs/${job.id}`, { provider: sel.value }) },
    h("option", { value: "" }, `default (${defaultProvider})`),
    providers.map((p) => h("option", { value: p, selected: job.provider === p }, p)));
  return sel;
}

function modelInput(job) {
  const input = h("input", { class: "input model", type: "text", value: job.model || "",
    placeholder: job.effective_model && !job.model
      ? `${job.effective_model}${job.effective_effort ? ` · ${job.effective_effort} effort` : ""}` : "CLI default", "aria-label": `Model for ${job.name}`,
    onchange: () => api("PATCH", `/api/jobs/${job.id}`, { model: input.value.trim() }) });
  return input;
}

const JOB_COLS = ["Job", "Schedule", "Provider", "Model", "Last status", "Last run", "Next run", "Enabled"];
const RUN_COLS = ["Job", "Started", "Status", "Duration", "Items in → out", "Provider / model", "Tokens", "Notes"];

// On narrow screens each row stacks into a block, and data-label names each value.
const cell = (label, ...kids) => h("td", { dataset: { label } }, ...kids);

export function render(root, state) {
  const ai = (j) => ["triage", "digest", "news", "collect"].includes(j.kind);
  // Sync jobs only for connectors that are on and have an account: one that's off never
  // syncs, and one that has never signed in has nothing to sync.
  const idle = (c) => !c.enabled || (c.health === "needs_auth" && !c.last_sync_at);
  const off = new Set(state.connectors.filter(idle).map((c) => `sync:${c.id}`));
  const jobs = state.jobs.filter((j) => !off.has(j.kind));
  const hidden = state.jobs.length - jobs.length;
  const rows = jobs.map((j) => {
    const runBtn = h("button", { class: "btn", type: "button", disabled: j.running, onclick: async () => {
      runBtn.disabled = true;
      try { await api("POST", `/api/jobs/${j.id}/run`); } catch { /* shown via job state */ }
    } }, j.running ? "Running…" : "Run now");
    return h("tr", {},
      h("th", { scope: "row" }, j.name, j.last_error ? h("div", { class: noteClass(j.last_status) }, j.last_error) : null),
      cell(JOB_COLS[1], h("span", {}, scheduleText(j.schedule))),
      cell(JOB_COLS[2], ai(j) ? providerSelect(j, state.providers, state.settings["ai.default_provider"]) : "—"),
      cell(JOB_COLS[3], ai(j) ? modelInput(j) : "—"),
      cell(JOB_COLS[4], j.running ? statusPill("running") : statusPill(j.last_status)),
      cell(JOB_COLS[5], h("span", { class: "nowrap" }, j.last_run_at ? timeAgo(j.last_run_at) : "—")),
      cell(JOB_COLS[6], h("span", { class: "nowrap" }, j.next_run_at ? timeAgo(j.next_run_at) : "—")),
      cell(JOB_COLS[7], h("input", { type: "checkbox", checked: j.enabled, "aria-label": `Enable ${j.name}`,
        onchange: (e) => api("PATCH", `/api/jobs/${j.id}`, { enabled: e.target.checked }) })),
      h("td", { class: "row-action" }, runBtn));
  });

  const runRows = state.runs.slice(0, 50).map((r) => h("tr", {},
    cell(RUN_COLS[0], r.job_id),
    cell(RUN_COLS[1], timeAgo(r.started_at)),
    cell(RUN_COLS[2], statusPill(r.status)),
    cell(RUN_COLS[3], r.finished_at ? `${Math.max(0, new Date(r.finished_at) - new Date(r.started_at)) / 1000}s` : "…"),
    cell(RUN_COLS[4], r.items_in ?? "—", " → ", r.items_out ?? "—"),
    cell(RUN_COLS[5], r.provider ? `${r.provider}${r.model ? ` / ${r.model}` : ""}` : "—"),
    cell(RUN_COLS[6], tokens(r.usage)),
    r.error ? h("td", { class: noteClass(r.status), dataset: { label: RUN_COLS[7] } }, r.error) : h("td", {})));

  mount(root, 
    h("div", { class: "topbar" }, h("h1", {}, "Jobs"),
      state.settings["ai.kill_switch"] ? h("span", { class: "pill pill-bad" }, "AI kill switch is on: AI jobs are skipped") : null),
    h("div", { class: "panel table-wrap" }, h("table", { class: "stack-table" },
      h("thead", {}, h("tr", {}, [...JOB_COLS, ""].map((c) => h("th", { scope: "col" }, c)))),
      h("tbody", {}, rows))),
    hidden ? h("p", { class: "hint after-panel" }, `${hidden} sync job${hidden === 1 ? " is" : "s are"} hidden: `,
      "their connectors are off or have no account set up. Set one up under ", h("a", { href: "#/connectors" }, "Connectors"), " to see its job here.") : null,
    h("h2", { class: "sub" }, "Recent runs"),
    state.runs.length
      ? h("div", { class: "panel table-wrap" }, h("table", { class: "stack-table runs-table" },
          h("thead", {}, h("tr", {}, RUN_COLS.map((c) => h("th", { scope: "col" }, c)))),
          h("tbody", {}, runRows)))
      : h("div", { class: "panel" }, emptyState("No runs yet.")));
}
