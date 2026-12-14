// App bootstrap: nav, router, WebSocket, re-render on state change.

import { api, token } from "./api.js";
import { h, timeAgo } from "./dom.js";
import { icon } from "./icons.js";
import { startRouter } from "./router.js";
import { activeItems, agentsWaiting, applyEvent, applySnapshot, setConnection, state, subscribe, tasksByStatus } from "./store.js";
import { connect } from "./ws.js";
import { installKeys } from "./keys.js";
import { healthPill } from "./views/home.js";
import { checkNotifications } from "./notify.js";
import { detachExcept, onTerminalMessage, reattachAll } from "./views/terminal.js";
import { closeAgentDialog, installAgentDialogs } from "./views/agent-dialog.js";
import * as home from "./views/home.js";
import * as inbox from "./views/inbox.js";
import * as tasks from "./views/tasks.js";
import * as agents from "./views/agents.js";
import * as analytics from "./views/analytics.js";
import * as jobs from "./views/jobs.js";
import * as connectors from "./views/connectors.js";
import * as settings from "./views/settings.js";
import * as setup from "./views/setup.js";

const VIEWS = { home, inbox, tasks, agents, analytics, jobs, connectors, settings, setup };
const NAV = [
  ["home", "Home", "home"], ["inbox", "Inbox", "inbox"], ["tasks", "Tasks", "tasks"],
  ["agents", "Agents", "agents"], ["analytics", "Analytics", "analytics"], ["jobs", "Jobs", "jobs"],
  ["connectors", "Connectors", "connectors"], ["settings", "Settings", "settings"], ["setup", "Setup", "check"],
];

const navEl = document.getElementById("nav");
const mainEl = document.getElementById("main");
const topEl = document.getElementById("topbar");
const statusEl = document.getElementById("status");
let route = { view: "home", params: [], query: new URLSearchParams() };

function badgeFor(view) {
  if (view === "inbox") return activeItems().length || null;
  if (view === "tasks") return tasksByStatus("suggested", "open").length || null;
  if (view === "agents") return agentsWaiting().length || null;
  return null;
}

function renderNav() {
  const collapsed = document.body.classList.contains("nav-collapsed");
  const links = (items) => items.map(([id, label, iconName]) => {
    const badge = badgeFor(id);
    return h("li", {}, h("a", {
      href: `#/${id}`, class: route.view === id ? "active" : null,
      "aria-current": route.view === id ? "page" : null, title: label,
    }, h("span", { class: "icon", "aria-hidden": "true" }, icon(iconName)),
       h("span", { class: "label" }, label),
       badge ? h("span", { class: "badge", "aria-label": `${badge} items` }, badge) : null));
  });
  navEl.replaceChildren(
    h("div", { class: "brand" },
      h("img", { class: "brand-mark", src: "/image/brand-mark.svg", width: "25", height: "25", alt: "" }),
      h("span", { class: "label" }, "Homebase"),
      state.demo ? h("span", { class: "demo-tag", title: "Fake data, no accounts" }, "demo") : null),
    h("div", { class: "nav-section label" }, "Workspace"),
    h("ul", { class: "nav-group nav-group-primary" }, links(NAV.slice(0, 4))),
    h("div", { class: "nav-section nav-section-tools label" }, "Tools"),
    h("ul", { class: "nav-group nav-group-secondary" }, links(NAV.slice(4))),
    h("div", { class: "nav-foot" },
      h("a", { class: "nav-profile", href: "#/settings", title: "Workspace settings", "aria-label": "Workspace settings" },
        h("span", { class: "nav-profile-mark" },
          h("img", { src: "/image/brand-mark.svg", width: "24", height: "24", alt: "" })),
        h("span", { class: "nav-profile-copy" }, h("strong", {}, "Local workspace"),
          h("span", {}, "Personal command center"))),
      h("div", { class: "theme-switch", role: "group", "aria-label": "Color theme" },
        ["light", "dark"].map((choice) => h("button", {
          type: "button", class: `theme-option${theme() === choice ? " is-active" : ""}`,
          "aria-pressed": String(theme() === choice), "aria-label": `${choice === "light" ? "Light" : "Dark"} theme`,
          title: `${choice === "light" ? "Light" : "Dark"} theme`, dataset: { themeChoice: choice },
          onclick: () => setTheme(choice),
        }, icon(choice === "light" ? "sun" : "moon", { size: 15 }),
        h("span", { class: "label" }, choice === "light" ? "Light" : "Dark")))),
      h("div", { class: "nav-foot-actions" },
        h("span", { class: "nav-local-label label" }, "Made for your day"),
        h("button", { type: "button", class: "collapse", "aria-label": collapsed ? "Expand navigation" : "Collapse navigation",
          "aria-expanded": String(!collapsed), onclick: toggleNav },
          icon(collapsed ? "chevron-right" : "chevron-left", { size: 15 })))));
}

