// Connectors: honest health, enable/disable, per-connector AI permission, auth setup.

import { api } from "../api.js";
import { emptyState } from "../cards/card.js";
import { h, mount, timeAgo } from "../dom.js";

const META = {
  gmail: {
    name: "Gmail",
    what: "Recent inbox emails in the Email widget. Important highlights Gmail stars, importance labels, Primary inbox, and Homebase triage. All inbox includes other mail; spam and trash are excluded.",
    auth: "Create a Google Desktop OAuth app with the Gmail API enabled (docs/email-setup.md). Save its client ID and client secret, then connect your Gmail account. Access is read-only; credentials stay in your OS keyring.",
  },
  github: {
    name: "GitHub",
    what: "Review requests, your PRs with failing checks, assigned PRs, @mentions, and unread notifications. Read-only: Homebase never writes to GitHub.",
    auth: "Uses the gh CLI if you're logged in (run `gh auth login`). Otherwise, add a personal access token with read access to repos and notifications. It's stored in your OS keyring, never in Homebase's database.",
    token: "GitHub personal access token",
  },
  slack: {
    name: "Slack",
    what: "Your DMs and group DMs, @mentions, and messages in your announcement channels. Read-only: Homebase never posts or marks anything read.",
    auth: "Create a small Slack app and paste its User OAuth Token (xoxp-…). Steps, including a ready-made manifest, are in docs/slack-setup.md. Your workspace admin may need to approve the app. The token is stored only in your OS keyring.",
    token: "Slack user token (xoxp-…)",
  },
  msgraph: {
    name: "Outlook / Microsoft 365",
    what: "Outlook inbox mail in the Email widget, Teams chats, and upcoming meetings. Important highlights Focused Inbox, high importance, flags, and Homebase triage. Read-only access.",
    auth: "Register a free public-client app in Entra ID (steps in docs/msgraph-setup.md), paste its client ID here, then sign in with a one-time code. If your tenant requires admin approval, Homebase shows the exact error. The sign-in token is encrypted on disk and its key is kept in your OS keyring.",
  },
  rss: {
    name: "RSS / Atom feeds",
    what: "Company blogs and status pages, shown as Company Announcements. Configure feeds in config.toml (see docs/add-a-source.md).",
    auth: null,
  },
  demo: { name: "Demo data", what: "Fake items for every card. Only present in --demo mode.", auth: null },
};

const HEALTH_LABEL = {
  ok: "Healthy", needs_auth: "Needs sign-in", needs_admin_consent: "Needs admin consent",
  forbidden: "Forbidden", rate_limited: "Rate limited", error: "Error", unknown: "Not checked yet",
};

function healthBadge(c) {
  if (!c.enabled) return h("span", { class: "pill pill-muted" }, "Off");
  const cls = c.health === "ok" ? "pill-ok" : c.health === "unknown" ? "pill-muted"
    : c.health === "error" || c.health === "forbidden" ? "pill-bad" : "pill-warn";
  return h("span", { class: `pill ${cls}` }, HEALTH_LABEL[c.health] || c.health);
}

function tokenForm(c, label) {
  const input = h("input", { class: "input grow", type: "password", autocomplete: "off",
    placeholder: label, "aria-label": label });
  const status = h("span", { class: "form-status", role: "status" });
  const form = h("form", { class: "add-task", onsubmit: async (e) => {
    e.preventDefault();
    try {
      await api("PUT", `/api/connectors/${c.id}/token`, { token: input.value.trim() });
      input.value = "";
      status.textContent = "Saved to your OS keyring.";
    } catch (err) { status.textContent = `Not saved: ${err.message}`; }
  } }, input, h("button", { class: "btn", type: "submit" }, "Save token"));
  return h("div", {},
    form,
    c.has_token ? h("p", { class: "hint" }, "A token is stored. ",
      h("button", { class: "btn", type: "button", onclick: () => api("DELETE", `/api/connectors/${c.id}/token`) }, "Remove token")) : null,
    status);
}

