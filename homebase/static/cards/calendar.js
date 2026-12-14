// Next Up: meetings in the next N hours (received_at holds the start time).

import { clockTime, h, safeUrl, timeAgo } from "../dom.js";
import { activeItems } from "../store.js";
import { cardShell, emptyState, sourceBadge } from "./card.js";
import { enabledConnectors, syncLabel, withCollector } from "./sources.js";

const SOURCES = ["msgraph", "demo"];
export const id = "next_up";
const WINDOW_HOURS = 24;

export function render(state) {
  const sources = withCollector(state.connectors, SOURCES, ["meeting"]);
  const now = Date.now();
  const horizon = now + WINDOW_HOURS * 3600 * 1000;
  const meetings = activeItems(["meeting"])
    .filter((m) => { const t = new Date(m.received_at).getTime(); return t >= now - 30 * 60 * 1000 && t <= horizon; })
    .sort((a, b) => a.received_at.localeCompare(b.received_at));
  const body = meetings.length
    ? h("ul", { class: "items" }, meetings.map((m) => {
        const join = safeUrl(m.url);
        return h("li", { class: "item meeting" },
          h("span", { class: "time" }, clockTime(m.received_at)),
          sourceBadge(m.source),
          h("div", { class: "item-main" },
            h("div", { class: "item-title" }, m.title),
            h("div", { class: "item-top" }, h("span", { class: "age" }, timeAgo(m.received_at)))),
          h("div", { class: "item-actions" },
            join ? h("a", { class: "btn", href: join, target: "_blank", rel: "noopener noreferrer" }, "Join") : null));
      }))
    : emptyState(`Nothing in the next ${WINDOW_HOURS} hours.`, enabledConnectors(state.connectors, sources).length ? null : "Connect Microsoft 365, or add a calendar to the agent collector.");
  return cardShell({ id, title: "Next Up", count: meetings.length, updated: syncLabel(state.connectors, sources), body });
}
