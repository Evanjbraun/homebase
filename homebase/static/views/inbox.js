// Inbox: every active item, filterable by source and kind via the hash query.

import { itemList, emptyState } from "../cards/card.js";
import { h, mount } from "../dom.js";
import { activeItems } from "../store.js";

export function render(root, state, route) {
  const source = route.query.get("source");
  const kind = route.query.get("kind");
  const q = (route.query.get("q") || "").trim().toLowerCase();
  const all = activeItems();
  const matches = (i) => !q || [i.title, i.summary, i.author, i.body, i.source]
    .some((f) => f && String(f).toLowerCase().includes(q));
  const items = all
    .filter((i) => (!source || i.source === source) && (!kind || i.kind === kind) && matches(i))
    .sort((a, b) => b.received_at.localeCompare(a.received_at));
  const search = h("input", { type: "search", class: "search input", value: route.query.get("q") || "",
    placeholder: "Search items  (/ or Ctrl+K)", "aria-label": "Search items",
    onkeydown: (e) => {
      if (e.key !== "Enter") return;
      const params = new URLSearchParams(route.query);
      if (e.target.value.trim()) params.set("q", e.target.value.trim()); else params.delete("q");
      location.hash = `#/inbox${params.toString() ? `?${params}` : ""}`;
    } });
  const sources = [...new Set(all.map((i) => i.source))].sort();
  const chip = (label, value) => h("a", {
    class: `chip${source === value ? " active" : ""}`,
    href: value ? `#/inbox?source=${encodeURIComponent(value)}` : "#/inbox",
    "aria-current": source === value ? "true" : null,
  }, label);
  mount(root, 
    h("div", { class: "topbar" }, h("h1", {}, "Inbox"), search),
    h("nav", { class: "chips", "aria-label": "Filter by source" }, chip("All", null), sources.map((s) => chip(s, s))),
    h("div", { class: "panel" }, items.length ? itemList(items) : emptyState(q ? `Nothing matches "${q}".` : "Inbox zero.")));
}
