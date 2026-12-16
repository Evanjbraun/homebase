// Home: top bar, setup banners, source alerts, suggested next steps, Brief strip, card grid.

import { renderBrief } from "../cards/brief.js";
import * as actions from "../cards/actions.js";
import * as agents from "../cards/agents.js";
import * as announcements from "../cards/announcements.js";
import * as calendar from "../cards/calendar.js";
import * as code from "../cards/code.js";
import * as dms from "../cards/dms.js";
import * as email from "../cards/email.js";
import * as news from "../cards/news.js";
import * as nextSteps from "../cards/next-steps.js";
import * as spend from "../cards/spend.js";
import { connectorName } from "../cards/sources.js";
import { h, mount, timeAgo } from "../dom.js";
import { icon } from "../icons.js";

const CARDS = Object.fromEntries([dms, email, actions, announcements, news, calendar, code, agents, spend].map((c) => [c.id, c]));

export function healthPill(all) {
  const connectors = all.filter((c) => c.enabled);
  if (!connectors.length) return h("a", { class: "pill pill-muted", href: "#/connectors" }, "No sources connected");
  const ok = connectors.filter((c) => c.health === "ok").length;
  const last = connectors.map((c) => c.last_sync_at).filter(Boolean).sort().pop();
  const cls = ok === connectors.length ? "pill-ok" : "pill-warn";
  return h("a", { class: `pill ${cls}`, role: "status", href: "#/connectors" },
    `${ok}/${connectors.length} sources healthy · synced ${timeAgo(last)}`);
}

// A source that got signed out, broke, or read suspiciously little gets a banner. It goes
// away ALERT_MS after you first see it, when you close it, or when the source recovers;
// the Connectors page keeps showing the problem. A problem that comes back shows again.
const ALERT_MS = 30 * 60 * 1000;
const SEEN_KEY = "homebase.alertsSeen"; // problem key -> when it was first on screen
const SIGNED_OUT = new Set(["needs_auth", "needs_admin_consent", "forbidden"]);
let alertTimer = null;

function sourceProblems(connectors) {
  const out = [];
  for (const c of connectors.filter((c) => c.enabled)) {
    const name = connectorName(c.id); // "slack (agent)" vs the built-in "slack", as on the cards
    if (SIGNED_OUT.has(c.health)) out.push({ key: `${c.id}|${c.health}`, text: `${name} needs you to sign in.` });
    else if (c.health === "error") {
      const why = (c.health_msg || "").slice(0, 160);
      out.push({ key: `${c.id}|error|${why}`, text: why ? `${name} isn't working: ${why}` : `${name} isn't working.` });
    } else if (c.thin) {
      const n = c.first_found;
      out.push({ key: `${c.id}|thin`, text: `The first read of ${name} found only ${n} item${n === 1 ? "" : "s"}. Expected more? Test it or edit what it looks for.` });
    }
  }
  return out;
}

function loadSeen() {
  try { return JSON.parse(localStorage.getItem(SEEN_KEY) || "{}"); } catch { return {}; }
}

// The problems still worth a banner. The clock starts only while the page is visible.
function freshAlerts(problems) {
  const old = loadSeen();
  const now = Date.now();
  const seen = {}; // only current problems are kept, so one that clears and comes back is new
  for (const p of problems) {
    const t = old[p.key] ?? (document.hidden ? undefined : now);
    if (t !== undefined) seen[p.key] = t;
  }
  localStorage.setItem(SEEN_KEY, JSON.stringify(seen));
  const fresh = problems.filter((p) => seen[p.key] === undefined || now - seen[p.key] < ALERT_MS);
  clearTimeout(alertTimer);
  const due = fresh.map((p) => seen[p.key]).filter((t) => t !== undefined);
  if (due.length) {
    alertTimer = setTimeout(() => document.dispatchEvent(new CustomEvent("homebase:rerender")),
      Math.min(...due) + ALERT_MS - now + 100);
  }
  return fresh;
}

function alertBanner(state) {
  const fresh = freshAlerts(sourceProblems(state.connectors));
  if (!fresh.length) return null;
  const dismiss = () => {
    localStorage.setItem(SEEN_KEY, JSON.stringify({ ...loadSeen(), ...Object.fromEntries(fresh.map((p) => [p.key, 0])) }));
    document.dispatchEvent(new CustomEvent("homebase:rerender"));
  };
  return h("section", { class: "panel home-banner home-alert", role: "status" },
    h("div", {}, h("h2", {}, fresh.length === 1 ? "A source needs a look" : `${fresh.length} sources need a look`),
      h("ul", { class: "alert-list" }, fresh.map((p) => h("li", {}, p.text)))),
    h("div", { class: "alert-actions" },
      h("a", { class: "btn", href: "#/connectors" }, "Open Connectors"),
      h("button", { class: "btn icon-btn", type: "button", title: "Dismiss", "aria-label": "Dismiss", onclick: dismiss }, "✕")));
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
    alertBanner(state),
    nextSteps.render(state),
    state.cards.order.includes("brief") && !hidden.has("brief") ? renderBrief(state) : null,
    h("section", { class: "home-widgets", "aria-labelledby": "workspace-heading" },
      h("div", { class: "home-widgets-head" }, h("div", {}, h("h2", { id: "workspace-heading" }, "Your workspace"),
        h("p", {}, "Messages, tasks, and updates.")),
      h("a", { class: "workspace-settings", href: "#/settings" }, icon("settings", { size: 15 }), "Customize")),
      h("div", { class: "grid", "aria-live": "polite" }, order.map((id) => CARDS[id].render(state)))));
}
