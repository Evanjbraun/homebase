// Agents: every detected Claude Code / Codex session, and a detail view per session.

import { api } from "../api.js";
import { PROVIDER_LABEL, STATUS_LABEL, agentRow, showTerminalButton, summaryLine } from "../cards/agents.js";
import { emptyState } from "../cards/card.js";
import { h, mount, timeAgo } from "../dom.js";
import { openAgentDialog } from "./agent-dialog.js";

const NOTES = {
  detected: ["Detected: ", "running in its own terminal. Open it below to see its screen and send a message."],
  managed: ["Managed: ", "started by Homebase. What you type below goes to this session, and nothing else ever does."],
};

function tierBanner(tier = "detected") {
  const [label, text] = NOTES[tier] || NOTES.detected;
  return h("p", { class: `tier-banner tier-${tier}`, role: "note" }, h("strong", {}, label), text);
}

function detectedActions(a) {
  if (a.tier !== "detected") return null;
  return h("div", { class: "resume" }, showTerminalButton(a), resumeButton(a));
}

function resumeButton(a) {
  if (!a.session_ref || !a.cwd) return null;
  const status = h("span", { class: "form-status", role: "status" });
  return h("span", {},
    h("button", { class: "btn", type: "button", onclick: async () => {
      openAgentDialog(a);
    } }, "Open terminal"),
    status);
}

function newSessionForm() {
  const provider = h("select", { class: "input", "aria-label": "Agent" },
    h("option", { value: "claude_code" }, "Claude Code"), h("option", { value: "codex" }, "Codex"));
  const cwd = h("input", { class: "input grow", type: "text", placeholder: "Folder, e.g. C:\\code\\my-repo",
    "aria-label": "Folder to start in", spellcheck: "false" });
  const status = h("span", { class: "form-status", role: "status" });
  const form = h("form", { class: "add-task", onsubmit: async (e) => {
    e.preventDefault();
    try {
      const s = await api("POST", "/api/terminals", { provider: provider.value, cwd: cwd.value.trim() });
      openAgentDialog({ ...s, project: cwd.value.trim().split(/[\\/]/).pop() });
    } catch (err) { status.textContent = `Couldn't start: ${err.message}`; }
  } }, provider, cwd, h("button", { class: "btn btn-primary", type: "submit" }, "Start session"));
  return h("div", { class: "panel new-session" }, h("h2", { class: "section-head" }, "New managed session"), form, status);
}

function field(label, value) {
  return value ? [h("dt", {}, label), h("dd", {}, value)] : [];
}

function detail(root, state, a) {
  const when = (iso) => (iso ? `${new Date(iso).toLocaleString()} (${timeAgo(iso)})` : null);
  mount(root, 
    h("div", { class: "topbar" },
      h("div", {}, h("p", { class: "crumb" }, h("a", { href: "#/agents" }, "Agents"), " /"),
        h("h1", {}, a.title || a.project || PROVIDER_LABEL[a.provider])),
      h("span", { class: `pill st-pill-${a.status}` }, STATUS_LABEL[a.status] || a.status)),
    tierBanner(a.tier),
    a.tier === "managed"
      ? h("div", { class: "panel term-panel" },
          h("div", { class: "term-bar" },
            h("span", { class: "hint" }, `${a.cwd || ""} · pid ${a.pid}`),
            a.status !== "exited"
              ? h("button", { class: "btn", type: "button", onclick: () => {
                  if (confirm("Kill this session? Unsaved agent work in progress stops.")) api("POST", `/api/terminals/${encodeURIComponent(a.id)}/kill`);
                } }, "Kill")
              : h("span", { class: "pill pill-muted" }, "ended")),
          h("button", { class: "btn btn-primary", type: "button", onclick: () => openAgentDialog(a) }, "Open terminal"))
      : detectedActions(a),
    h("div", { class: "panel detail" },
      h("dl", { class: "facts" },
        field("Agent", PROVIDER_LABEL[a.provider]),
        field("Status", `${STATUS_LABEL[a.status] || a.status}${a.waiting_reason ? ` (${a.waiting_reason})` : ""}`),
        field("Folder", a.cwd),
        field("Terminal", a.parent_app),
        field("PID", a.pid != null ? String(a.pid) : null),
        field("Started", when(a.started_at)),
        field("Last activity", when(a.last_activity)),
        field("Model", a.model),
        field("Session", a.session_ref),
        field("Transcript", a.transcript),
        field("Matched by", a.match === "exact" ? "session id on the command line"
          : a.match ? "folder and time (best guess when several sessions share a folder)" : "no transcript found yet")),
      a.last_prompt ? h("section", { class: "quote" }, h("h2", {}, "Last prompt"), h("p", {}, a.last_prompt)) : null,
      a.last_message ? h("section", { class: "quote" }, h("h2", {}, "Last reply"), h("p", {}, a.last_message)) : null));
}

export function render(root, state, route) {
  const id = route.params[0] ? decodeURIComponent(route.params[0]) : null;
  if (id) {
    const a = state.agents.find((x) => x.id === id);
    if (a) return detail(root, state, a);
    mount(root, h("div", { class: "topbar" }, h("h1", {}, "Agent session")),
      h("div", { class: "panel" }, emptyState("This session has ended or isn't running anymore.",
        h("a", { href: "#/agents" }, "Back to all agents"))));
    return;
  }
  const refresh = h("button", { class: "btn", type: "button", onclick: () => api("POST", "/api/agents/refresh") }, "Rescan");
  mount(root, 
    h("div", { class: "topbar" }, h("h1", {}, "Agents"), refresh),
    newSessionForm(),
    state.agentsError ? h("p", { class: "err" }, `Scan failed: ${state.agentsError}`) : null,
    h("div", { class: "panel" },
      state.agents.length
        ? [h("p", { class: "card-note" }, summaryLine(state.agents)), h("ul", { class: "items" }, state.agents.map(agentRow))]
        : emptyState(state.agentsEnabled ? "No Claude Code or Codex sessions running." : "Agent detection is off.")));
}
