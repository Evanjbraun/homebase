// Company Announcements: configured channels, senders, and RSS feeds.

import { activeItems } from "../store.js";
import { cardShell, emptyState, itemList } from "./card.js";
import { syncLabel, withCollector } from "./sources.js";

const SOURCES = ["slack", "msgraph", "rss", "demo"];
export const id = "announcements";

export function render(state) {
  const items = activeItems(["announcement"]).sort((a, b) => b.received_at.localeCompare(a.received_at));
  return cardShell({
    id, title: "Company Announcements", count: items.length,
    updated: syncLabel(state.connectors, withCollector(state.connectors, SOURCES, ["announcement"])),
    body: items.length ? itemList(items) : emptyState("No announcements.", "Announcement channels come from Slack (Claude connectors) or RSS feeds (Advanced)."),
  });
}
