// Client state: hydrated from snapshots, patched by events. Views subscribe.

const listeners = new Set();
const MAX_RUNS = 100;

export const state = {
  ready: false,
  connection: "connecting",
  demo: false,
  version: "",
  cards: { order: [], max_height_px: 420 },
  connectors: [],
  items: new Map(),
  tasks: new Map(),
  digest: null,
  jobs: [],
  runs: [],
  settings: {},
  providers: [],
  agents: [],
  handoffs: [],
  agentsError: null,
  agentsEnabled: true,
  spend: null,
  analytics: null,
  news: null,
  setup: { needed: false, config_error: null },
  runMode: "terminal",
  toasts: [],
};

export function subscribe(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

function emit() {
  for (const fn of listeners) fn(state);
}

export function applySnapshot(p) {
  Object.assign(state, {
    ready: true,
    demo: p.demo,
    version: p.version,
    cards: p.cards,
    connectors: p.connectors,
    items: new Map(p.items.map((i) => [i.id, i])),
    tasks: new Map(p.tasks.map((t) => [t.id, t])),
    digest: p.digest,
    jobs: p.jobs,
    runs: p.runs,
    settings: p.settings,
    providers: p.providers,
    agents: p.agents || [],
    handoffs: p.handoffs || [],
    agentsError: p.agents_error,
    agentsEnabled: p.agents_enabled !== false,
    spend: p.spend,
    analytics: p.analytics,
    news: p.news || null,
    setup: p.setup || { needed: false, config_error: null },
    runMode: p.run_mode || "terminal",
  });
  emit();
}

function mergeRuns(runs) {
  const byId = new Map(state.runs.map((r) => [r.id, r]));
  for (const r of runs) byId.set(r.id, r);
  state.runs = [...byId.values()].sort((a, b) => b.id - a.id).slice(0, MAX_RUNS);
}

export function applyEvent(msg) {
  const p = msg.payload;
  switch (msg.type) {
    case "items.upserted":
      for (const it of p) state.items.set(it.id, it);
      break;
    case "tasks.upserted":
      for (const t of p) state.tasks.set(t.id, t);
      break;
    case "connectors.updated":
      state.connectors = p;
      break;
    case "digest.created":
      state.digest = p;
      break;
    case "jobs.updated":
      state.jobs = p.jobs;
      mergeRuns(p.runs);
      break;
    case "settings.updated":
      state.settings = p;
      state.cards = { order: p["cards.order"], hidden: p["cards.hidden"], max_height_px: p["cards.max_height_px"] };
      break;
    case "news.updated":
      state.news = p;
      break;
    case "setup.updated":
      state.setup = p;
      break;
    case "agents.updated":
      state.agents = p;
      break;
    case "handoffs.updated":
      state.handoffs = p;
      break;
    case "spend.updated":
      state.spend = p;
      document.dispatchEvent(new CustomEvent("homebase:spend"));
      break;
    case "budget.alert":
      toast(`Budget ${p.scope} / ${p.period} reached ${p.threshold}%`
        + (p.threshold >= 100 && p.on_exceed === "pause" ? ". Homebase jobs in scope are paused." : "."),
        p.threshold >= 100 ? "bad" : "warn");
      return;
    default:
      return;
  }
  emit();
}

export function setConnection(status) {
  state.connection = status;
  emit();
}

// Items that belong on screen: not done, not currently snoozed.
export function activeItems(kinds) {
  const now = Date.now();
  return [...state.items.values()]
    .filter((i) => !i.done_at && !i.resolved_at)
    .filter((i) => !i.snoozed_until || new Date(i.snoozed_until).getTime() <= now)
    .filter((i) => !kinds || kinds.includes(i.kind));
}

// An FYI that needs nothing (no reply, no next step, not pinned) is summed up in the
// Brief instead of taking a row on Home. The Inbox still lists it.
export const quietFyi = (i) => i.category === "fyi" && !i.needs_reply && !i.action && !i.pinned;

// A Home card's active items (of `kinds`, matching `where`), minus quiet FYIs.
// Returns { items, fyis }, where fyis counts the ones left out.
export function homeItems(kinds, where = () => true) {
  const all = activeItems(kinds).filter(where);
  const items = all.filter((i) => !quietFyi(i));
  return { items, fyis: all.length - items.length };
}

export const fyiNote = (n) => n ? `${n} FYI${n === 1 ? "" : "s"} that need nothing from you ${n === 1 ? "is" : "are"} in the Brief.` : null;

export function tasksByStatus(...statuses) {
  return [...state.tasks.values()].filter((t) => statuses.includes(t.status));
}

export function lastRun(jobId) {
  return state.runs.find((r) => r.job_id === jobId) || null;
}

export function agentsWaiting() {
  return state.agents.filter((a) => a.status === "awaiting_input");
}

// Toasts: transient notices (budget alerts, ...). Rendered by app.js.
export function toast(text, kind = "info") {
  const t = { id: Date.now() + Math.random(), text, kind };
  state.toasts = [...state.toasts, t];
  emit();
  setTimeout(() => { state.toasts = state.toasts.filter((x) => x.id !== t.id); emit(); }, 8000);
}
