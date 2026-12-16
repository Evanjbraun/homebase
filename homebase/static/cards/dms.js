// Direct Messages: DMs, group DMs, chats, and non-GitHub @mentions, grouped by person.

import { h } from "../dom.js";
import { fyiNote, homeItems } from "../store.js";
import { cardShell, emptyState, itemRow } from "./card.js";
import { enabledConnectors, syncLabel, withCollector } from "./sources.js";

const SOURCES = ["slack", "msgraph", "demo"];
export const id = "dms";

export function render(state) {
  const sources = withCollector(state.connectors, SOURCES, ["dm", "chat", "mention"]);
  const { items, fyis } = homeItems(["dm", "chat", "mention"], (i) => i.source !== "github");
  const groups = new Map();
  for (const it of items.sort((a, b) => b.received_at.localeCompare(a.received_at))) {
    const key = it.author || "Unknown";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(it);
  }
  const body = items.length
    ? h("div", {}, [...groups].map(([person, rows]) =>
        h("div", { class: "group" },
          h("h3", { class: "group-head" }, person),
          h("ul", { class: "items" }, rows.map((r) => itemRow(r, { showAuthor: false }))))))
    : emptyState("No messages waiting.", enabledConnectors(state.connectors, sources).length ? null : "Connect Slack or Microsoft Teams to see DMs here.");
  return cardShell({ id, title: "Direct Messages", count: items.length, updated: syncLabel(state.connectors, sources), body,
    note: fyiNote(fyis) });
}
