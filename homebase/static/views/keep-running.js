// "Keep it running": the login service, shown on Setup and Settings.

import { api } from "../api.js";
import { h, setStatus } from "../dom.js";

// svc: GET /api/service ({ run_mode, installed }); fetch it once per page visit.
export function keepRunning(svc) {
  const out = h("span", { class: "form-status", role: "status" });
  if (svc && (svc.installed || svc.run_mode === "service")) {
    setStatus(out, svc.run_mode === "service"
      ? "Running as the login service: it starts when you log in and survives closed terminals."
      : "Installed: it starts at login, and takes over when this terminal closes.");
    return h("div", { class: "form-actions" }, h("span", { class: "pill pill-ok" }, "Installed"), out);
  }
  const btn = h("button", { class: "btn btn-primary", type: "button", onclick: async () => {
    btn.disabled = true;
    try {
      const r = await api("POST", "/api/service/install");
      btn.replaceWith(h("span", { class: "pill pill-ok" }, "Installed"));
      setStatus(out, r.takes_over_when_terminal_closes
        ? "Installed: it starts at login, and takes over when this terminal closes."
        : "Installed: it starts at login.");
    } catch (err) { setStatus(out, err.message, true); btn.disabled = false; }
  } }, "Install login service");
  return h("div", {},
    h("p", { class: "hint" }, "Started from a terminal, Homebase stops when that terminal closes. The login service runs it in the background instead: per user, no admin rights."),
    h("div", { class: "form-actions" }, btn, out),
    h("p", { class: "hint" }, "Or in a terminal: ", h("code", {}, "homebase service install"), " (remove it with ", h("code", {}, "homebase service uninstall"), ")."));
}
