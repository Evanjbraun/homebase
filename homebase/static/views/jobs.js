// Jobs: schedules, providers, Run now, and the recent run log with token usage.

import { api } from "../api.js";
import { emptyState } from "../cards/card.js";
import { h, mount, timeAgo } from "../dom.js";

function scheduleText(s) {
  if (s.every_minutes) return `every ${s.every_minutes} min${s.working_hours_only ? " (working hours)" : ""}`;
  if (s.cron) return s.cron.join(" · ");
  if (s.after) return `after each ${s.after} with new items`;
  return "manual";
}

function statusPill(status) {
  if (!status) return h("span", { class: "pill pill-muted" }, "never run");
  const cls = status === "ok" ? "pill-ok" : status === "running" ? "pill-muted"
    : status.startsWith("skipped") ? "pill-warn" : "pill-bad";
  return h("span", { class: `pill ${cls}` }, status.replace(/_/g, " "));
}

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

export function render(root, state) {
  const ai = (j) => ["triage", "digest", "news", "collect"].includes(j.kind);
  const rows = state.jobs.map((j) => {
    const runBtn = h("button", { class: "btn", type: "button", disabled: j.running, onclick: async () => {
      runBtn.disabled = true;
      try { await api("POST", `/api/jobs/${j.id}/run`); } catch { /* shown via job state */ }
    } }, j.running ? "Running…" : "Run now");
    return h("tr", {},
      h("th", { scope: "row" }, j.name, j.last_error ? h("div", { class: "err" }, j.last_error) : null),
      h("td", {}, scheduleText(j.schedule)),
      h("td", {}, ai(j) ? providerSelect(j, state.providers, state.settings["ai.default_provider"]) : "—"),
      h("td", {}, ai(j) ? modelInput(j) : "—"),
      h("td", {}, j.running ? statusPill("running") : statusPill(j.last_status)),
      h("td", {}, j.last_run_at ? timeAgo(j.last_run_at) : "—"),
      h("td", {}, j.next_run_at ? timeAgo(j.next_run_at) : "—"),
      h("td", {}, h("label", { class: "switch" },
        h("input", { type: "checkbox", checked: j.enabled, "aria-label": `Enable ${j.name}`,
          onchange: (e) => api("PATCH", `/api/jobs/${j.id}`, { enabled: e.target.checked }) }),
        j.enabled ? "on" : "off")),
      h("td", {}, runBtn));
  });

  const runRows = state.runs.slice(0, 50).map((r) => h("tr", {},
    h("td", {}, r.job_id),
    h("td", {}, timeAgo(r.started_at)),
    h("td", {}, statusPill(r.status)),
    h("td", {}, r.finished_at ? `${Math.max(0, new Date(r.finished_at) - new Date(r.started_at)) / 1000}s` : "…"),
    h("td", {}, r.items_in ?? "—", " → ", r.items_out ?? "—"),
    h("td", {}, r.provider ? `${r.provider}${r.model ? ` / ${r.model}` : ""}` : "—"),
    h("td", {}, tokens(r.usage)),
    h("td", { class: "err" }, r.error || "")));

  mount(root, 
    h("div", { class: "topbar" }, h("h1", {}, "Jobs"),
      state.settings["ai.kill_switch"] ? h("span", { class: "pill pill-bad" }, "AI kill switch is on: AI jobs are skipped") : null),
    h("div", { class: "panel table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Job", "Schedule", "Provider", "Model", "Last status", "Last run", "Next run", "Enabled", ""].map((c) => h("th", { scope: "col" }, c)))),
      h("tbody", {}, rows))),
    h("h2", { class: "sub" }, "Recent runs"),
    state.runs.length
      ? h("div", { class: "panel table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, ["Job", "Started", "Status", "Duration", "Items in → out", "Provider / model", "Tokens", "Error"].map((c) => h("th", { scope: "col" }, c)))),
          h("tbody", {}, runRows)))
      : h("div", { class: "panel" }, emptyState("No runs yet.")));
}
