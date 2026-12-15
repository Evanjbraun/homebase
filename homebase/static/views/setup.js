// Setup: first run, or any time. Checks Python and your logins, finds your Claude
// connectors (turn them on: that's the default way in), imports MCP servers hidden by
// isolation, offers the login service, and starts your agent brief. Same steps as
// `homebase setup` in a terminal. Nothing is saved without a click, and what you choose
// is kept in Homebase's database, so it lasts past setup.

import { api } from "../api.js";
import { h, mount, setStatus } from "../dom.js";
import * as cc from "./claude-connectors.js";
import { keepRunning } from "./keep-running.js";

export const staticView = true; // forms: don't re-render under the user on live events

let data = null; // GET /api/setup
let svc = null; // GET /api/service (asks the OS, so only once per visit)
let body = null;

function step(n, title, intro, ...rest) {
  return h("section", { class: "panel cpanel" },
    h("header", { class: "cpanel-head" }, h("div", {}, h("h2", {}, `${n}. ${title}`), intro ? h("p", { class: "hint" }, intro) : null)),
    ...rest);
}

function accountsStep(s) {
  const py = s.python;
  const ai = s.ai;
  const target = ai.default_provider === "codex_cli" ? ai.codex : ai.claude;
  return step(1, "Your setup", null,
    h("dl", { class: "facts" },
      h("dt", {}, "Python"), h("dd", {}, `${py.ok ? "✓" : "!"} ${py.version} (needs ${py.required}+) · ${py.install_method} · upgrade: `, h("code", {}, py.upgrade)),
      h("dt", {}, "Claude"), h("dd", {}, ai.claude.summary),
      h("dt", {}, "Codex"), h("dd", {}, ai.codex.summary),
      h("dt", {}, "AI content goes to"), h("dd", {}, `${target.summary} (${ai.default_provider}; change it in Settings)`),
      h("dt", {}, "Data folder"), h("dd", {}, h("code", {}, s.data_dir))),
    ai.claude.connectors === false
      ? h("p", { class: "note-warn" }, "claude.ai connectors load only when claude is logged in with a claude.ai account. Local MCP servers still work.")
      : null);
}

function connectorsStep(s) {
  const view = s.collector;
  return step(2, "Turn on your Claude connectors",
    `Homebase reads what's new in the tools you already connected to Claude, every ${view.every_minutes} minutes, with read-only tools. No app registrations or tokens.`,
    h("div", { class: "cpanel-actions-row" }, view.servers.length ? cc.scanButton() : null, cc.scanNote()),
    cc.serverList(view),
    cc.hiddenNote(view));
}

function importStep(s) {
  if (!s.import.length) return null;
  const out = h("span", { class: "form-status", role: "status" });
  const boxes = s.import.map((f) => h("input", { type: "checkbox", value: f.id }));
  const mode = h("select", { class: "input", "aria-label": "Where secrets go" },
    h("option", { value: "keyring" }, "Secrets go to the OS keyring"),
    h("option", { value: "env" }, "I'll set environment variables"));
  return step(3, "Import MCP servers from your Claude settings",
    "Servers in your own Claude settings aren't loaded (so a rule there can't widen what Homebase may call). Import the ones to read: each secret becomes a ${VAR} reference, never a copy.",
    h("ul", { class: "pick-list" }, s.import.map((f, i) => h("li", {},
      h("label", { class: "field check" }, boxes[i], h("strong", {}, ` ${f.name}`)),
      h("span", { class: "hint" }, `${f.scope}${f.secrets.length ? ` · secrets: ${f.secrets.join(", ")}` : ""}`)))),
    h("div", { class: "form-actions" }, mode,
      h("button", { class: "btn", type: "button", onclick: async () => {
        const ids = boxes.filter((b) => b.checked).map((b) => b.value);
        if (!ids.length) return setStatus(out, "Pick at least one server.", true);
        try {
          const r = await api("POST", "/api/setup/import", { ids, mode: mode.value });
          setStatus(out, `${r.notes.join(" · ")}. Scan again to see their tools.`);
          await load();
        } catch (err) { setStatus(out, err.message, true); }
      } }, "Import selected"), out));
}

