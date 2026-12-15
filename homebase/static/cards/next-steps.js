// Suggested next steps, at the top of Home. Each row is an item whose judgment names a
// handoff (handoff.py) and a button that starts your own agent on it, in a session you
// watch. Nothing is sent, posted, or pushed from here: code changes stop before the push,
// and replies come back as drafts for you to send.

import { api } from "../api.js";
import { h, safeUrl, timeAgo } from "../dom.js";
import { icon } from "../icons.js";
import { activeItems, toast } from "../store.js";
import { openAgentDialog } from "../views/agent-dialog.js";
import { STATUS_LABEL } from "./agents.js";
import { sourceBadge } from "./card.js";

const ACTIONS = {
  address_review: { label: "Make changes", ask: "Make the changes?" },
  fix_ci: { label: "Fix the build", ask: "Fix the failing checks?" },
  review_pr: { label: "Start review", ask: "Have your agent prepare the review?" },
  investigate: { label: "Investigate", ask: "Investigate and draft a reply?" },
  draft_reply: { label: "Draft reply", ask: "Draft a reply?" },
};
const RANK = { p0: 0, p1: 1, p2: 2, p3: 3 };
const SHOWN = 5;
// What must survive live re-renders: busy rows, errors, an open folder question, drafts.
const ui = { busy: new Set(), errors: new Map(), folder: new Map(), drafts: new Map(), all: false };
const rerender = () => document.dispatchEvent(new CustomEvent("homebase:rerender"));

const subject = (i) => (i.title || "").replace(/^(Review requested|Changes requested|Checks failing):\s*/, "");

function sentence(i) {
  const who = i.author || "Someone";
  if (i.action === "address_review") return `${who} requested changes on your PR ${subject(i)}.`;
  if (i.action === "fix_ci") return `Checks are failing on your PR ${subject(i)}.`;
  if (i.action === "review_pr") return `${who} asked you to review ${subject(i)}.`;
  return i.summary || `${who}: ${i.title}`;
}

export function suggestions() {
  return activeItems().filter((i) => i.action && ACTIONS[i.action] && !i.action_dismissed_at)
    .sort((a, b) => (RANK[a.priority] ?? 4) - (RANK[b.priority] ?? 4) || b.received_at.localeCompare(a.received_at));
}

async function start(item, folder) {
  ui.busy.add(item.id);
  ui.errors.delete(item.id);
  rerender();
  try {
    const r = await api("POST", "/api/handoffs", { item_id: item.id, ...(folder ? { folder } : {}) });
    ui.folder.delete(item.id);
    openAgentDialog({ ...r.session, title: `${ACTIONS[item.action].label}: ${subject(item)}` });
  } catch (err) {
    if (err.status === 409) {
      ui.folder.set(item.id, { question: err.message, value: ui.folder.get(item.id)?.value || "" });
      setTimeout(() => document.querySelector(`[data-folder-for="${item.id}"]`)?.focus(), 0);
    } else ui.errors.set(item.id, err.message);
  }
  ui.busy.delete(item.id);
  rerender();
}

async function copy(text, what) {
  try {
    await navigator.clipboard.writeText(text);
    toast(`${what} copied.`, "info");
  } catch (err) {
    toast(`Couldn't copy: ${err.message}`, "bad");
  }
}

async function copyPrompt(item) {
  try {
    const r = await api("GET", `/api/items/${item.id}/handoff-brief`);
    await copy(r.text, "Prompt");
  } catch (err) {
    toast(err.message, "bad");
  }
}

async function loadDraft(hf) {
  try {
    ui.drafts.set(hf.id, (await api("GET", `/api/handoffs/${hf.id}/draft`)).text);
  } catch (err) {
    toast(err.message, "bad");
  }
  rerender();
}

const btn = (label, onclick, primary = false, disabled = false) =>
  h("button", { class: primary ? "btn btn-primary" : "btn", type: "button", disabled, onclick }, label);

function folderForm(item) {
  const f = ui.folder.get(item.id);
  return h("form", { class: "step-folder", onsubmit: (e) => { e.preventDefault(); if (f.value.trim()) start(item, f.value.trim()); } },
    h("label", { class: "hint", for: `folder-${item.id}` }, `${f.question} Homebase remembers it.`),
    h("div", { class: "step-folder-row" },
      h("input", { class: "input", id: `folder-${item.id}`, value: f.value, placeholder: "Folder, e.g. C:\\code\\web or ~/code/web",
        dataset: { folderFor: item.id }, oninput: (e) => { f.value = e.target.value; } }),
      h("button", { class: "btn btn-primary", type: "submit", disabled: ui.busy.has(item.id) }, "Start"),
      h("button", { class: "btn", type: "button", onclick: () => { ui.folder.delete(item.id); rerender(); } }, "Cancel")));
}

