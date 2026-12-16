// Action Items: AI-suggested tasks (accept/dismiss) and open tasks. Agents waiting on you: M5.

import { api } from "../api.js";
import { h, safeUrl, timeAgo } from "../dom.js";
import { agentsWaiting, lastRun, tasksByStatus } from "../store.js";
import { agentRow } from "./agents.js";
import { cardShell, emptyState, sourceBadge } from "./card.js";

export const id = "actions";

function dueLabel(due) {
  if (!due) return null;
  const days = Math.round((new Date(`${due}T00:00:00`) - new Date().setHours(0, 0, 0, 0)) / 86400000);
  const text = days < 0 ? `overdue ${-days}d` : days === 0 ? "due today" : days === 1 ? "due tomorrow" : `due ${due}`;
  return h("span", { class: `due${days <= 0 ? " due-now" : ""}` }, text);
}

export function taskRow(t) {
  const url = safeUrl(t.item_url);
  const act = (action) => () => api("POST", `/api/tasks/${t.id}/${action}`);
  const actions = t.status === "suggested"
    ? [h("button", { class: "btn icon-btn btn-primary", type: "button", title: "Accept", "aria-label": `Accept: ${t.title}`, onclick: act("accept") }, "✓"),
       h("button", { class: "btn icon-btn", type: "button", title: "Dismiss", "aria-label": `Dismiss: ${t.title}`, onclick: act("dismiss") }, "✕")]
    : t.status === "open"
      ? [h("button", { class: "btn icon-btn", type: "button", title: "Mark done", "aria-label": `Done: ${t.title}`, onclick: act("done") }, "✓")]
      : [h("button", { class: "btn", type: "button", onclick: act("reopen") }, "Reopen")];
  return h("li", { class: `item task task-${t.status}`, tabindex: "0", dataset: { task: t.id } },
    h("span", { class: `tdot tdot-${t.status}`, title: t.status }),
    t.item_source ? sourceBadge(t.item_source) : null,
    h("div", { class: "item-main" },
      h("div", { class: "item-top" },
        t.origin === "ai" ? h("span", { class: "tag" }, t.status === "suggested" ? "suggested" : "AI") : null,
        dueLabel(t.due),
        t.item_author ? h("span", {}, `from ${t.item_author}`) : null,
        h("span", { class: "age" }, timeAgo(t.created_at))),
      h("div", { class: "item-title" }, url ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, t.title) : t.title)),
    h("div", { class: "item-actions task-actions" }, actions));
}

export function render(state) {
  const suggested = tasksByStatus("suggested");
  const open = tasksByStatus("open").sort((a, b) => (a.due || "9999").localeCompare(b.due || "9999"));
  // Suggestions come from triage and from the agent collector: label the latest run.
  const run = [lastRun("triage"), lastRun("collect")].filter(Boolean)
    .sort((a, b) => (a.finished_at || "").localeCompare(b.finished_at || "")).pop();
  const verb = run?.job_id === "collect" ? "collected" : "triaged";
  const updated = state.settings["ai.kill_switch"] ? "AI off"
    : run ? (["ok", "partial"].includes(run.status) ? `${verb} ${timeAgo(run.finished_at)}` : `${run.job_id}: ${run.status.replace(/_/g, " ")}`)
    : "not triaged yet";
  const waiting = agentsWaiting();
  const body = suggested.length || open.length || waiting.length
    ? h("ul", { class: "items" }, waiting.map(agentRow), [...suggested, ...open].map(taskRow))
    : emptyState("No action items.", "Suggested tasks appear here after triage or the agent collector reads new messages.");
  return cardShell({ id, title: "Action Items", count: waiting.length + suggested.length + open.length, updated, body });
}
