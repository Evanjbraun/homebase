// Code Review & CI: failing checks and requested changes on my PRs, review requests,
// assigned PRs, mentions, and unread notifications from GitHub.

import { h } from "../dom.js";
import { fyiNote, homeItems } from "../store.js";
import { cardShell, emptyState, itemList } from "./card.js";
import { enabledConnectors, syncLabel } from "./sources.js";

export const id = "code";
const SOURCES = ["github", "demo"];
const ORDER = { pr_ci: 0, pr_changes: 1, pr_review: 2, pr_assigned: 3, mention: 4, notification: 5 };
const FILTERS = [
  ["all", "All", null],
  ["ci", "CI", ["pr_ci"]],
  ["reviews", "Reviews", ["pr_changes", "pr_review", "pr_assigned"]],
  ["mentions", "Mentions", ["mention"]],
  ["notifs", "Notifications", ["notification"]],
];
let filter = "all";

export function render(state) {
  const { items: github, fyis } = homeItems(null, (i) => i.source === "github");
  const all = github.sort((a, b) => (ORDER[a.kind] ?? 9) - (ORDER[b.kind] ?? 9) || b.received_at.localeCompare(a.received_at));
  const kinds = FILTERS.find(([k]) => k === filter)[2];
  const items = kinds ? all.filter((i) => kinds.includes(i.kind)) : all;

  const chips = h("div", { class: "chips card-chips", role: "group", "aria-label": "Filter code items" },
    FILTERS.map(([key, label, ks]) => {
      const n = ks ? all.filter((i) => ks.includes(i.kind)).length : all.length;
      if (!n && filter !== key) return null; // hide empty filters
      return h("button", {
        type: "button", class: `chip${filter === key ? " active" : ""}`, "aria-pressed": String(filter === key),
        onclick: () => { filter = key; document.dispatchEvent(new CustomEvent("homebase:rerender")); },
      }, `${label} ${n}`);
    }));

  let body;
  if (items.length) body = itemList(items);
  else if (!enabledConnectors(state.connectors, SOURCES).length)
    body = emptyState("GitHub is off.", h("a", { href: "#/connectors" }, "Turn it on in Connectors"));
  else body = emptyState(all.length ? "Nothing in this filter." : "No reviews, failing checks, or mentions.");
  return cardShell({
    id, title: "Code Review & CI", count: all.length, updated: syncLabel(state.connectors, SOURCES),
    body: h("div", {}, all.length ? chips : null, body), note: fyiNote(fyis),
  });
}
