// Keyboard shortcuts. Ignored while typing in a field or a terminal.
//   j / k   next / previous row          e  done        s  snooze
//   t       make task
//   / or Ctrl+K  search                  g h  home       g a  agents
//   g i  inbox   g t  tasks              ?  this help

import { api } from "./api.js";
import { h } from "./dom.js";
import { state } from "./store.js";

const HELP = [
  ["j / k", "Next / previous item"], ["e", "Mark done"], ["s", "Snooze"], ["t", "Make task"],
  ["/ or Ctrl+K", "Search"],
  ["g h", "Go home"], ["g a", "Go to agents"], ["g i", "Go to inbox"], ["g t", "Go to tasks"], ["?", "Show this help"],
];

let pendingG = 0;

function typing(e) {
  const t = e.target;
  return t instanceof HTMLElement && (t.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName)
    || t.closest(".xterm") !== null);
}

function rows() {
  return [...document.querySelectorAll("#main .item[data-id], #main .item[data-task]")];
}

function current() {
  return document.activeElement?.closest?.(".item[data-id], .item[data-task]") || null;
}

function move(delta) {
  const list = rows();
  if (!list.length) return;
  const i = list.indexOf(current());
  const next = list[Math.max(0, Math.min(list.length - 1, i < 0 ? 0 : i + delta))];
  next.focus();
  next.scrollIntoView({ block: "nearest" });
}

function itemFor(row) {
  return row?.dataset.id ? state.items.get(Number(row.dataset.id)) : null;
}

function showHelp() {
  if (document.querySelector(".kbd-help")) return;
  const box = h("div", { class: "kbd-help", role: "dialog", "aria-label": "Keyboard shortcuts" },
    h("h2", {}, "Keyboard shortcuts"),
    h("dl", {}, HELP.map(([k, d]) => [h("dt", {}, h("kbd", {}, k)), h("dd", {}, d)])),
    h("button", { class: "btn", type: "button", onclick: () => box.remove() }, "Close"));
  document.body.append(box);
  box.querySelector("button").focus();
  box.addEventListener("keydown", (e) => { if (e.key === "Escape") box.remove(); });
}

export function focusSearch() {
  const box = document.querySelector("#topbar input.search");
  box?.focus();
  box?.select();
}

export function installKeys() {
  document.addEventListener("keydown", (e) => {
    if (document.querySelector("dialog[open]")) return;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); focusSearch(); return; }
    if (e.ctrlKey || e.metaKey || e.altKey || typing(e)) return;
    const now = Date.now();
    if (pendingG && now - pendingG < 1200) {
      const dest = { h: "home", a: "agents", i: "inbox", t: "tasks" }[e.key];
      pendingG = 0;
      if (dest) { e.preventDefault(); location.hash = `#/${dest}`; }
      return;
    }
    const row = current();
    const item = itemFor(row);
    switch (e.key) {
      case "j": e.preventDefault(); move(1); break;
      case "k": e.preventDefault(); move(-1); break;
      case "g": pendingG = now; break;
      case "/": e.preventDefault(); focusSearch(); break;
      case "?": e.preventDefault(); showHelp(); break;
      case "e": if (item) { e.preventDefault(); move(1); api("POST", `/api/items/${item.id}/done`); } break;
      case "t": if (item) { e.preventDefault(); api("POST", `/api/items/${item.id}/task`); } break;
      case "s": {
        const menu = row?.querySelector("details.snooze");
        if (menu) { e.preventDefault(); menu.open = true; menu.querySelector(".menu button")?.focus(); }
        break;
      }
      default:
    }
  });
}
