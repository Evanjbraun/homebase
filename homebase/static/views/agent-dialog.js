// Native modal, kept outside the page's live re-renders so drafts and selection survive.
import { h } from "../dom.js";
import { icon } from "../icons.js";
import { state, subscribe } from "../store.js";
import { PROVIDER_LABEL, STATUS_LABEL } from "../cards/agents.js";
import { detachTerminal, externalTerminalElement, focusComposer, terminalElement } from "./terminal.js";

let current = null;

export function closeAgentDialog() {
  const view = current;
  if (!view) return;
  current = null;
  view.dialog.close();
  view.dialog.remove();
  document.body.classList.remove("agent-dialog-open");
  detachTerminal(view.agent.id);
  const previous = view.previousFocus;
  if (previous?.isConnected) previous.focus({ preventScroll: true });
  else document.getElementById("main")?.focus({ preventScroll: true });
  document.dispatchEvent(new CustomEvent("homebase:agent-dialog-closed"));
}

function updateHeader(view, agent) {
  view.title.textContent = agent.title || agent.project || PROVIDER_LABEL[agent.provider] || "Agent terminal";
  view.folder.textContent = `${PROVIDER_LABEL[agent.provider] || agent.provider} · ${agent.cwd || "Unknown folder"}`;
  view.badge.textContent = STATUS_LABEL[agent.status] || agent.status || "Connecting";
  view.badge.className = `pill st-pill-${agent.status}`;
}

export function openAgentDialog(agent) {
  if (current?.agent.id === agent.id) {
    focusComposer(agent.id);
    return;
  }
  closeAgentDialog();
  const view = { agent: { ...agent }, previousFocus: document.activeElement,
    title: h("h2", { id: "agent-terminal-title" }),
    folder: h("p", { class: "hint" }), badge: h("span", {}) };
  const close = h("button", { class: "btn agent-terminal-close", type: "button", title: "Close",
    "aria-label": "Close agent terminal", onclick: closeAgentDialog }, icon("close", { size: 18 }));
  const managed = agent.tier === "managed";
  view.dialog = h("dialog", { class: "agent-terminal-dialog", "aria-labelledby": "agent-terminal-title" },
    h("header", { class: "agent-terminal-header" }, h("div", {}, view.title, view.folder), view.badge, close),
    managed ? terminalElement(agent.id) : externalTerminalElement(agent),
    h("footer", { class: "agent-terminal-footer" }, managed
      ? "Click outside or × to close. The agent keeps running. Escape inside the terminal goes to the agent."
      : "Live copy of the original terminal screen. Enter sends your message there. Click outside or × to close."));
  current = view;
  updateHeader(view, agent);
  // Native dialog backdrops dispatch events on the dialog itself. Check coordinates
  // so padding and a text-selection drag out of the panel never count as a dismissal.
  const outside = (e) => {
    const r = view.dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX >= r.right || e.clientY < r.top || e.clientY >= r.bottom;
  };
  let backdropDown = false;
  view.dialog.addEventListener("pointerdown", (e) => {
    backdropDown = e.target === view.dialog && outside(e);
  });
  view.dialog.addEventListener("pointercancel", () => { backdropDown = false; });
  view.dialog.addEventListener("click", (e) => {
    if (backdropDown && e.target === view.dialog && outside(e)) closeAgentDialog();
    backdropDown = false;
  });
  view.dialog.addEventListener("cancel", (e) => {
    e.preventDefault();
    // Escape must reach the agent's TUI for its own menus and approvals.
    if (!document.activeElement?.closest(".xterm")) closeAgentDialog();
  });
  view.dialog.addEventListener("close", () => { if (current === view) closeAgentDialog(); });
  document.body.append(view.dialog);
  document.body.classList.add("agent-dialog-open");
  view.dialog.showModal();
  requestAnimationFrame(() => focusComposer(agent.id));
}

// The whole row opens the popup, across Home, Action Items and the Agents page.
export function installAgentDialogs() {
  document.addEventListener("homebase:open-agent", (e) => {
    const agent = state.agents.find((a) => a.id === e.detail);
    if (agent) openAgentDialog(agent);
  });
  const openRow = (row) => {
    const agent = state.agents.find((a) => a.id === row.dataset.agentId);
    if (!agent) return;
    row.focus({ preventScroll: true });
    openAgentDialog(agent);
  };
  document.addEventListener("click", (e) => {
    if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    const row = e.target.closest?.(".agent[data-agent-id]");
    if (row) { e.preventDefault(); openRow(row); return; }
    const link = e.target.closest?.('a[href^="#/agents/"]');
    if (!link) return;
    let id;
    try { id = decodeURIComponent(link.getAttribute("href").slice("#/agents/".length)); }
    catch { return; }
    const agent = state.agents.find((a) => a.id === id);
    if (!agent) return;
    e.preventDefault();
    openAgentDialog(agent);
  });
  document.addEventListener("keydown", (e) => {
    const row = e.target.closest?.(".agent[data-agent-id]");
    if (!row || e.target !== row || e.repeat || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openRow(row); }
  });
  subscribe(() => {
    if (!current) return;
    const agent = state.agents.find((a) => a.id === current.agent.id);
    if (agent) updateHeader(current, agent);
    else if (current.agent.tier === "detected") {
      current.badge.textContent = "Original closed";
    }
  });
}
