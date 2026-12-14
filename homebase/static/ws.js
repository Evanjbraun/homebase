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

export function connect({ token, onSnapshot, onEvent, onStatus, onOpen }) {
  const state = { lastSeq: 0, awaitingSnapshot: true };
  let backoff = 500;

  function open() {
    const url = `ws://${location.host}/ws?token=${encodeURIComponent(token)}`;
    socket = new WebSocket(url);
    state.awaitingSnapshot = true;
    socket.onopen = () => { backoff = 500; onStatus("connected"); onOpen?.(); };
    socket.onclose = () => {
      onStatus("disconnected");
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
