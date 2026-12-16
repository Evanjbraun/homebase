// Provider importance and Homebase triage share one inbox. No model is needed to render it.
import { api } from "../api.js";
import { h, timeAgo } from "../dom.js";
import { fyiNote, homeItems, toast } from "../store.js";
import { cardShell, emptyState, itemRow } from "./card.js";
import { syncLabel, withCollector } from "./sources.js";

export const id = "email";
export const isImportant = (item) => !!item.email?.important || !!item.needs_reply || ["p0", "p1"].includes(item.priority);

export function selectEmails(items, view = "important", provider = "all") {
  return items.filter((i) => i.kind === "email")
    .filter((i) => {
      const src = i.source.replace(/^agent:/, ""); // agent-collected mail counts as its account
      return provider === "all" || (provider === "mcp" ? !["gmail", "outlook"].includes(src) : src === provider);
    })
    .filter((i) => view === "all" || isImportant(i))
    .sort((a, b) => b.received_at.localeCompare(a.received_at));
}

export function render(state) {
  const view = state.settings["email.view"] || "important";
  const provider = state.settings["email.provider"] || "all";
  const { items: all, fyis } = homeItems(["email"]);
  const items = selectEmails(all, view, provider);
  const connectorIds = withCollector(state.connectors,
    ["gmail", "msgraph", "demo", ...state.connectors.filter((c) => c.id.startsWith("mcp:")).map((c) => c.id)], ["email"]);
  const choose = (key, value) => api("PUT", "/api/settings", { [key]: value }).catch((err) => toast(err.message, "bad"));
  const controls = h("div", { class: "email-controls" },
    h("div", { class: "email-tabs", role: "group", "aria-label": "Email view" },
      ...[["important", "Important"], ["all", "All inbox"]].map(([value, label]) =>
        h("button", { class: `btn${view === value ? " btn-primary" : ""}`, type: "button", "aria-pressed": String(view === value),
          onclick: () => choose("email.view", value) }, label))),
    h("select", { class: "input", "aria-label": "Email provider", onchange: (e) => choose("email.provider", e.target.value) },
      ...[["all", "All accounts"], ["gmail", "Gmail"], ["outlook", "Outlook"], ["mcp", "Other email (MCP)"]].map(([value, label]) =>
        h("option", { value, selected: provider === value }, label))));
  const body = h("div", {}, controls,
    items.length ? h("ul", { class: "items" }, items.map((item) => itemRow(item, {
      meta: `${item.needs_reply ? "Needs reply" : ["p0", "p1"].includes(item.priority) ? "Needs attention" : item.email?.reason || "Inbox"} · ${timeAgo(item.received_at)}`,
    }))) : emptyState(view === "important" ? "No important emails waiting." : "Your inbox is clear.",
      all.length && view === "important" ? "Check All inbox for other recent email."
        : "Turn on Gmail or Outlook under Claude connectors to see recent inbox email here."),
    h("a", { class: "email-connect", href: "#/connectors" }, "Manage email accounts"));
  return cardShell({ id, title: "Email", count: items.length,
    updated: syncLabel(state.connectors, connectorIds), body,
    note: ["Recent inbox email. Important combines provider signals and Homebase triage.", fyiNote(fyis)].filter(Boolean).join(" ") });
}
