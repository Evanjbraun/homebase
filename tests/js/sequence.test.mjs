// Client sequencing rules (static/ws.js). Run by tests/test_frontend.py via node.
import { sequenceDecision } from "../../homebase/static/ws.js";

const live = { lastSeq: 5, awaitingSnapshot: false };
const waiting = { lastSeq: 5, awaitingSnapshot: true };
const cases = [
  [live, { type: "x", seq: 6 }, "apply"],
  [live, { type: "x", seq: 5 }, "ignore"],       // duplicate
  [live, { type: "x", seq: 9 }, "resync"],       // gap -> request snapshot
  [live, { type: "snapshot", seq: 9 }, "apply"],
  [live, { type: "term.output" }, "apply"],      // unsequenced per-client message
  [waiting, { type: "x", seq: 6 }, "ignore"],    // ignore increments until snapshot
  [waiting, { type: "term.output" }, "apply"],   // terminal output still flows
];
for (const [state, msg, want] of cases) {
  const got = sequenceDecision(state, msg);
  if (got !== want) {
    console.error(`FAIL ${JSON.stringify(msg)} awaiting=${state.awaitingSnapshot}: ${got} != ${want}`);
    process.exit(1);
  }
}
console.log(`ok ${cases.length}`);
