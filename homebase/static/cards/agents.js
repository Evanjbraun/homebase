// Agents: Claude Code / Codex sessions on this machine, waiting-on-you first.

import { api } from "../api.js";
import { h, timeAgo } from "../dom.js";
import { toast } from "../store.js";
import { cardShell, emptyState } from "./card.js";

export const id = "agents";

export const PROVIDER_LABEL = { claude_code: "Claude Code", codex: "Codex" };
export const STATUS_LABEL = {
  awaiting_input: "waiting on you", working: "working", idle: "idle", unknown: "no activity yet",
  exited: "ended",
};

export function agentHref(a) {
  return `#/agents/${encodeURIComponent(a.id)}`;
}

export function summaryLine(agents) {
  if (!agents.length) return "No agent sessions running";
  const n = (s) => agents.filter((a) => a.status === s).length;
  const parts = [[n("working"), "working"], [n("awaiting_input"), "waiting on you"],
    [n("idle") + n("unknown"), "idle"]].filter(([c]) => c).map(([c, l]) => `${c} ${l}`);
  return `${agents.length} agent${agents.length === 1 ? "" : "s"}: ${parts.join(" · ")}`;
}

// Bring a detected session's terminal window to the front (like clicking it in the taskbar).
export async function showTerminal(a) {
  try {
    const r = await api("POST", `/api/agents/${encodeURIComponent(a.id)}/focus`);
    if (!r.ok) toast(r.message, "warn");
    else if (r.level !== "tab" && r.message.includes("several tabs")) toast(r.message, "info");
  } catch (err) {
    toast(`Couldn't show the terminal: ${err.message}`, "bad");
  }
}

export function showTerminalButton(a, { compact = false } = {}) {
  if (a.tier !== "detected") return null;
  const label = `Show terminal${a.parent_app ? ` (${a.parent_app})` : ""}`;
  return h("button", {
    class: compact ? "btn icon-btn" : "btn btn-primary", type: "button",
    title: label, "aria-label": `${label}: ${a.project || "agent session"}`,
    onclick: (e) => { e.preventDefault(); e.stopPropagation(); showTerminal(a); },
  }, compact ? "↗" : "Show terminal");
}

export function agentRow(a) {
  const title = a.title || a.last_prompt || `${PROVIDER_LABEL[a.provider]} in ${a.parent_app || "a terminal"}`;
  const open = (e) => {
    e.preventDefault();
    e.stopPropagation();
    e.currentTarget.focus({ preventScroll: true });
    document.dispatchEvent(new CustomEvent("homebase:open-agent", { detail: a.id }));
  };
  return h("li", { class: `item agent agent-${a.status}`, tabindex: "0", role: "button",
    "aria-label": `Open agent: ${a.project || PROVIDER_LABEL[a.provider]} — ${title}`,
    "aria-haspopup": "dialog", dataset: { agentId: a.id }, onclick: open,
    onkeydown: (e) => {
      if (e.target === e.currentTarget && !e.repeat && (e.key === "Enter" || e.key === " ")) open(e);
    } },
    h("span", { class: `adot adot-${a.status}`, title: STATUS_LABEL[a.status] || a.status }),
    h("span", { class: `src src-${a.provider}`, title: PROVIDER_LABEL[a.provider] }, a.provider === "codex" ? "Cx" : "CC"),
    h("div", { class: "item-main" },
      h("div", { class: "item-top" },
        h("span", { class: "author" }, a.project || "unknown folder"),
        a.tier === "managed" ? h("span", { class: "tag" }, "managed") : null,
        h("span", { class: `status-text st-${a.status}` }, STATUS_LABEL[a.status] || a.status),
        h("span", { class: "age" }, a.last_activity ? timeAgo(a.last_activity) : `started ${timeAgo(a.started_at)}`)),
      h("div", { class: "item-title" },
        h("span", {}, title))));
}

export function render(state) {
  const agents = state.agents;
  let body;
  if (!state.agentsEnabled) body = emptyState("Agent detection is off.", "Set [agents] detect = true in config.toml.");
  else if (state.agentsError) body = emptyState("Couldn't scan for agents.", state.agentsError);
  else if (!agents.length) body = emptyState("No Claude Code or Codex sessions running.", "Sessions you start in any terminal appear here automatically.");
  else body = h("div", {}, h("p", { class: "card-note" }, summaryLine(agents)), h("ul", { class: "items" }, agents.map(agentRow)));
  return cardShell({ id, title: "Agents", count: agents.length, updated: state.agentsEnabled ? "live" : "detection off", body });
}
