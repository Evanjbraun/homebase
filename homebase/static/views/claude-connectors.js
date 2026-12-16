// Claude connectors: the MCP servers your claude CLI reaches (claude.ai connectors and
// servers in Homebase's mcp.json), each with an on/off switch. Shared by the Connectors
// and Setup pages. What must survive live re-renders (an open editor, test results, a
// scan in progress) lives in `ui`.

import { api } from "../api.js";
import { h, setStatus, timeAgo } from "../dom.js";

export const ui = { editing: null, results: new Map(), scanning: false, scanNote: null, signInOpen: false, allServers: false };
const SIGN_IN_URL = "https://claude.ai/settings/connectors";
export const rerender = () => document.dispatchEvent(new CustomEvent("homebase:rerender"));

const STATUS = {
  connected: ["pill-ok", "Connected"],
  pending: ["pill-warn", "Still connecting"],
  "needs-auth": ["pill-muted", "Not signed in"],
  failed: ["pill-bad", "Failed"],
  disabled: ["pill-muted", "Disabled in Claude"],
  "missing-env": ["pill-warn", "Missing secret"],
  unknown: ["pill-muted", "Not checked"],
};

// Not signed in, or turned off in Claude: the user's choice, never counted as a failure.
const OFF = new Set(["needs-auth", "disabled"]);

export function statusPill(status) {
  const [cls, label] = STATUS[status] || ["pill-bad", status];
  return h("span", { class: `pill ${cls}` }, label);
}

// A status line from { text, bad } (or nothing).
export function resultLine(r) {
  return r ? h("p", { class: r.bad ? "err" : "form-status", role: "status" }, r.text) : null;
}

export function scanNote() {
  return resultLine(ui.scanNote);
}

// An on/off switch: a real checkbox underneath, so keyboards and screen readers work.
export function toggleSwitch({ checked, disabled = false, label, title, onchange, text = null }) {
  return h("label", { class: text ? "toggle toggle-labeled" : "toggle", title },
    h("input", { type: "checkbox", role: "switch", checked, disabled, "aria-label": label, onchange }),
    h("span", { class: "toggle-track", "aria-hidden": "true" }),
    text ? h("span", {}, text) : null);
}

export async function scan(onDone) {
  ui.scanning = true;
  ui.scanNote = { text: "Looking for your Claude connectors (one small Haiku call; it waits for them to connect)…", bad: false };
  rerender();
  try {
    const r = await api("POST", "/api/collector/scan");
    const count = (pred) => r.servers.filter(pred).length;
    const connected = count((s) => s.status === "connected");
    const off = count((s) => OFF.has(s.status));
    const broken = r.servers.length - connected - off;
    ui.scanNote = r.error
      ? { text: `The scan couldn't run: ${r.error}`, bad: true }
      : { text: `${connected} connected`
          + (broken ? `, ${broken} not working yet (see each one below)` : "")
          + (off ? `, ${off} not signed in or turned off` : "") + ".",
        bad: r.exit_code === 1 };
  } catch (err) {
    ui.scanNote = { text: err.message, bad: true };
  }
  ui.scanning = false;
  await onDone?.();
  rerender();
}

export function scanButton(onDone, label = "Scan again") {
  return h("button", { class: "btn", type: "button", disabled: ui.scanning, onclick: () => scan(onDone) },
    ui.scanning ? "Scanning…" : label);
}

function testSummary(r) {
  const run = r.run;
  if (run.status !== "ok") return `Didn't work: ${run.error || run.status}${r.source.health_msg ? ` · ${r.source.health_msg}` : ""}`;
  return `Worked: ${run.items_in} item${run.items_in === 1 ? "" : "s"} found, ${run.items_out} new or changed.`
    + (run.error ? ` Note: ${run.error}` : "");
}

export async function testSource(name, key = name) {
  ui.results.set(key, { text: "Reading it now…", bad: false });
  rerender();
  try {
    const r = await api("POST", `/api/collector/sources/${encodeURIComponent(name)}/test`);
    ui.results.set(key, { text: testSummary(r), bad: r.run.status !== "ok" });
  } catch (err) {
    ui.results.set(key, { text: err.message, bad: true });
  }
  rerender();
}

export function draftFor(src, key) {
  return { key, isNew: false, draft: { name: src.name, servers: [...src.servers], kinds: [...src.kinds],
    window: src.window, look_for: src.look_for, tools: src.tools.join("\n") } };
}

export function newDraft() {
  return { key: "__new__", isNew: true, draft: { name: "", servers: [], kinds: ["dm", "mention", "email"],
    window: "new", look_for: "", tools: "" } };
}

