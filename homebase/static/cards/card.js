// Shared card shell and item row.

import { api } from "../api.js";
import { h, safeUrl, timeAgo } from "../dom.js";
import { icon } from "../icons.js";

const SOURCE_LABEL = {
  slack: "Slack", teams: "Teams", outlook: "Outlook", gmail: "Gmail", github: "GitHub", rss: "RSS",
  demo: "Demo",
};
const CARD_ICONS = { dms: "inbox", email: "inbox", actions: "tasks", announcements: "sparkles",
  news: "sparkles", calendar: "clock", code: "connectors", agents: "agents", spend: "analytics" };

export function sourceBadge(source) {
  const agent = source.startsWith("agent:"); // collected by the agent: badge as the product
  const key = agent ? source.slice(6) : source;
  const label = SOURCE_LABEL[key] || key;
  return h("span", { class: `src src-${key}`, title: agent ? `${label} (via the agent collector)` : label },
    label.slice(0, 2));
}

export function cardShell({ id, title, count, updated, body, note }) {
  return h("section", { class: "card", "aria-labelledby": `card-${id}-title`, dataset: { card: id } },
    h("header", { class: "card-head" },
      h("h2", { id: `card-${id}-title` }, icon(CARD_ICONS[id] || "home", { size: 16, className: "card-title-icon" }), title,
        count != null ? h("span", { class: "count", "aria-label": `${count} items` }, count) : null),
      h("span", { class: "updated" }, updated)),
    h("div", { class: "card-body", dataset: { scroll: id } },
      note ? h("p", { class: "card-note" }, note) : null,
      body));
}

export function emptyState(text, hint) {
  return h("div", { class: "empty" }, h("p", {}, text), hint ? h("p", { class: "hint" }, hint) : null);
}

function snoozeUntil(choice) {
  const d = new Date();
  if (choice === "1h") d.setHours(d.getHours() + 1);
  else if (choice === "tomorrow") { d.setDate(d.getDate() + 1); d.setHours(9, 0, 0, 0); }
  else { d.setDate(d.getDate() + ((8 - d.getDay()) % 7 || 7)); d.setHours(9, 0, 0, 0); }
  return d.toISOString();
}

export function itemRow(item, { showAuthor = true, meta } = {}) {
  const url = safeUrl(item.url);
  const priority = item.priority || "none";
  const snoozeMenu = h("details", { class: "snooze" },
    h("summary", { "aria-label": "Snooze" }, "Snooze"),
    h("div", { class: "menu" },
      ...[["1h", "1 hour"], ["tomorrow", "Tomorrow 9am"], ["week", "Next week"]].map(([k, label]) =>
        h("button", { type: "button", onclick: (e) => {
          e.currentTarget.closest("details").open = false;
          api("POST", `/api/items/${item.id}/snooze`, { until: snoozeUntil(k) });
        } }, label))));
  return h("li", { class: "item", tabindex: "0", dataset: { id: item.id } },
    h("span", { class: `pdot p-${priority}`, title: item.priority ? `Priority ${priority}` : "Not triaged" }),
    sourceBadge(item.source),
    h("div", { class: "item-main" },
      h("div", { class: "item-top" },
        showAuthor && item.author ? h("span", { class: "author" }, item.author) : null,
        h("span", { class: "age" }, meta ?? timeAgo(item.received_at))),
      h("div", { class: "item-title" }, item.summary || item.title)),
    h("div", { class: "item-actions" },
      url ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer", class: "btn" }, "Open") : null,
      h("button", { type: "button", class: "btn", onclick: () => api("POST", `/api/items/${item.id}/done`) }, "Done"),
      snoozeMenu,
      h("details", { class: "snooze more" },
        h("summary", { "aria-label": "More actions" }, "⋯"),
        h("div", { class: "menu" },
          h("button", { type: "button", onclick: (e) => { e.currentTarget.closest("details").open = false; api("POST", `/api/items/${item.id}/task`); } }, "Make task  (t)")))));
}

export function itemList(items, opts) {
  return h("ul", { class: "items" }, items.map((i) => itemRow(i, opts)));
}
