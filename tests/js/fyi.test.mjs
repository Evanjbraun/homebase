// Home leaves quiet FYIs to the Brief (static/store.js). Run by tests/test_frontend.py via node.
import { homeItems, state } from "../../homebase/static/store.js";

const item = (id, extra) => [id, { id, kind: "dm", source: "agent:slack", ...extra }];
state.items = new Map([
  item(1, { category: "fyi" }),                                  // quiet: Brief only
  item(2, { category: "fyi", needs_reply: true }),               // someone waits on them
  item(3, { category: "fyi", action: "investigate" }),           // a next step
  item(4, { category: "fyi", pinned: true }),                    // they pinned it
  item(5, { category: "request" }),
  item(6, { category: "fyi", done_at: "2026-12-16T00:00:00Z" }), // done: not counted
  item(7, { category: "fyi", source: "github" }),                // filtered out by `where`
]);
const { items, fyis } = homeItems(["dm"], (i) => i.source !== "github");
const ids = items.map((i) => i.id).join(",");
if (ids !== "2,3,4,5" || fyis !== 1) {
  console.error(`FAIL items=${ids} fyis=${fyis}`);
  process.exit(1);
}
console.log("ok");