export function sourceEditor(view, editing) {
  const d = editing.draft;
  const out = h("span", { class: "form-status", role: "status" });
  // Signed-out and turned-off connectors fold under "Show all" unless this source reads them.
  const status = new Map(view.servers.map((s) => [s.name, s.status]));
  const every = [...new Set([...view.servers.map((s) => s.name), ...d.servers])].sort();
  const usable = every.filter((sv) => !OFF.has(status.get(sv)) || d.servers.includes(sv));
  const servers = ui.allServers ? every : usable;
  const folded = every.length - usable.length;
  const bind = (key) => (e) => { d[key] = e.target.value; };
  const toggleIn = (key, value) => (e) => {
    d[key] = e.target.checked ? [...new Set([...d[key], value])] : d[key].filter((v) => v !== value);
  };
  return h("form", { class: "source-editor", onsubmit: async (e) => {
    e.preventDefault();
    const name = d.name.trim();
    const body = { servers: d.servers, kinds: d.kinds, window: d.window, look_for: d.look_for.trim(),
      tools: d.tools.split(/[\s,]+/).filter(Boolean) };
    try {
      await api("PUT", `/api/collector/sources/${encodeURIComponent(name)}`, body);
      ui.results.set(editing.key, { text: "Saved. It runs now.", bad: false });
      ui.editing = null;
      rerender();
    } catch (err) { setStatus(out, err.message, true); }
  } },
    h("div", { class: "editor-grid" },
      h("label", { class: "field" }, h("span", { class: "field-label" }, "Name"),
        h("input", { class: "input", value: d.name, disabled: !editing.isNew, required: true,
          pattern: "[a-z0-9][a-z0-9_\\-]{0,39}", title: "1-40 lowercase letters, digits, - or _", oninput: bind("name") })),
      h("label", { class: "field" }, h("span", { class: "field-label" }, "Window"),
        h("select", { class: "input", onchange: bind("window") },
          h("option", { value: "new", selected: d.window === "new" }, "What's new since the last run (24 h max)"),
          h("option", { value: "upcoming", selected: d.window === "upcoming" }, "The next 24 hours (calendars)")))),
    h("fieldset", { class: "fieldset" }, h("legend", {}, "Connectors to read"),
      h("div", { class: "check-grid" }, servers.length
        ? servers.map((sv) => h("label", { class: "field check" },
          h("input", { type: "checkbox", checked: d.servers.includes(sv), onchange: toggleIn("servers", sv) }), ` ${sv}`))
        : h("p", { class: "hint" }, "No connectors known yet: scan first.")),
      folded ? h("button", { class: "btn show-all", type: "button", onclick: () => { ui.allServers = !ui.allServers; rerender(); } },
        ui.allServers ? "Show fewer" : `Show all (${folded} not signed in or turned off)`) : null),
    h("fieldset", { class: "fieldset" }, h("legend", {}, "Kinds of items"),
      h("div", { class: "check-grid" }, view.kinds.map((k) => h("label", { class: "field check" },
        h("input", { type: "checkbox", checked: d.kinds.includes(k), onchange: toggleIn("kinds", k) }), ` ${k}`)))),
    h("label", { class: "field" }, h("span", { class: "field-label" }, "What to look for"),
      h("textarea", { class: "input", rows: "2", required: true, oninput: bind("look_for") }, d.look_for)),
    h("label", { class: "field" }, h("span", { class: "field-label" }, "Exact tools (optional): naming one vouches that it only reads; write tools are always refused"),
      h("textarea", { class: "input", rows: "2", placeholder: "mcp__server__tool, one per line", oninput: bind("tools") }, d.tools)),
    h("div", { class: "form-actions" },
      h("button", { class: "btn btn-primary", type: "submit" }, editing.isNew ? "Add source" : "Save"),
      h("button", { class: "btn", type: "button", onclick: () => { ui.editing = null; rerender(); } }, "Cancel"),
      out));
}

function serverSwitch(sv) {
  const can = sv.counts.read > 0 || sv.on;
  return toggleSwitch({ checked: sv.on, disabled: !can, label: `Read ${sv.label}`,
    title: can ? `Read ${sv.label}` : "No read tools found on this connector",
    onchange: async (e) => {
      try {
        await api("PUT", `/api/collector/servers/${encodeURIComponent(sv.name)}`, { on: e.target.checked });
        ui.results.set(sv.name, e.target.checked ? { text: "On: the first read runs now.", bad: false } : null);
      } catch (err) { ui.results.set(sv.name, { text: err.message, bad: true }); }
      rerender();
    } });
}

// One connector as a tile in the grid: name and switch on top, badges, details, then the
// buttons. A tile with its editor open spans the whole row so the form has room.
export function serverTile({ on, editing }, name, toggle, badges, main, actions) {
  return h("li", { class: `server-row${on ? " is-on" : ""}${editing ? " is-editing" : ""}` },
    h("div", { class: "server-head" }, name, toggle),
    badges.some(Boolean) ? h("div", { class: "server-badges" }, badges) : null,
    main,
    actions);
}

