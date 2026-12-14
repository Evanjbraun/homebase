// News: new posts from applied-AI labs and blogs, kept by a cheap AI filter that checks
// them against your interests. Opening a post dims its row and clears its "New" mark.

import { api } from "../api.js";
import { h, safeUrl, timeAgo } from "../dom.js";
import { toast } from "../store.js";
import { cardShell, emptyState } from "./card.js";

export const id = "news";

const WAIT_REASON = {
  skipped_kill_switch: "AI is off",
  skipped_quiet_hours: "AI quiet hours",
  skipped_outside_working_hours: "outside working hours",
  skipped_hourly_limit: "hourly AI limit reached",
  skipped_daily_limit: "daily AI limit reached",
  skipped_budget: "AI budget used up",
};

let sourcesOpen = false; // survives live re-renders

function rerender() {
  document.dispatchEvent(new CustomEvent("homebase:rerender"));
}

async function markOpened(item) {
  if (item.opened_at) return;
  item.opened_at = new Date().toISOString(); // dim the row now; the server confirms
  rerender();
  try {
    await api("POST", `/api/news/${item.id}/open`);
  } catch (err) {
    toast(`Couldn't save that you opened it: ${err.message}`, "warn");
  }
}

async function checkNow(enable = false) {
  try {
    if (enable) await api("PATCH", "/api/jobs/news", { enabled: true });
    await api("POST", "/api/jobs/news/run");
  } catch (err) {
    toast(`News: ${err.message}`, "bad");
  }
}

function row(item, topics) {
  const url = safeUrl(item.url);
  const read = !!item.opened_at;
  const open = (e) => {
    if (e.type === "auxclick" && e.button !== 1) return; // middle-click opens too
    markOpened(item);
  };
  return h("li", { class: `item news-row${read ? " news-read" : ""}` },
    read
      ? h("span", { class: "news-new news-new-gone", "aria-hidden": "true" })
      : h("span", { class: "news-new", title: "You haven't opened this yet" }, "New"),
    h("div", { class: "item-main" },
      h("div", { class: "item-top" },
        h("span", { class: "author" }, item.source),
        item.topic ? h("span", { class: "news-topic" }, topics[item.topic] || item.topic) : null,
        h("span", { class: "age", title: item.published_at || "" }, timeAgo(item.published_at || item.found_at))),
      url
        ? h("a", { class: "item-title news-link", href: url, target: "_blank", rel: "noopener noreferrer",
            "aria-label": read ? item.title : `New: ${item.title}`, onclick: open, onauxclick: open }, item.title)
        : h("div", { class: "item-title" }, item.title)));
}

function sourcesList(n) {
  const failing = n.sources.filter((s) => s.error).length;
  return h("details", { class: "news-sources", open: sourcesOpen,
    ontoggle: (e) => { sourcesOpen = e.currentTarget.open; } },
    h("summary", {}, `${n.sources.length} sources${failing ? ` · ${failing} failing` : ""}`),
    h("ul", {}, n.sources.map((s) => {
      const url = safeUrl(s.url);
      return h("li", { class: s.error ? "bad" : null, title: s.error || (s.last_ok_at ? `OK ${timeAgo(s.last_ok_at)}` : "not checked yet") },
        url ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, s.name) : s.name,
        s.error ? `: ${s.error}` : "");
    })));
}

function footer(n, job) {
  const reason = WAIT_REASON[job.last_status];
  return h("div", { class: "news-foot" },
    n.pending
      ? h("p", { class: "hint" }, `${n.pending} new post${n.pending === 1 ? "" : "s"} waiting for the AI filter`,
          reason ? ` (${reason})` : "", ".")
      : null,
    n.problems.map((p) => h("p", { class: "hint bad" }, p)),
    h("div", { class: "news-foot-row" },
      h("button", { class: "btn", type: "button", disabled: job.running, onclick: () => checkNow() },
        job.running ? "Checking…" : "Check now"),
      sourcesList(n)));
}

export function render(state) {
  const n = state.news;
  const job = state.jobs.find((j) => j.id === "news");
  if (!n || !job) return cardShell({ id, title: "News", count: null, updated: "", body: emptyState("News isn't available.") });

  if (!job.enabled) {
    return cardShell({ id, title: "News", count: null, updated: "off",
      body: h("div", { class: "empty" },
        h("p", {}, "News is off."),
        h("p", { class: "hint" }, `Checks ${n.sources.length} AI labs and blogs a few times a day. A cheap AI call keeps `
          + "posts about agents, evals, guardrails, and coding agents. Only links and titles are stored."),
        h("button", { class: "btn btn-primary", type: "button", onclick: (e) => { e.currentTarget.disabled = true; checkNow(true); } },
          "Turn on and check now")) });
  }

  const failing = n.sources.filter((s) => s.error).length;
  let updated = job.running ? "checking…" : n.last_checked_at ? `checked ${timeAgo(n.last_checked_at)}` : "not checked yet";
  if (failing) updated += ` · ${failing} failing`;
  const unread = n.items.filter((i) => !i.opened_at).length;
  let list;
  if (n.items.length) list = h("ul", { class: "items" }, n.items.map((i) => row(i, n.topics)));
  else if (n.pending) list = emptyState("Nothing to show until the AI filter runs.");
  else if (n.last_checked_at) list = emptyState("No new posts that match your interests.", "Looks back 7 days.");
  else list = emptyState("Not checked yet.", job.next_run_at ? `Next check ${timeAgo(job.next_run_at)}.` : null);
  return cardShell({ id, title: "News", count: unread, updated, body: [list, footer(n, job)] });
}
