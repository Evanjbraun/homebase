// Desktop notifications: only p0 items and agents waiting on you, and only if enabled
// in Settings and allowed by the browser. Nothing already present at load re-notifies.

let primed = false;
const seenItems = new Set();
const waitingAgents = new Set();

function allowed(state, key) {
  return state.settings["notify.enabled"] && state.settings[key] !== false
    && "Notification" in window && Notification.permission === "granted";
}

function show(title, body, hash) {
  const n = new Notification(title, { body, tag: hash });
  n.onclick = () => { window.focus(); location.hash = hash; n.close(); };
}

export function checkNotifications(state) {
  if (!state.ready) return;
  const p0 = [...state.items.values()].filter((i) => i.priority === "p0" && !i.done_at && !i.resolved_at);
  const waiting = state.agents.filter((a) => a.status === "awaiting_input");
  if (!primed) { // first snapshot: remember what's already there, notify only about new things
    p0.forEach((i) => seenItems.add(i.id));
    waiting.forEach((a) => waitingAgents.add(a.id));
    primed = true;
    return;
  }
  for (const i of p0) {
    if (seenItems.has(i.id)) continue;
    seenItems.add(i.id);
    if (allowed(state, "notify.p0")) show(`Urgent: ${i.author || i.source}`, i.summary || i.title, "#/inbox");
  }
  const now = new Set(waiting.map((a) => a.id));
  for (const a of waiting) {
    if (waitingAgents.has(a.id)) continue;
    if (allowed(state, "notify.agents")) show(`${a.project || "An agent"} is waiting on you`, a.title || a.last_prompt || "", `#/agents/${encodeURIComponent(a.id)}`);
  }
  waitingAgents.clear();
  now.forEach((id) => waitingAgents.add(id));
}

export async function requestPermission() {
  if (!("Notification" in window)) return "unsupported";
  return Notification.requestPermission();
}
