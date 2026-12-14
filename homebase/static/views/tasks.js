// Tasks: suggested, open, and recently closed, plus a quick-add form.

import { api } from "../api.js";
import { emptyState } from "../cards/card.js";
import { taskRow } from "../cards/actions.js";
import { h, mount } from "../dom.js";
import { tasksByStatus } from "../store.js";

function section(title, tasks, empty) {
  return h("section", { class: "panel section" },
    h("h2", { class: "section-head" }, title, h("span", { class: "count" }, tasks.length)),
    tasks.length ? h("ul", { class: "items" }, tasks.map(taskRow)) : emptyState(empty));
}

export function render(root) {
  const title = h("input", { type: "text", name: "title", required: true, maxlength: "200",
    placeholder: "Add a task…", "aria-label": "Task title", class: "input grow" });
  const due = h("input", { type: "date", name: "due", "aria-label": "Due date", class: "input" });
  const form = h("form", { class: "add-task", onsubmit: async (e) => {
    e.preventDefault();
    if (!title.value.trim()) return;
    await api("POST", "/api/tasks", { title: title.value.trim(), due: due.value || null });
    form.reset();
  } }, title, due, h("button", { class: "btn btn-primary", type: "submit" }, "Add"));

  const byDue = (a, b) => (a.due || "9999").localeCompare(b.due || "9999");
  mount(root, 
    h("div", { class: "topbar" }, h("h1", {}, "Tasks")),
    form,
    section("Suggested by AI", tasksByStatus("suggested"), "No suggestions waiting."),
    section("Open", tasksByStatus("open").sort(byDue), "Nothing open."),
    section("Closed in the last 7 days", tasksByStatus("done", "dismissed"), "Nothing closed recently."));
}
