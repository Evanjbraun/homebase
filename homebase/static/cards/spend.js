// Spend: today's tokens and API-equivalent cost, 14-day sparkline, budget, top consumer.

import { fmtTokens, fmtUsd, sparkline } from "../charts.js";
import { h } from "../dom.js";
import { cardShell, emptyState } from "./card.js";

export const id = "spend";
const COST_NOTE = "API-equivalent cost: what this usage would cost at API list prices. An estimate of value, not a bill.";

export function budgetBar(b) {
  if (!b) return null;
  const pct = Math.min(100, b.pct);
  const limit = b.tokens_limit ? `${fmtTokens(b.tokens_used)} / ${fmtTokens(b.tokens_limit)} tokens` : `${fmtUsd(b.usd_used)} / ${fmtUsd(b.usd_limit)}`;
  const cls = b.pct >= 100 ? "over" : b.pct >= 80 ? "warn" : "";
  const fill = h("span", { class: "fill" });
  fill.style.width = `${pct}%`; // CSSOM, allowed under the strict CSP (no inline style attrs)
  return h("div", { class: "budget" },
    h("div", { class: "budget-top" }, h("span", {}, `Budget · ${b.scope} / ${b.period}`), h("span", {}, `${b.pct}%`)),
    h("div", { class: `bar ${cls}`, role: "progressbar", "aria-valuenow": String(Math.round(b.pct)), "aria-valuemin": "0", "aria-valuemax": "100",
      "aria-label": `Budget ${b.scope} ${b.period}: ${b.pct}% used` }, fill),
    h("div", { class: "hint" }, limit, b.exceeded ? (b.on_exceed === "pause" ? " · Homebase jobs paused" : " · over budget") : ""));
}

export function render(state) {
  const s = state.spend;
  if (!s) return cardShell({ id, title: "Spend", count: null, updated: "", body: emptyState("No usage data yet.") });
  const est = s.pct_estimated > 20;
  const body = s.runs || s.series.some((d) => d.tokens)
    ? h("div", { class: "spend" },
        h("div", { class: "spend-row" },
          h("div", {},
            h("div", { class: "big" }, fmtTokens(s.tokens), h("span", { class: "unit" }, " tokens today"),
              est ? h("span", { class: "est-badge", title: `${s.pct_estimated}% of today's tokens are estimated from character counts` }, "est.") : null),
            h("div", { class: "cost", title: COST_NOTE }, fmtUsd(s.cost), h("span", { class: "unit" }, " API-equivalent"),
              s.pct_unpriced > 0 ? h("span", { class: "hint", title: "Models missing from pricing.toml show tokens only" }, ` · ${s.pct_unpriced}% unpriced`) : null)),
          sparkline(s.series.map((d) => d.tokens), { title: "Tokens, last 14 days",
            desc: s.series.map((d) => `${d.date}: ${d.tokens}`).join(", ") })),
        budgetBar(s.budget),
        s.top ? h("p", { class: "hint" }, "Top today: ", h("strong", {}, s.top.label), ` · ${fmtTokens(s.top.tokens)}`) : null,
        h("a", { href: "#/analytics", class: "more" }, "Open analytics →"))
    : emptyState("No AI usage recorded yet.", COST_NOTE);
  return cardShell({ id, title: "Spend", count: null, updated: "live", body });
}