// The row's state: suggested, agent running, draft ready, or session ended.
function controls(state, item, hf) {
  const spec = ACTIONS[item.action];
  const agent = hf ? state.agents.find((a) => a.id === hf.session_id) : null;
  const done = () => api("POST", `/api/items/${item.id}/done`);
  if (hf?.draft_ready) {
    const url = safeUrl(item.url);
    const text = ui.drafts.get(hf.id);
    return {
      status: h("span", { class: "pill pill-ok" }, "Draft ready"),
      buttons: [
        btn("Copy draft", async () => { if (!ui.drafts.has(hf.id)) await loadDraft(hf); if (ui.drafts.has(hf.id)) copy(ui.drafts.get(hf.id), "Draft"); }, true),
        text == null ? btn("View draft", () => loadDraft(hf)) : btn("Hide draft", () => { ui.drafts.delete(hf.id); rerender(); }),
        url ? h("a", { class: "btn", href: url, target: "_blank", rel: "noopener noreferrer" }, "Open in app") : null,
        btn("Done", done),
      ],
      extra: text == null ? null : h("pre", { class: "step-draft" }, text),
    };
  }
  if (agent && agent.status !== "exited") {
    const waiting = agent.status === "awaiting_input";
    return {
      status: h("span", { class: `pill ${waiting ? "pill-warn" : "pill-ok"}` }, `Agent ${STATUS_LABEL[agent.status] || agent.status}`),
      buttons: [btn("Open session", () => openAgentDialog(agent), true)],
    };
  }
  if (hf) {
    return {
      status: h("span", { class: "pill pill-muted" }, "Session ended"),
      buttons: [btn("Start again", () => start(item), false, ui.busy.has(item.id)), btn("Done", done, true)],
    };
  }
  return {
    status: null,
    buttons: [
      btn(ui.busy.has(item.id) ? "Starting…" : spec.label, () => start(item), true, ui.busy.has(item.id)),
      btn("Copy prompt", () => copyPrompt(item)),
    ],
  };
}

function row(state, item) {
  const hf = state.handoffs.find((x) => x.item_id === item.id) || null; // newest first
  const c = controls(state, item, hf);
  const err = ui.errors.get(item.id);
  return h("li", { class: "step", dataset: { id: item.id } },
    h("span", { class: `pdot p-${item.priority || "none"}`, title: item.priority ? `Priority ${item.priority}` : "Not triaged" }),
    sourceBadge(item.source),
    h("div", { class: "step-main" },
      h("p", { class: "step-text" }, sentence(item), hf ? null : h("span", { class: "step-ask" }, ` ${ACTIONS[item.action].ask}`)),
      h("p", { class: "step-meta" }, c.status, h("span", {}, timeAgo(item.received_at))),
      err ? h("p", { class: "err", role: "alert" }, err) : null,
      ui.folder.has(item.id) ? folderForm(item) : null,
      c.extra || null),
    h("div", { class: "step-actions" }, c.buttons,
      hf ? null : h("button", { class: "btn icon-btn step-dismiss", type: "button", title: "Dismiss suggestion",
        "aria-label": `Dismiss suggestion: ${sentence(item)}`,
        onclick: () => api("POST", `/api/items/${item.id}/dismiss-action`) }, icon("close", { size: 14 }))));
}

export function render(state) {
  const all = suggestions();
  if (!all.length) {
    return state.setup?.needed ? null : h("section", { class: "next-steps next-steps-empty", "aria-label": "Suggested next steps" },
      h("p", { class: "hint" }, "No suggested next steps. When something your agent could pick up comes in (a review, failing checks, a question), it shows here."));
  }
  const shown = ui.all ? all : all.slice(0, SHOWN);
  return h("section", { class: "panel next-steps", "aria-labelledby": "next-steps-title" },
    h("header", { class: "next-steps-head" },
      h("div", {},
        h("h2", { id: "next-steps-title" }, "Suggested next steps", h("span", { class: "count" }, all.length)),
        h("p", { class: "hint" }, "Your own agent does each one in a session you can watch. It stops before pushing, and replies come back as drafts.")),
      all.length > SHOWN
        ? btn(ui.all ? "Show fewer" : `Show all ${all.length}`, () => { ui.all = !ui.all; rerender(); })
        : null),
    h("ul", { class: "steps" }, shown.map((i) => row(state, i))));
}
