// Settings: AI provider, limits, hours, redaction, and per-connector AI permission.

import { api } from "../api.js";
import { h, mount } from "../dom.js";
import { requestPermission } from "../notify.js";

const CARD_NAMES = {
  brief: "Brief", dms: "Direct Messages", email: "Email", actions: "Action Items", announcements: "Company Announcements", news: "News",
  next_up: "Next Up", code: "Code Review & CI", agents: "Agents", spend: "Spend",
};

function layoutSection(state) {
  let order = [...state.settings["cards.order"]];
  const hidden = new Set(state.settings["cards.hidden"]);
  for (const id of Object.keys(CARD_NAMES)) if (!order.includes(id)) order.push(id);
  const height = h("input", { class: "input", type: "number", min: "160", max: "2000", step: "20",
    value: String(state.settings["cards.max_height_px"]), "aria-label": "Card max height in pixels" });
  const list = h("ol", { class: "layout-list" });
  const status = h("span", { class: "form-status", role: "status" });
  const draw = () => list.replaceChildren(...order.map((id, i) => h("li", {},
    h("span", { class: "name" }, CARD_NAMES[id]),
    h("label", { class: "field check" }, h("input", { type: "checkbox", checked: !hidden.has(id),
      onchange: (e) => { if (e.target.checked) hidden.delete(id); else hidden.add(id); } }), " show"),
    h("button", { class: "btn icon-btn", type: "button", "aria-label": `Move ${CARD_NAMES[id]} up`, disabled: i === 0,
      onclick: () => { [order[i - 1], order[i]] = [order[i], order[i - 1]]; draw(); } }, "↑"),
    h("button", { class: "btn icon-btn", type: "button", "aria-label": `Move ${CARD_NAMES[id]} down`, disabled: i === order.length - 1,
      onclick: () => { [order[i + 1], order[i]] = [order[i], order[i + 1]]; draw(); } }, "↓"))));
  draw();
  const save = h("button", { class: "btn btn-primary", type: "button", onclick: async () => {
    try {
      await api("PUT", "/api/settings", { "cards.order": order, "cards.hidden": [...hidden], "cards.max_height_px": Number(height.value) });
      status.textContent = "Saved.";
    } catch (err) { status.textContent = `Not saved: ${err.message}`; }
  } }, "Save layout");
  return h("section", { class: "panel form" }, h("h2", { class: "section-head" }, "Home layout"), list,
    h("label", { class: "field" }, h("span", { class: "field-label" }, "Card max height (px)"), height),
    h("div", { class: "form-actions" }, save, status));
}

function notifySection(state) {
  const s = state.settings;
  const perm = "Notification" in window ? Notification.permission : "unsupported";
  const status = h("span", { class: "form-status", role: "status" }, perm === "denied" ? "Blocked in this browser's site settings." : "");
  const set = (key) => (e) => api("PUT", "/api/settings", { [key]: e.target.checked });
  return h("section", { class: "panel form" }, h("h2", { class: "section-head" }, "Desktop notifications"),
    h("p", { class: "hint" }, "Only for urgent (p0) items and agents waiting on you."),
    perm !== "granted" && perm !== "unsupported"
      ? h("button", { class: "btn", type: "button", onclick: async () => { status.textContent = `Browser permission: ${await requestPermission()}`; } }, "Allow notifications in this browser")
      : null,
    h("label", { class: "field check" }, h("input", { type: "checkbox", checked: !!s["notify.enabled"], onchange: set("notify.enabled") }), " Enabled"),
    h("label", { class: "field check" }, h("input", { type: "checkbox", checked: s["notify.p0"] !== false, onchange: set("notify.p0") }), " Urgent (p0) items"),
    h("label", { class: "field check" }, h("input", { type: "checkbox", checked: s["notify.agents"] !== false, onchange: set("notify.agents") }), " Agents waiting on you"),
    status);
}

function field(label, input, hint) {
  return h("label", { class: "field" }, h("span", { class: "field-label" }, label), input,
    hint ? h("span", { class: "hint" }, hint) : null);
}

// AI permission is per connector; items carry their product source.
const SOURCE_TO_CONNECTOR = { outlook: "msgraph", teams: "msgraph" };

function aiConnectorIds(state) {
  const ids = new Set(state.connectors.map((c) => c.id).filter((id) => id !== "demo"));
  for (const it of state.items.values()) ids.add(SOURCE_TO_CONNECTOR[it.source] || it.source);
  return [...ids].sort();
}

