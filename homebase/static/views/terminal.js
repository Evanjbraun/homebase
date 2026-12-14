// Real terminal output and explicit user input over the existing PTY WebSocket.
import { h } from "../dom.js";
import { api } from "../api.js";
import { state, subscribe } from "../store.js";
import { send } from "../ws.js";
import { promptInput } from "./terminal-input.js";
import { icon } from "../icons.js";

const handles = new Map();
const drafts = new Map(); // Drafts survive closing the popup and switching sessions.
let loading = null;

function draftFor(id) {
  if (!drafts.has(id)) drafts.set(id, { text: "", pending: null, notice: "" });
  return drafts.get(id);
}

function loadXterm() {
  if (window.Terminal && window.FitAddon) return Promise.resolve();
  if (loading) return loading;
  const css = document.createElement("link");
  css.rel = "stylesheet";
  css.href = "/static/vendor/xterm/xterm.css";
  document.head.append(css);
  const script = (src) => new Promise((resolve, reject) => {
    const el = document.createElement("script");
    el.src = src;
    el.onload = resolve;
    el.onerror = () => { el.remove(); reject(new Error(`failed to load ${src}`)); };
    document.head.append(el);
  });
  loading = script("/static/vendor/xterm/xterm.js")
    .then(() => script("/static/vendor/xterm/addon-fit.js"))
    .catch((err) => { loading = null; throw err; });
  return loading;
}

function theme() {
  const css = getComputedStyle(document.documentElement);
  const v = (name) => css.getPropertyValue(name).trim();
  return { background: v("--term-bg"), foreground: v("--term-fg"), cursor: v("--term-fg"),
    selectionBackground: v("--accent") + "55" };
}

function updateComposer(handle) {
  const draft = draftFor(handle.id);
  const online = state.connection === "connected";
  handle.input.disabled = handle.ended;
  handle.submit.disabled = !online || !handle.attached || handle.ended || !!draft.pending || !draft.text.trim();
  handle.status.textContent = handle.ended ? "Session ended. You can still copy its output or your draft."
    : !online ? (draft.notice || "Disconnected. Your draft is kept; input will not be resent automatically.")
    : draft.pending ? "Sending to terminal…"
    : !handle.attached ? (draft.notice || "Connecting to terminal…")
    : draft.notice || (handle.external ? "Enter sends this message to the original terminal and presses Enter."
      : "Enter sends · Shift+Enter adds a line. Use the terminal above for approvals and other keys.");
}

function attach(handle) {
  if (handle.external) { handle.attached = true; updateComposer(handle); return; }
  handle.attached = false;
  send({ type: "term.attach", id: handle.id });
  updateComposer(handle);
}

function submitPrompt(handle) {
  const draft = draftFor(handle.id);
  if (handle.submit.disabled) return;
  try {
    const data = handle.external ? draft.text : promptInput(draft.text, handle.term.modes.bracketedPasteMode);
    const request_id = crypto.randomUUID();
    if (!send({ type: handle.external ? "term.prompt" : "term.input", id: handle.id, data, request_id })) {
      throw new Error("Connection lost. Your prompt has not been sent.");
    }
    draft.pending = { id: request_id, text: draft.text };
    draft.notice = "";
  } catch (err) { draft.notice = err.message; }
  updateComposer(handle);
}