// A GitHub Enterprise user's gh is often logged in to their company host only, so offer
// the hosts gh knows.
function githubStep(n, s) {
  const g = s.github;
  const out = h("span", { class: "form-status", role: "status" });
  const input = h("input", { class: "input", value: g.host || g.suggested, "aria-label": "GitHub host",
    placeholder: "github.com or github.example.com" });
  const hosts = [...new Set(g.accounts.map((a) => a.host))];
  return step(n, "GitHub (optional)",
    "Pull requests on Home (review requests, failing checks, requested changes), read through your gh login. GitHub Enterprise works too.",
    g.accounts.length
      ? h("ul", { class: "pick-list" }, g.accounts.map((a) => h("li", {},
          h("strong", {}, a.host),
          h("span", { class: "hint" }, `${a.login}${a.active ? " (active)" : ""}${a.ok ? "" : " · run gh auth login again"}`),
          hosts.length > 1 ? h("button", { class: "btn", type: "button", onclick: () => { input.value = a.host; } }, "Use this host") : null)))
      : h("p", { class: "hint" }, g.problem || "gh isn't logged in. Run `gh auth login`, then come back."),
    h("div", { class: "form-actions" }, input,
      h("button", { class: "btn btn-primary", type: "button", onclick: async () => {
        const host = input.value.trim();
        try {
          await api("PUT", "/api/connectors/github/host", { host });
          if (!g.enabled) await api("PATCH", "/api/connectors/github", { enabled: true });
          Object.assign(g, { host, enabled: true });
          setStatus(out, `Saved. GitHub reads ${host}.`);
        } catch (err) { setStatus(out, err.message, true); }
      } }, g.enabled ? "Save host" : "Use this host and turn GitHub on"),
      g.enabled ? h("span", { class: "pill pill-ok" }, "On") : null, out));
}

function serviceStep(n) {
  return step(n, "Keep it running", null, keepRunning(svc));
}

function briefStep(n) {
  const out = h("span", { class: "form-status", role: "status" });
  return step(n, "Your agent brief",
    "A short, living note about you for the coding agents you start: your setup, where you work, and what's on your plate. Homebase keeps it under 500 words and refreshes it daily; your own notes go at the end. Edit or link it in Settings.",
    h("div", { class: "form-actions" },
      h("button", { class: "btn", type: "button", onclick: async () => {
        try {
          const b = await api("POST", "/api/brief/refresh");
          setStatus(out, b.error ? b.error : `Written: ${b.path} (${b.words} words).`, !!b.error);
        } catch (err) { setStatus(out, err.message, true); }
      } }, "Write it now"),
      h("a", { class: "btn", href: "#/settings" }, "Open in Settings"), out));
}

function doneRow() {
  return h("div", { class: "setup-done" },
    h("button", { class: "btn btn-primary", type: "button", onclick: async () => {
      await api("POST", "/api/setup/done");
      location.hash = "#/home";
    } }, "Done"),
    h("span", { class: "hint" }, "You can come back to Setup any time from the menu."));
}

function paint() {
  const s = data;
  body.replaceChildren();
  if (s.demo) {
    mount(body, h("div", { class: "panel cpanel" }, h("p", {}, "Demo mode uses fake data and saves no setup. Run `homebase` without --demo to set up your real connectors.")));
    return;
  }
  const n = s.import.length ? 4 : 3;
  mount(body,
    s.config_error ? h("p", { class: "err" }, s.config_error) : null,
    accountsStep(s), connectorsStep(s), importStep(s), githubStep(n, s), serviceStep(n + 1), briefStep(n + 2), doneRow());
}

async function load() {
  [data, svc] = await Promise.all([api("GET", "/api/setup"), api("GET", "/api/service").catch(() => null)]);
  paint();
}

// Live connector changes (switches, scans) repaint this page with fresh connector data.
document.addEventListener("homebase:rerender", () => {
  if (body?.isConnected && data) api("GET", "/api/collector").then((v) => { data.collector = v; paint(); }).catch(() => {});
});

export function render(root) {
  body = h("div", { class: "setup-body" }, h("p", { class: "hint" }, "Checking your setup…"));
  mount(root,
    h("div", { class: "topbar" }, h("h1", {}, "Setup")),
    h("p", { class: "hint page-note" }, "The same steps as `homebase setup` in a terminal. Nothing is saved without your click."),
    body);
  load().catch((err) => body.replaceChildren(h("p", { class: "err" }, `Couldn't load setup: ${err.message}`)));
}