export function render(root, state) {
  const s = state.settings;
  const aiIds = aiConnectorIds(state);
  const num = (key, min = 0) => h("input", { class: "input", type: "number", min: String(min), name: key, value: String(s[key]) });
  const text = (key, placeholder = "") => h("input", { class: "input", type: "text", name: key, value: s[key] || "", placeholder });
  const check = (key) => h("input", { type: "checkbox", name: key, checked: !!s[key] });

  const provider = h("select", { class: "input", name: "ai.default_provider" },
    state.providers.map((p) => h("option", { value: p, selected: s["ai.default_provider"] === p }, p)));
  const redact = h("textarea", { class: "input", name: "ai.redact_patterns", rows: "3" },
    (s["ai.redact_patterns"] || []).join("\n"));
  const status = h("p", { class: "form-status", role: "status", "aria-live": "polite" });

  const form = h("form", { class: "panel form", onsubmit: async (e) => {
    e.preventDefault();
    const fd = new FormData(form);
    const body = {
      "ai.default_provider": fd.get("ai.default_provider"),
      "ai.max_runs_per_hour": Number(fd.get("ai.max_runs_per_hour")),
      "ai.max_runs_per_day": Number(fd.get("ai.max_runs_per_day")),
      "ai.max_concurrent": Number(fd.get("ai.max_concurrent")),
      "ai.timeout_s": Number(fd.get("ai.timeout_s")),
      "triage.batch_size": Number(fd.get("triage.batch_size")),
      "hours.working": fd.get("hours.working").trim(),
      "hours.quiet": fd.get("hours.quiet").trim(),
      "hours.timezone": fd.get("hours.timezone").trim(),
      "hours.working_only": fd.get("hours.working_only") === "on",
      "ai.redact_patterns": fd.get("ai.redact_patterns").split("\n").map((x) => x.trim()).filter(Boolean),
    };
    for (const id of aiIds) body[`connectors.${id}.ai_allowed`] = fd.get(`connectors.${id}.ai_allowed`) === "on";
    try {
      await api("PUT", "/api/settings", body);
      status.textContent = "Saved.";
    } catch (err) {
      status.textContent = `Not saved: ${err.message}`;
    }
  } },
    h("h2", { class: "section-head" }, "AI provider"),
    field("Default provider", provider, "Jobs use this unless the Jobs page sets one. CLIs run as you, on your subscription."),
    h("h2", { class: "section-head" }, "Limits"),
    h("div", { class: "grid-2" },
      field("Max AI runs per hour", num("ai.max_runs_per_hour")),
      field("Max AI runs per day", num("ai.max_runs_per_day")),
      field("Max concurrent AI runs", num("ai.max_concurrent", 1)),
      field("Run timeout (seconds)", num("ai.timeout_s", 10)),
      field("Triage batch size", num("triage.batch_size", 1), "Items per model call.")),
    h("h2", { class: "section-head" }, "Hours"),
    h("div", { class: "grid-2" },
      field("Working hours", text("hours.working", "08:00-18:00")),
      field("Quiet hours", text("hours.quiet", "18:00-08:00"), "Sync continues; scheduled AI pauses. Blank = none."),
      field("Time zone", text("hours.timezone", "e.g. America/New_York"), "Blank = this computer's zone."),
      h("label", { class: "field check" }, check("hours.working_only"), " Only run AI during working hours")),
    h("h2", { class: "section-head" }, "Privacy"),
    field("Redaction patterns (one regex per line)", redact, "Applied to item text before any model call."),
    aiIds.length
      ? h("fieldset", { class: "fieldset" }, h("legend", {}, "Send content to AI from:"),
          aiIds.map((id) => h("label", { class: "field check" },
            h("input", { type: "checkbox", name: `connectors.${id}.ai_allowed`, checked: s[`connectors.${id}.ai_allowed`] !== false }),
            ` ${id}`)))
      : null,
    h("div", { class: "form-actions" }, h("button", { class: "btn btn-primary", type: "submit" }, "Save"), status));

  mount(root, h("div", { class: "topbar" }, h("h1", {}, "Settings")), form, layoutSection(state), notifySection(state));
}

// Re-rendering would wipe unsaved edits; the app only re-renders this view on navigation.
export const staticView = true;