function create(id, agent = null) {
  const draft = draftFor(id);
  const external = !!agent;
  const host = h(external ? "pre" : "div", { class: `term-host${external ? " terminal-native-screen" : ""}`,
    "aria-label": external ? "Original terminal screen" : "Live agent terminal", tabindex: external ? "0" : null });
  if (external) host.textContent = "Connecting to the original terminal…";
  const input = h(external ? "input" : "textarea", { class: "input terminal-prompt", rows: external ? null : "3",
    type: external ? "text" : null, maxlength: external ? "8192" : null, spellcheck: "false",
    "aria-label": "Prompt for this agent", placeholder: external ? "Message to the original terminal…" : "Send a prompt to this agent…" });
  input.value = draft.text;
  const submit = h("button", { class: "btn btn-primary terminal-send", type: "submit", disabled: true },
    "Send", icon("arrow-up", { size: 15 }));
  const status = h("p", { class: "terminal-input-status", role: "status", "aria-live": "polite" });
  const handle = { id, host, input, submit, status, term: null, fit: null, observer: null,
    attached: false, ended: false, focusWhenReady: false, external, agent, poll: null, abort: null };
  input.addEventListener("input", () => {
    draft.text = input.value;
    draft.notice = "";
    updateComposer(handle);
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      if (!e.repeat) submitPrompt(handle);
    }
  });
  const form = h("form", { class: "terminal-composer", onsubmit: (e) => {
    e.preventDefault(); submitPrompt(handle);
  } }, h("label", { class: "terminal-prompt-label" }, "Prompt", input),
  h("div", { class: "terminal-composer-footer" }, status,
    h("button", { class: "btn", type: "button", onclick: async () => {
      if (!external) { focusTerminal(id); return; }
      try {
        const result = await api("POST", `/api/agents/${encodeURIComponent(id)}/focus`);
        if (!result.ok) { draft.notice = result.message; updateComposer(handle); }
      } catch (err) { draft.notice = err.message; updateComposer(handle); }
    } }, external ? "Show original terminal" : "Use terminal keys"), submit));
  handle.el = h("div", { class: "terminal-session" }, host, form);
  handles.set(id, handle);
  updateComposer(handle);
  if (external) { pollScreen(handle); return handle; }
  loadXterm().then(() => {
    if (handles.get(id) !== handle) return; // Closed while the scripts were loading.
    const term = new window.Terminal({ cursorBlink: true,
      fontFamily: "ui-monospace, Cascadia Mono, Consolas, Menlo, monospace",
      fontSize: 13, scrollback: 5000, theme: theme(), allowProposedApi: false });
    const fit = new window.FitAddon.FitAddon();
    handle.term = term;
    handle.fit = fit;
    term.loadAddon(fit);
    term.open(host);
    term.onData((data) => {
      if (!handle.ended && !send({ type: "term.input", id, data })) {
        draft.notice = "Disconnected. That key was not sent.";
        updateComposer(handle);
      }
    });
    term.onResize(({ cols, rows }) => send({ type: "term.resize", id, cols, rows }));
    handle.observer = new ResizeObserver(() => { if (host.isConnected) fit.fit(); });
    handle.observer.observe(host);
    attach(handle);
    requestAnimationFrame(() => { if (host.isConnected) fit.fit(); });
  }).catch((err) => {
    if (handles.get(id) !== handle) return;
    host.textContent = `Terminal failed to load: ${err.message}. Close and reopen it to retry.`;
    draft.notice = "Terminal unavailable. Your draft is kept.";
    updateComposer(handle);
  });
  return handle;
}

export function terminalElement(id) { return (handles.get(id) || create(id)).el; }
export function externalTerminalElement(agent) { return (handles.get(agent.id) || create(agent.id, agent)).el; }
export function focusTerminal(id) { handles.get(id)?.term?.focus(); }