function serverRow(view, sv) {
  const src = sv.source ? view.sources.find((s) => s.name === sv.source) : null;
  const result = ui.results.get(sv.name);
  const editing = ui.editing && ui.editing.key === sv.name;
  const detail = [`${sv.counts.read} read tool${sv.counts.read === 1 ? "" : "s"}`, sv.origin || "Claude"];
  if (src?.last_sync_at && sv.on) detail.push(`read ${timeAgo(src.last_sync_at)}`);
  if (src?.last_found != null && sv.on) detail.push(`found ${src.last_found}`);
  const suggested = !sv.on && sv.suggested && sv.counts.read > 0;
  return serverTile({ on: sv.on, editing },
    h("strong", { class: "server-name" }, sv.label), serverSwitch(sv),
    [statusPill(sv.status), suggested ? h("span", { class: "pill pill-suggested", title: "It carries messages or work for you" }, "Suggested") : null],
    h("div", { class: "server-main" },
      h("p", { class: "hint" }, detail.join(" · ")),
      src && sv.on ? h("p", { class: "hint" }, `Looks for: ${src.look_for}`) : null,
      src?.thin && sv.on ? h("p", { class: "note-warn" },
        `Its first read found only ${src.first_found} item${src.first_found === 1 ? "" : "s"} in 24 hours. Expected more? Use Test now, or Edit what it looks for.`) : null,
      sv.note && sv.status !== "connected"
        ? h("p", { class: OFF.has(sv.status) && !sv.on ? "hint" : "note-warn" }, sv.note) : null,
      src?.health_msg && sv.on && src.health !== "ok" ? h("p", { class: "err" }, src.health_msg) : null,
      resultLine(result),
      editing ? sourceEditor(view, ui.editing) : null),
    h("div", { class: "server-actions" },
      sv.on && src ? h("button", { class: "btn", type: "button", onclick: () => testSource(src.name, sv.name) }, "Test now") : null,
      sv.on && src && !editing ? h("button", { class: "btn", type: "button", onclick: () => { ui.editing = draftFor(src, sv.name); rerender(); } }, "Edit") : null));
}

export function serverList(view, onChange) {
  if (!view.servers.length) {
    return h("div", { class: "empty-block" },
      h("p", { class: "empty-title" }, "No Claude connectors found yet"),
      h("p", { class: "hint" }, "Homebase asks your claude CLI which MCP servers it can reach: claude.ai connectors (Slack, Gmail, Calendar, Jira…) and servers in Homebase's mcp.json."),
      h("button", { class: "btn btn-primary", type: "button", disabled: ui.scanning, onclick: () => scan(onChange) },
        ui.scanning ? "Looking…" : "Find my Claude connectors"));
  }
  // Signed-out and turned-off connectors fold into one list: most people have dozens.
  const off = view.servers.filter((sv) => OFF.has(sv.status) && !sv.on);
  const shown = view.servers.filter((sv) => !off.includes(sv));
  return h("div", {},
    shown.length ? h("ul", { class: "server-list" }, shown.map((sv) => serverRow(view, sv))) : null,
    off.length ? signInList(off) : null);
}

function signInList(off) {
  const signedOut = off.filter((sv) => sv.status === "needs-auth");
  const turnedOff = off.filter((sv) => sv.status !== "needs-auth");
  const counts = [signedOut.length ? `${signedOut.length} not signed in` : null,
    turnedOff.length ? `${turnedOff.length} turned off in Claude` : null].filter(Boolean).join(", ");
  const ordered = [...signedOut.filter((sv) => sv.suggested), ...signedOut.filter((sv) => !sv.suggested)];
  return h("details", { class: "signin-list", open: ui.signInOpen, ontoggle: (e) => { ui.signInOpen = e.currentTarget.open; } },
    h("summary", {}, `Show all: ${counts} (not counted)`),
    signedOut.length ? h("div", { class: "signin-body" },
      h("p", { class: "hint" }, "To read one, connect it in claude.ai, then Scan again. Suggested ones carry messages or work for you."),
      h("a", { class: "btn", href: SIGN_IN_URL, target: "_blank", rel: "noopener noreferrer" }, "Open claude.ai connectors"),
      h("ul", { class: "signin-chips" }, ordered.map((sv) =>
        h("li", { class: `chip${sv.suggested ? " chip-suggested" : ""}`, title: sv.suggested ? "Suggested" : null }, sv.label)))) : null,
    turnedOff.length ? h("p", { class: "hint signin-off" },
      `Turned off in Claude: ${turnedOff.map((sv) => sv.label).join(", ")}. Turn them back on in Claude's settings.`) : null);
}

export function hiddenNote(view) {
  if (!view.hidden.length) return null;
  const names = [...new Set(view.hidden.map((f) => f.name))].join(", ");
  return h("div", { class: "callout" },
    h("strong", {}, "Not listed: "), `${names}. They're in your own Claude settings, which Homebase doesn't load. `,
    h("a", { href: "#/setup" }, "Import them on Setup"), ".");
}
