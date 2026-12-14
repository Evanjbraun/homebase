// One WebSocket, sequenced events, snapshot recovery on gaps.

// Pure sequencing decision, exported for testing.
// Returns "apply" | "ignore" | "resync".
export function sequenceDecision(state, msg) {
  if (msg.type === "snapshot") return "apply";
  if (typeof msg.seq !== "number") return "apply"; // per-client, unsequenced (terminal I/O)
  if (state.awaitingSnapshot) return "ignore";
  if (msg.seq <= state.lastSeq) return "ignore"; // duplicate / stale
  if (msg.seq === state.lastSeq + 1) return "apply";
  return "resync";
}

let socket = null;

// Return whether the live socket accepted the message. Never queue/replay terminal input.
export function send(msg) {
  if (!socket || socket.readyState !== WebSocket.OPEN) return false;
  try {
    socket.send(JSON.stringify(msg));
    return true;
  } catch { return false; }
}

// The server is up but refused this page's session token: it restarted (for example the
// login service took over from a terminal), so load the page again to get the new token.
// At most once a minute, so a real problem can't turn into a reload loop.
async function reloadIfRestarted() {
  try {
    const r = await fetch("/api/health", { cache: "no-store" });
    const last = Number(sessionStorage.getItem("homebase.reloadedAt") || 0);
    if (r.ok && Date.now() - last > 60000) {
      sessionStorage.setItem("homebase.reloadedAt", String(Date.now()));
      location.reload();
    }
  } catch { /* still down: keep retrying */ }
}

export function connect({ token, onSnapshot, onEvent, onStatus, onOpen }) {
  const state = { lastSeq: 0, awaitingSnapshot: true };
  let backoff = 500;

  function open() {
    const url = `ws://${location.host}/ws?token=${encodeURIComponent(token)}`;
    socket = new WebSocket(url);
    state.awaitingSnapshot = true;
    let opened = false;
    socket.onopen = () => { opened = true; backoff = 500; onStatus("connected"); onOpen?.(); };
    socket.onclose = () => {
      onStatus("disconnected");
      if (!opened) reloadIfRestarted();
      setTimeout(open, backoff);
      backoff = Math.min(backoff * 2, 15000);
    };
    socket.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      const decision = sequenceDecision(state, msg);
      if (decision === "resync") {
        state.awaitingSnapshot = true;
        socket.send(JSON.stringify({ type: "snapshot.request" }));
        return;
      }
      if (decision === "ignore") return;
      if (typeof msg.seq === "number") state.lastSeq = msg.seq;
      if (msg.type === "snapshot") {
        state.awaitingSnapshot = false;
        onSnapshot(msg.payload);
      } else {
        onEvent(msg);
      }
    };
  }

  open();
  return { state };
}