// The reference's light appearance is the default; explicit preferences persist.
function theme() {
  return localStorage.getItem("homebase.theme") === "dark" ? "dark" : "light";
}

function applyTheme() {
  document.documentElement.dataset.theme = theme();
  document.dispatchEvent(new CustomEvent("homebase:theme-changed", { detail: theme() }));
}

function setTheme(choice) {
  localStorage.setItem("homebase.theme", choice);
  applyTheme();
  renderNav();
  renderStatus();
  navEl.querySelector(`[data-theme-choice="${choice}"]`)?.focus({ preventScroll: true });
}

// ---- page title, global actions, and live workspace status ----

function renderTopbar() {
  if (topEl.contains(document.activeElement) && document.activeElement.tagName === "INPUT") return;
  const label = (NAV.find(([id]) => id === route.view) || NAV[0])[1];
  const agent = route.view === "agents" && route.params[0]
    ? state.agents.find((a) => a.id === decodeURIComponent(route.params[0])) : null;
  const sub = agent ? agent.title || agent.project || "Session" : null;
  const killed = !!state.settings["ai.kill_switch"];
  const syncBtn = h("button", { class: "btn btn-primary sync-button", type: "button", onclick: async () => {
    syncBtn.disabled = true;
    try { await api("POST", "/api/sync"); } finally { syncBtn.disabled = false; }
  } }, icon("refresh", { size: 14 }), h("span", {}, "Sync now"));
  topEl.replaceChildren(
    h("div", { class: "title" }, h("h1", {}, label), sub ? h("span", { class: "sub" }, sub) : null),
    h("div", { class: "actions" },
      state.ready ? healthPill(state.connectors) : null,
      h("label", { class: "topbar-search" }, icon("search", { size: 15 }),
        h("input", { type: "search", class: "search", placeholder: "Search...", "aria-label": "Search items",
        value: route.view === "inbox" ? route.query.get("q") || "" : "",
        onkeydown: (e) => {
          if (e.key !== "Enter") return;
          const q = e.target.value.trim();
          location.hash = q ? `#/inbox?q=${encodeURIComponent(q)}` : "#/inbox";
          e.target.blur();
        } }), h("kbd", { "aria-hidden": "true" }, "/")),
      h("button", { class: `btn ai-toggle ${killed ? "ai-off" : "ai-on"}`, type: "button", "aria-pressed": String(!killed),
        title: killed ? "AI is off. Click to allow AI runs." : "Kill switch: stop all AI runs now",
        onclick: () => api("PUT", "/api/settings", { "ai.kill_switch": !killed }) },
        icon("sparkles", { size: 14 }), killed ? "AI off" : "AI on"),
      syncBtn));
}

function renderStatus() {
  const conn = state.connection;
  const waiting = agentsWaiting().length;
  const lastSync = state.connectors.filter((c) => c.enabled).map((c) => c.last_sync_at).filter(Boolean).sort().pop();
  statusEl.replaceChildren(
    h("div", { class: "grp" },
      h("span", { role: "status" }, h("span", { class: `dot ${conn === "connected" ? "ok" : conn === "disconnected" ? "bad" : ""}` }),
        conn === "connected" ? "Live" : conn === "disconnected" ? "Reconnecting…" : "Connecting…"),
      h("span", { class: "sep" }),
      h("span", {}, lastSync ? `Last sync ${timeAgo(lastSync)}` : "Not synced yet"),
      state.agents.length ? [h("span", { class: "sep" }), h("span", {}, `${state.agents.length} agents${waiting ? ` · ${waiting} waiting on you` : ""}`)] : null,
      state.demo ? [h("span", { class: "sep" }), h("span", {}, "Demo data")] : null,
      !state.demo && state.runMode === "terminal" ? [h("span", { class: "sep" }),
        h("a", { href: "#/settings", class: "status-link", title: "It stops when that terminal closes. Install the login service to keep it running." }, "Running from a terminal")] : null),
    h("div", { class: "grp" },
      h("button", { type: "button", class: "status-shortcuts", onclick: () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "?" })), title: "Keyboard shortcuts" },
        icon("help", { size: 13 }), "Shortcuts"),
      h("span", { class: "sep" }),
      h("span", {}, `Homebase ${state.version || ""}`.trim())));
}

function toggleNav() {
  document.body.classList.toggle("nav-collapsed");
  localStorage.setItem("homebase.navCollapsed", document.body.classList.contains("nav-collapsed") ? "1" : "");
  renderNav();
}