// A source the agent collector reads with the user's own MCP tools (agent:<name>).
function collectorCard(c) {
  const cfg = c.collector || {};
  const name = c.id.slice(6);
  const window = cfg.window === "upcoming" ? "Each run reads the next 24 hours."
    : "Each run reads only what's new since its last successful run, never more than 24 hours back.";
  return h("section", { class: "panel connector" },
    h("header", { class: "connector-head" },
      h("h2", {}, `${name} (agent)`), healthBadge(c),
      h("span", { class: "updated" }, c.last_sync_at ? `collected ${timeAgo(c.last_sync_at)}` : "never collected")),
    h("p", { class: "hint" }, `Read by the agent collector with read-only tools. ${window}`),
    (cfg.servers || []).length ? h("p", { class: "hint" }, `Servers (read tools only): ${cfg.servers.join(", ")}`) : null,
    (cfg.tools || []).length ? h("p", { class: "hint" }, `Tools: ${cfg.tools.join(", ")}`) : null,
    c.health_msg ? h("p", { class: c.health === "ok" ? "hint" : "err" }, c.health_msg) : null,
    h("div", { class: "connector-controls" },
      h("label", { class: "field check" },
        h("input", { type: "checkbox", checked: c.enabled, onchange: (e) => api("PATCH", `/api/connectors/${c.id}`, { enabled: e.target.checked }) }), " Enabled"),
      c.enabled ? h("button", { class: "btn", type: "button", onclick: () => api("POST", "/api/jobs/collect/run") }, "Collect now") : null));
}

function connectorCard(c) {
  if (c.collector) return collectorCard(c);
  const meta = META[c.id] || (c.id.startsWith("mcp:")
    ? { name: `${c.id.slice(4)} (MCP)`, what: "A config-driven MCP source: one tool call per sync, results mapped to items. See docs/add-a-source.md.", auth: null }
    : { name: c.id, what: "", auth: null });
  const toggle = (key) => (e) => api("PATCH", `/api/connectors/${c.id}`, { [key]: e.target.checked });
  const showAuth = meta.auth && c.enabled && c.health !== "ok";
  return h("section", { class: "panel connector" },
    h("header", { class: "connector-head" },
      h("h2", {}, meta.name), healthBadge(c),
      h("span", { class: "updated" }, c.last_sync_at ? `synced ${timeAgo(c.last_sync_at)}` : "never synced")),
    h("p", { class: "hint" }, meta.what),
    c.enabled && c.health_msg ? h("p", { class: c.health === "ok" ? "hint" : "err" }, c.health_msg) : null,
    h("div", { class: "connector-controls" },
      h("label", { class: "field check" },
        h("input", { type: "checkbox", checked: c.enabled, onchange: toggle("enabled") }), " Enabled"),
      h("label", { class: "field check", title: "When off, this source syncs but its content is never sent to an AI model." },
        h("input", { type: "checkbox", checked: c.ai_allowed !== false, onchange: toggle("ai_allowed") }), " Send content to AI"),
      h("button", { class: "btn", type: "button", onclick: () => api("POST", `/api/connectors/${c.id}/check`) }, "Check connection"),
      c.enabled ? h("button", { class: "btn", type: "button", onclick: () => api("POST", `/api/jobs/sync:${c.id}/run`) }, "Sync now") : null),
    c.id === "gmail" && c.gmail ? gmailPanel(c, meta)
    : c.id === "msgraph" && c.graph ? graphPanel(c, meta)
    : showAuth || (meta.token && c.has_token)
      ? h("div", { class: "auth-help" }, h("p", {}, meta.auth), meta.token ? tokenForm(c, meta.token) : null)
      : null);
}

function gmailPanel(c, meta) {
  const g = c.gmail;
  const clientId = h("input", { class: "input grow", value: g.client_id || "", "aria-label": "Google Desktop app client ID", placeholder: "Google Desktop app client ID", spellcheck: "false" });
  const clientSecret = h("input", { class: "input grow", type: "password", autocomplete: "off", "aria-label": "Google client secret", placeholder: g.has_client_secret ? "Client secret saved (leave blank to keep)" : "Google client secret" });
  const status = h("span", { class: "form-status", role: "status" });
  const appForm = h("form", { class: "add-task", onsubmit: async (e) => {
    e.preventDefault();
    try {
      const body = { client_id: clientId.value.trim() };
      if (clientSecret.value.trim()) body.client_secret = clientSecret.value.trim();
      await api("PUT", "/api/connectors/gmail/app", body);
      clientSecret.value = "";
      document.dispatchEvent(new CustomEvent("homebase:rerender"));
    } catch (err) { status.textContent = err.message; }
  } }, clientId, clientSecret, h("button", { class: "btn", type: "submit" }, "Save Google app"));
  const connect = h("button", { class: "btn btn-primary", type: "button", disabled: !g.client_id || !g.has_client_secret, onclick: async () => {
    const tab = window.open("about:blank", "_blank");
    if (tab) tab.opener = null;
    try {
      const login = await api("POST", "/api/connectors/gmail/login");
      if (tab) tab.location = login.authorization_url;
      else window.location.assign(login.authorization_url);
      status.textContent = "Finish signing in with Google, then return here.";
    } catch (err) { if (tab) tab.close(); status.textContent = err.message; }
  } }, "Connect Gmail");
  return h("div", { class: "auth-help" }, h("p", {}, meta.auth), appForm, status,
    g.account ? h("p", {}, `Signed in as ${g.account}. `, h("button", { class: "btn", type: "button", onclick: async () => {
      try { await api("POST", "/api/connectors/gmail/logout"); document.dispatchEvent(new CustomEvent("homebase:rerender")); }
      catch (err) { status.textContent = err.message; }
    } }, "Disconnect Gmail")) : connect);
}