async function pollScreen(handle) {
  if (handles.get(handle.id) !== handle) return;
  handle.abort = new AbortController();
  try {
    if (!document.hidden) {
      const response = await fetch(`/api/agents/${encodeURIComponent(handle.id)}/screen`, {
        cache: "no-store", signal: handle.abort.signal,
      });
      const screen = await response.json();
      if (!response.ok) throw new Error(screen.detail || "Could not read the original terminal.");
      if (handles.get(handle.id) !== handle) return;
      handle.attached = true;
      const selection = window.getSelection();
      const selecting = selection && !selection.isCollapsed && handle.host.contains(selection.anchorNode);
      if (!selecting && handle.host.textContent !== screen.text) {
        const top = handle.host.scrollTop;
        const follow = top + handle.host.clientHeight >= handle.host.scrollHeight - 24;
        handle.host.textContent = screen.text || "The terminal screen is empty.";
        handle.host.scrollTop = follow ? handle.host.scrollHeight : top;
      }
      if (handle.screenError) { handle.screenError = false; draftFor(handle.id).notice = ""; }
      if (handle.focusWhenReady && handle.el.isConnected) {
        handle.focusWhenReady = false;
        handle.input.focus();
      }
    }
  } catch (err) {
    if (err.name === "AbortError" || handles.get(handle.id) !== handle) return;
    handle.attached = false;
    handle.screenError = true;
    draftFor(handle.id).notice = err.message;
  }
  if (handles.get(handle.id) !== handle) return;
  updateComposer(handle);
  handle.poll = setTimeout(() => pollScreen(handle), 1000);
}

export function focusComposer(id) {
  const handle = handles.get(id);
  if (!handle) return;
  if (handle.attached && !handle.ended) handle.input.focus();
  else handle.focusWhenReady = true;
}

export function onTerminalMessage(msg) {
  const handle = handles.get(msg.id);
  const draft = drafts.get(msg.id);
  if (draft?.pending && draft.pending.id === msg.request_id) {
    if (msg.type === "term.input_ack") {
      if (draft.text === draft.pending.text) draft.text = "";
      draft.pending = null;
      draft.notice = "Sent to terminal."; // Receipt, not a claim that the agent executed it.
    } else if (msg.type === "term.error") {
      draft.pending = null;
      draft.notice = `Could not send: ${msg.message}. Your draft is kept.`;
    }
    if (handle) handle.input.value = draft.text;
  }
  if (!handle) return;
  if (handle.external) { updateComposer(handle); return; }
  if (!handle.term) return;
  if (msg.type === "term.snapshot") {
    handle.attached = true;
    handle.ended = !!msg.ended;
    handle.term.reset();
    handle.term.write(msg.data);
    if (msg.ended) handle.term.write("\r\n\x1b[2m[session ended]\x1b[0m\r\n");
    if (handle.focusWhenReady && !handle.ended && handle.el.isConnected) {
      handle.focusWhenReady = false;
      if (!handle.host.contains(document.activeElement)) handle.input.focus();
    }
  } else if (msg.type === "term.output") {
    handle.term.write(msg.data);
  } else if (msg.type === "term.exit") {
    handle.ended = true;
    handle.term.write("\r\n\x1b[2m[session ended]\x1b[0m\r\n");
  } else if (msg.type === "term.error" && !msg.request_id) {
    handle.attached = false;
    draft.notice = msg.message;
  }
  updateComposer(handle);
}

export function reattachAll() {
  for (const handle of handles.values()) if ((handle.term || handle.external) && handle.el.isConnected) attach(handle);
}

// Release only the browser view. The agent's process and its server buffer keep running.
export function detachTerminal(id) {
  const handle = handles.get(id);
  if (!handle) return;
  if (!handle.external) send({ type: "term.detach", id });
  clearTimeout(handle.poll);
  handle.abort?.abort();
  handle.observer?.disconnect();
  handle.term?.dispose();
  handles.delete(id);
}

document.addEventListener("homebase:theme-changed", () => {
  for (const handle of handles.values()) if (handle.term) handle.term.options.theme = theme();
});

export function detachExcept(keepId) {
  for (const id of handles.keys()) if (id !== keepId) detachTerminal(id);
}

let lastConnection = state.connection;
subscribe(() => {
  if (lastConnection === state.connection) return;
  lastConnection = state.connection;
  if (state.connection !== "connected") {
    for (const draft of drafts.values()) if (draft.pending) {
      draft.pending = null;
      draft.notice = "Connection interrupted. Your prompt may have been sent. Check the terminal before sending again.";
    }
    for (const handle of handles.values()) handle.attached = false;
  }
  for (const handle of handles.values()) updateComposer(handle);
});