let deferred = false;
let scrollUntil = 0;
let scrollTimer = null;
let refreshAfterScroll = false;

function deferWhileScrolling() {
  scrollUntil = performance.now() + 180;
  clearTimeout(scrollTimer);
  scrollTimer = setTimeout(() => {
    if (refreshAfterScroll) { refreshAfterScroll = false; renderMain(); }
  }, 190);
}

mainEl.addEventListener("wheel", deferWhileScrolling, { passive: true });
mainEl.addEventListener("touchmove", deferWhileScrolling, { passive: true });

function userIsEditing() {
  const el = document.activeElement;
  return el && mainEl.contains(el) && ["INPUT", "SELECT", "TEXTAREA"].includes(el.tagName);
}

function renderMain(routeChanged = false) {
  const view = VIEWS[route.view] || home;
  if (!routeChanged && document.body.classList.contains("agent-dialog-open")) return;
  if (!routeChanged && performance.now() < scrollUntil) { refreshAfterScroll = true; return; }
  if (!routeChanged && state.ready && mainEl.firstChild) {
    if (view.staticView && !mainEl.querySelector(".loading")) return;
    // Don't yank a menu or an input out from under the user; catch up when they leave it.
    if (mainEl.querySelector("details.snooze[open]")) return;
    if (userIsEditing()) {
      if (!deferred) {
        deferred = true;
        mainEl.addEventListener("focusout", () => { deferred = false; setTimeout(() => renderMain(), 0); }, { once: true });
      }
      return;
    }
  }
  // Preserve card scroll positions across live re-renders.
  const scroll = {};
  const pageScroll = mainEl.scrollTop;
  const focusedAgent = mainEl.contains(document.activeElement)
    ? document.activeElement?.closest("[data-agent-id]")?.dataset.agentId : null;
  for (const el of mainEl.querySelectorAll("[data-scroll]")) scroll[el.dataset.scroll] = el.scrollTop;
  const frag = document.createElement("div");
  frag.className = "view";
  if (!state.ready) frag.append(h("p", { class: "loading" }, "Connecting…"));
  else view.render(frag, state, route);
  mainEl.replaceChildren(frag);
  for (const el of mainEl.querySelectorAll("[data-scroll]")) el.scrollTop = scroll[el.dataset.scroll] || 0;
  mainEl.scrollTop = routeChanged ? 0 : pageScroll;
  if (focusedAgent) mainEl.querySelector(`[data-agent-id="${CSS.escape(focusedAgent)}"]`)?.focus({ preventScroll: true });
}

const toastEl = document.createElement("div");
toastEl.className = "toasts";
toastEl.setAttribute("aria-live", "polite");
document.body.append(toastEl);

function renderToasts() {
  toastEl.replaceChildren(...state.toasts.map((t) => h("div", { class: `toast toast-${t.kind}`, role: "status" }, t.text)));
}

function renderAll() {
  if (document.body.classList.contains("agent-dialog-open")) { renderToasts(); return; }
  renderNav();
  renderTopbar();
  renderMain();
  renderStatus();
  renderToasts();
}

// The skip link must not change the hash (the router owns it).
document.querySelector(".skip").addEventListener("click", (e) => { e.preventDefault(); mainEl.focus(); });
if (localStorage.getItem("homebase.navCollapsed")) document.body.classList.add("nav-collapsed");
applyTheme();
installKeys();
installAgentDialogs();
subscribe(renderAll);
subscribe(checkNotifications);
// First run: nothing is set up yet, so open Setup instead of an empty Home (once per load).
let firstRunChecked = false;
subscribe((s) => {
  if (firstRunChecked || !s.ready) return;
  firstRunChecked = true;
  if (s.setup?.needed && (!location.hash || location.hash === "#/" || location.hash === "#/home")) location.hash = "#/setup";
});
startRouter((r) => {
  closeAgentDialog();
  route = r;
  detachExcept(null);
  renderNav();
  renderTopbar();
  renderMain(true);
  mainEl.focus({ preventScroll: true });
});
connect({
  token,
  onSnapshot: applySnapshot,
  onEvent: (msg) => (msg.type.startsWith("term.") ? onTerminalMessage(msg) : applyEvent(msg)),
  onStatus: setConnection,
  onOpen: () => setTimeout(reattachAll, 50),
});
// Local UI state changes (e.g. a card's filter chip) ask for a re-render.
document.addEventListener("homebase:rerender", () => renderMain());
document.addEventListener("homebase:agent-dialog-closed", renderAll);
// Relative times ("synced 2m ago") stay honest without new events.
setInterval(renderAll, 30000);
