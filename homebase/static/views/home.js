// Home: top bar, Brief strip, card grid.

import { renderBrief } from "../cards/brief.js";
import * as actions from "../cards/actions.js";
import * as agents from "../cards/agents.js";
import * as announcements from "../cards/announcements.js";
import * as calendar from "../cards/calendar.js";
import * as code from "../cards/code.js";
import * as dms from "../cards/dms.js";
import * as email from "../cards/email.js";
import * as news from "../cards/news.js";
import * as spend from "../cards/spend.js";
import { h, mount, timeAgo } from "../dom.js";
import { icon } from "../icons.js";

const CARDS = Object.fromEntries([dms, email, actions, announcements, news, calendar, code, agents, spend].map((c) => [c.id, c]));

function greeting(d = new Date()) {
  const hr = d.getHours();
  return hr < 12 ? "Good morning" : hr < 18 ? "Good afternoon" : "Good evening";
}

export function healthPill(all) {
  const connectors = all.filter((c) => c.enabled);
  if (!connectors.length) return h("a", { class: "pill pill-muted", href: "#/connectors" }, "No sources connected");
  const ok = connectors.filter((c) => c.health === "ok").length;
  const last = connectors.map((c) => c.last_sync_at).filter(Boolean).sort().pop();
  const cls = ok === connectors.length ? "pill-ok" : "pill-warn";
  return h("a", { class: `pill ${cls}`, role: "status", href: "#/connectors" },
    `${ok}/${connectors.length} sources healthy · synced ${timeAgo(last)}`);
}

export function greetingLine() {
  return greeting();
}

function commandBox() {
  const input = h("input", { class: "home-command-input", type: "search", maxlength: "240",
    "aria-label": "Search messages and updates", placeholder: "Find a message or update, or type /agents…",
    autocomplete: "off" });
  const submit = h("button", { class: "command-submit", type: "submit", disabled: true,
    "aria-label": "Run search or command", title: "Search or open a page" }, icon("arrow-up", { size: 19 }));
  input.addEventListener("input", () => { submit.disabled = !input.value.trim(); });
  return h("form", { class: "home-command", role: "search", onsubmit: (event) => {
    event.preventDefault();
    const query = input.value.trim();
    if (!query) return;
    const page = query.match(/^\/(home|inbox|tasks|agents|analytics|jobs|connectors|settings|setup)$/i);
    location.hash = page ? `#/${page[1].toLowerCase()}` : `#/inbox?q=${encodeURIComponent(query)}`;
  } }, h("div", { class: "home-command-input-row" }, icon("sparkles", { size: 16 }), input),
  h("div", { class: "home-command-footer" },
    h("div", { class: "command-tools" },
      h("a", { class: "command-tool", href: "#/inbox" }, icon("inbox", { size: 15 }), "Inbox"),
      h("a", { class: "command-tool", href: "#/settings" }, icon("settings", { size: 15 }), "Settings")),
    h("span", { class: "command-hint" }, "Press ", h("kbd", {}, "Enter")), submit));
}

function overview(state, showAgents) {
  const shortcuts = [
    ["inbox", "inbox", "Catch up", "Your messages and updates, together."],
    ["tasks", "tasks", "Find your focus", "See what’s next on your list."],
    ["agents", "agents", "Open sessions", "Pick up where your agents left off."],
  ];
  const today = new Date().toLocaleDateString([], { weekday: "long", month: "long", day: "numeric" });
  return h("div", { class: `home-layout${showAgents ? "" : " home-layout-wide"}` },
    h("div", { class: "home-primary" }, h("section", { class: "home-stage", "aria-labelledby": "home-welcome-title" },
      h("div", { class: "home-welcome" },
        h("div", { class: "home-emblem", "aria-hidden": "true" },
          h("span", { class: "home-emblem-mark" }, icon("home", { size: 46 }))),
        h("h2", { id: "home-welcome-title" }, "Welcome home."),
        h("p", {}, today)),
      h("div", { class: "home-shortcuts" }, shortcuts.map(([page, iconName, title, description]) =>
        h("a", { class: "home-shortcut", href: `#/${page}` },
          h("span", { class: "shortcut-art", "aria-hidden": "true" }, icon(iconName, { size: 23 })),
          h("span", { class: "shortcut-title" }, title), h("span", { class: "shortcut-description" }, description)))),
      commandBox())),
    showAgents ? h("aside", { class: "home-rail", "aria-label": "Agent sessions" },
      h("div", { class: "home-rail-head" }, h("h2", {}, "Your sessions"),
        h("a", { class: "rail-action", href: "#/agents", "aria-label": "View all agent sessions", title: "View all sessions" },
          icon("arrow-up-right", { size: 18 }))),
      agents.render(state),
      h("a", { class: "home-rail-footer", href: "#/agents" }, "View all agents", icon("arrow-up-right", { size: 15 }))) : null);
}

// First run and config problems get said out loud instead of leaving Home blank.
function banners(state) {
  const out = [];
  if (state.setup?.needed) {
    out.push(h("section", { class: "panel home-banner" },
      h("div", {}, h("h2", {}, "Finish setting up Homebase"),
        h("p", { class: "hint" }, "Nothing is connected yet. Setup checks your AI login and finds the Claude connectors you already use; switch on the ones to read.")),
      h("a", { class: "btn btn-primary", href: "#/setup" }, "Open Setup")));
  }
  if (state.setup?.config_error) {
    out.push(h("p", { class: "err home-banner-line", role: "alert" }, state.setup.config_error, " ",
      h("a", { href: "#/connectors" }, "Connectors")));
  }
  const agentSources = state.connectors.filter((c) => c.id.startsWith("agent:") && c.enabled);
  const collect = state.jobs.find((j) => j.id === "collect");
  if (agentSources.length && collect?.enabled && agentSources.every((c) => !c.last_sync_at && c.health !== "error")) {
    out.push(h("p", { class: "hint home-banner-line", role: "status" },
      collect.running ? "Reading your sources for the first time. Items show up here when the run finishes (usually under a minute)."
        : "Your first collect is about to run. Items show up here when it finishes."));
  }
  return out;
}

export function render(root, state) {
  const hidden = new Set(state.cards.hidden || []);
  // A card added after the layout was saved shows at the end until the user places it.
  const known = [...state.cards.order, ...Object.keys(CARDS).filter((id) => !state.cards.order.includes(id))];
  const order = known.filter((id) => id !== "brief" && CARDS[id] && !hidden.has(id));
  root.style.setProperty("--card-max-h", `${state.cards.max_height_px}px`);
  mount(root,
    h("div", { class: "topbar" }, h("h1", {}, "Home")),
    banners(state),
    overview(state, order.includes("agents")),
    state.cards.order.includes("brief") && !hidden.has("brief") ? renderBrief(state) : null,
    h("section", { class: "home-widgets", "aria-labelledby": "workspace-heading" },
      h("div", { class: "home-widgets-head" }, h("div", {}, h("h2", { id: "workspace-heading" }, "Your workspace"),
        h("p", {}, "Messages, tasks, and updates.")),
      h("a", { class: "workspace-settings", href: "#/settings" }, icon("settings", { size: 15 }), "Customize")),
      h("div", { class: "grid", "aria-live": "polite" }, order.filter((id) => id !== "agents").map((id) => CARDS[id].render(state)))));
}