// ---- Microsoft 365: app registration + device-code sign-in ----

let graphPoll = null;

function pollGraphLogin() {
  if (graphPoll) return;
  graphPoll = setInterval(async () => {
    try {
      const s = await api("GET", "/api/connectors/msgraph/login");
      if (s.status !== "pending") {
        clearInterval(graphPoll);
        graphPoll = null;
        document.dispatchEvent(new CustomEvent("homebase:rerender"));
      }
    } catch { /* server restarting; keep polling */ }
  }, 3000);
}

function graphPanel(c, meta) {
  const g = c.graph;
  const clientId = h("input", { class: "input grow", type: "text", value: g.client_id || "",
    placeholder: "Application (client) ID", "aria-label": "Application (client) ID", spellcheck: "false" });
  const tenant = h("input", { class: "input", type: "text", value: g.tenant === "organizations" ? "" : g.tenant || "",
    placeholder: "Tenant (optional)", "aria-label": "Tenant ID or domain (optional)", spellcheck: "false" });
  const emailOnly = h("input", { type: "checkbox", checked: !!g.email_only });
  const status = h("span", { class: "form-status", role: "status" });
  const appForm = h("form", { class: "add-task", onsubmit: async (e) => {
    e.preventDefault();
    try {
      await api("PUT", "/api/connectors/msgraph/app", { client_id: clientId.value.trim(), tenant: tenant.value.trim(), email_only: emailOnly.checked });
      status.textContent = "Saved.";
    } catch (err) { status.textContent = `Not saved: ${err.message}`; }
  } }, clientId, tenant,
    h("label", { class: "field check" }, emailOnly, " Email only (skip Teams and Calendar)"),
    h("button", { class: "btn", type: "submit" }, "Save"));

  const login = g.login || {};
  let signIn;
  if (login.status === "pending") {
    pollGraphLogin();
    signIn = h("div", { class: "device-code", role: "status", "aria-live": "polite" },
      h("p", {}, "Open ", h("a", { href: login.verification_uri, target: "_blank", rel: "noopener noreferrer" }, login.verification_uri),
        " and enter this code:"),
      h("p", { class: "code" }, login.user_code),
      h("p", { class: "hint" }, "Waiting for you to finish signing in…"));
  } else if (g.account) {
    signIn = h("p", {}, `Signed in as ${g.account}. `,
      h("button", { class: "btn", type: "button", onclick: () => api("POST", "/api/connectors/msgraph/logout") }, "Sign out"));
  } else {
    signIn = h("div", {},
      login.status === "error" ? h("p", { class: "err" }, login.message) : null,
      h("button", { class: "btn btn-primary", type: "button", disabled: !g.client_id, onclick: async () => {
        try { await api("POST", "/api/connectors/msgraph/login"); pollGraphLogin(); }
        catch (err) { status.textContent = err.message; }
        document.dispatchEvent(new CustomEvent("homebase:rerender"));
      } }, "Sign in to Microsoft 365"));
  }
  return h("div", { class: "auth-help" }, h("p", {}, meta.auth), appForm, status, signIn);
}

export function render(root, state) {
  const list = h("div", {}, state.connectors.length
    ? state.connectors.map((c) => connectorCard({ ...c, ai_allowed: state.settings[`connectors.${c.id}.ai_allowed`] }))
    : h("div", { class: "panel" }, emptyState("No connectors registered.")));
  mount(root, 
    h("div", { class: "topbar" }, h("h1", {}, "Connectors")),
    h("p", { class: "hint page-note" },
      "Data is fetched with plain APIs, with no AI involved. Connecting work accounts may be subject to your employer's policies."),
    list);
  // has_token and Graph sign-in details aren't part of live state; fetch them per render.
  api("GET", "/api/connectors").then((rows) => {
    const extra = Object.fromEntries(rows.map((r) => [r.id, r]));
    list.replaceChildren(...state.connectors.map((c) => connectorCard({
      ...c, ai_allowed: state.settings[`connectors.${c.id}.ai_allowed`],
      has_token: extra[c.id]?.has_token, graph: extra[c.id]?.graph, gmail: extra[c.id]?.gmail,
    })));
  }).catch(() => {});
}
