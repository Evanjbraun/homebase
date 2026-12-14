// Tiny DOM builder. Strings become text nodes, never HTML: item content is untrusted.

export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else el.setAttribute(k, v === true ? "" : String(v));
  }
  append(el, children);
  return el;
}

// Append children like h() does: skips null/false, flattens arrays. Use this instead of
// native el.append(), which would render a null as the text "null".
export function mount(el, ...children) {
  append(el, children);
  return el;
}

function append(el, children) {
  for (const c of children) {
    if (c == null || c === false) continue;
    if (Array.isArray(c)) append(el, c);
    else el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
}

export function timeAgo(iso, now = Date.now()) {
  if (!iso) return "never";
  const diff = Math.round((now - new Date(iso).getTime()) / 1000);
  const future = diff < 0;
  const s = Math.abs(diff);
  const out =
    s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m` :
    s < 86400 ? `${Math.floor(s / 3600)}h` : `${Math.floor(s / 86400)}d`;
  return future ? `in ${out}` : `${out} ago`;
}

export function clockTime(iso) {
  return new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

// Only allow schemes we expect for deep links; everything else is dropped.
const SAFE_SCHEMES = ["https:", "http:", "slack:", "msteams:", "ms-outlook:", "mailto:"];
export function safeUrl(url) {
  if (!url) return null;
  try {
    const u = new URL(url);
    return SAFE_SCHEMES.includes(u.protocol) ? u.href : null;
  } catch {
    return null;
  }
}

// A form's status line: plain text, or an error.
export function setStatus(el, text, bad = false) {
  el.className = bad ? "err" : "form-status";
  el.textContent = text;
}
