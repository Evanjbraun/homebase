// Connectors: your Claude connectors first (on/off switches; the default, no app
// registrations), custom sources, then the built-in API connectors under Advanced.

import { api } from "../api.js";
import { h, mount, setStatus, timeAgo } from "../dom.js";
import * as cc from "./claude-connectors.js";

const META = {
  gmail: {
    name: "Gmail",
    what: "Recent inbox emails in the Email widget. Important highlights Gmail stars, importance labels, Primary inbox, and Homebase triage. All inbox includes other mail; spam and trash are excluded.",
    auth: "Create a Google Desktop OAuth app with the Gmail API enabled (docs/email-setup.md). Save its client ID and client secret, then connect your Gmail account. Access is read-only; credentials stay in your OS keyring.",
  },
  github: {
    name: "GitHub",
    what: "Review requests, your PRs with failing checks, assigned PRs, @mentions, and unread notifications. Read-only: Homebase never writes to GitHub.",
    auth: "Uses the gh CLI if you're logged in (run `gh auth login`, or `gh auth login -h <host>` for GitHub Enterprise). Otherwise, add a personal access token for this host with read access to repos and notifications. It's stored in your OS keyring, never in Homebase's database.",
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

// ---- Claude connectors (the default way in) and custom sources ----

let collector = null; // GET /api/collector, refreshed on every render
let advancedOpen = false;

const reload = () => api("GET", "/api/collector").then((v) => { collector = v; });

function claudePanel(view) {
  const next = view.next_run_at ? `next read ${timeAgo(view.next_run_at)}` : "nothing turned on yet";
  return h("section", { class: "panel cpanel" },
    h("header", { class: "cpanel-head" },
      h("div", {},
        h("h2", {}, "Claude connectors"),
        h("p", { class: "hint" }, `Through your claude login · every ${view.every_minutes} minutes · ${view.enabled ? next : "reading is off"}`)),
      h("div", { class: "cpanel-actions" },
        cc.toggleSwitch({ checked: view.enabled, label: "Reading on", text: "Reading",
          title: "Pause or resume reading every connector",
          onchange: async (e) => { await api("PUT", "/api/collector", { enabled: e.target.checked }); await reload(); cc.rerender(); } }),
        view.servers.length ? cc.scanButton(reload) : null)),
    h("p", { class: "hint cpanel-intro" }, "Turn one on and Homebase reads what's new in it with read-only tools. No app registrations or tokens."),
    cc.scanNote(),
    view.config_error ? h("p", { class: "err" }, view.config_error) : null,
    cc.serverList(view, reload),
    cc.hiddenNote(view));
}

function customPanel(view) {
  const single = new Set(view.servers.filter((s) => s.source).map((s) => s.source));
  const custom = view.sources.filter((s) => !single.has(s.name));
  const adding = cc.ui.editing?.isNew;
  return h("section", { class: "panel cpanel" },
    h("header", { class: "cpanel-head" },
      h("div", {}, h("h2", {}, "Custom sources"),
        h("p", { class: "hint" }, "Read several connectors together, pin exact tools, or keep sources in config.toml by hand.")),
      h("div", { class: "cpanel-actions" },
        adding ? null : h("button", { class: "btn", type: "button", onclick: () => { cc.ui.editing = cc.newDraft(); cc.rerender(); } }, "Add custom source"))),
    view.broken.map((b) => h("p", { class: "err" }, `${b.id.replace(/^agent:/, "")}: ${b.message}`)),
    custom.length ? h("ul", { class: "server-list" }, custom.map((src) => customRow(view, src))) : null,
    !custom.length && !adding ? h("p", { class: "hint" }, "None yet.") : null,
    adding ? h("div", { class: "editor-wrap" }, cc.sourceEditor(view, cc.ui.editing)) : null);
}

function customRow(view, src) {
  const result = cc.ui.results.get(src.name);
  const editing = cc.ui.editing && !cc.ui.editing.isNew && cc.ui.editing.key === src.name;
  const fromConfig = src.origin === "config";
  return h("li", { class: `server-row${src.enabled ? " is-on" : ""}` },
    cc.toggleSwitch({ checked: src.enabled, label: `Read ${src.name}`,
      title: src.enabled ? "Pause this source" : "Turn this source on",
      onchange: async (e) => { await api("PATCH", `/api/connectors/${src.id}`, { enabled: e.target.checked }); await reload(); cc.rerender(); } }),
    h("div", { class: "server-main" },
      h("div", { class: "server-title" }, h("strong", {}, src.name),
        fromConfig ? h("span", { class: "pill pill-muted", title: "Edit it in config.toml" }, "config.toml") : null,
        src.health && src.health !== "unknown" ? healthBadge({ enabled: src.enabled, health: src.health }) : null),
      h("p", { class: "hint" }, [src.servers.join(", "), src.tools.length ? `${src.tools.length} exact tool(s)` : null, src.kinds.join(", ")].filter(Boolean).join(" · ")),
      h("p", { class: "hint" }, `Looks for: ${src.look_for}`),
      src.health_msg && src.health !== "ok" ? h("p", { class: "err" }, src.health_msg) : null,
      cc.resultLine(result),
      editing ? cc.sourceEditor(view, cc.ui.editing) : null),
    h("div", { class: "server-actions" },
      src.enabled ? h("button", { class: "btn", type: "button", onclick: () => cc.testSource(src.name) }, "Test now") : null,
      !fromConfig && !editing ? h("button", { class: "btn", type: "button", onclick: () => { cc.ui.editing = cc.draftFor(src, src.name); cc.rerender(); } }, "Edit") : null,
      !fromConfig ? h("button", { class: "btn", type: "button", onclick: async () => {
        if (!confirm(`Remove the source "${src.name}"? Items it already collected stay.`)) return;
        try { await api("DELETE", `/api/collector/sources/${encodeURIComponent(src.name)}`); }
        catch (err) { cc.ui.results.set(src.name, { text: err.message, bad: true }); }
        await reload(); cc.rerender();
      } }, "Delete") : null));
}

function githubHost(c) {
  const out = h("span", { class: "form-status", role: "status" });
  const host = h("input", { class: "input grow", value: c.github?.host || "github.com", "aria-label": "GitHub host",
    placeholder: "github.com or your Enterprise host", spellcheck: "false" });
  return h("form", { class: "add-task", onsubmit: async (e) => {
    e.preventDefault();
    try {
      await api("PUT", "/api/connectors/github/host", { host: host.value.trim() });
      setStatus(out, "Saved.");
    } catch (err) { setStatus(out, err.message, true); }
  } }, h("span", { class: "field-label" }, "Host"), host, h("button", { class: "btn", type: "submit" }, "Save host"), out);
}

function connectorCard(c, state) {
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
    c.id === "github" && !state.demo ? githubHost(c) : null,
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
  const builtins = state.connectors.filter((c) => !c.collector);
  const cards = (extra = {}) => builtins.map((c) => connectorCard({
    ...c, ai_allowed: state.settings[`connectors.${c.id}.ai_allowed`],
    has_token: extra[c.id]?.has_token, graph: extra[c.id]?.graph, gmail: extra[c.id]?.gmail, github: extra[c.id]?.github,
  }, state));
  const list = h("div", { class: "builtin-list" }, cards());
  const top = h("div", {});
  const paint = () => {
    top.replaceChildren();
    mount(top, collector ? [claudePanel(collector), customPanel(collector)] : h("p", { class: "hint" }, "Loading your connectors…"));
  };
  if (state.demo) {
    mount(root,
      h("div", { class: "topbar" }, h("h1", {}, "Connectors")),
      h("p", { class: "hint page-note" }, "Demo mode: fake data from the demo connector. In real mode, this page lists your Claude connectors with on/off switches."),
      list);
    return;
  }
  paint();
  const advanced = h("details", { class: "panel advanced", open: advancedOpen, ontoggle: (e) => { advancedOpen = e.target.open; } },
    h("summary", {}, h("span", { class: "advanced-title" }, "Advanced: built-in connectors"), h("span", { class: "hint" }, "optional")),
    h("p", { class: "hint advanced-intro" }, "Direct API connectors that need their own app registration or token. Use one if a tool isn't connected to Claude, or to sync without any AI. Connecting work accounts may be subject to your employer's policies."),
    list);
  mount(root,
    h("div", { class: "topbar" }, h("h1", {}, "Connectors")),
    state.setup?.config_error ? h("p", { class: "err page-note" }, state.setup.config_error) : null,
    top, advanced);
  // Token, sign-in, host, and collector details aren't part of live state; fetch them per render.
  Promise.all([api("GET", "/api/connectors"), api("GET", "/api/collector")]).then(([rows, view]) => {
    collector = view;
    paint();
    const extra = Object.fromEntries(rows.map((r) => [r.id, r]));
    list.replaceChildren(...cards(extra));
  }).catch(() => {});
}
