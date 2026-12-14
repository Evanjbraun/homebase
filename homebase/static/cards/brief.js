// Brief strip: latest AI digest, each bullet linked to its source items.

import { h, safeUrl, timeAgo } from "../dom.js";
import { lastRun } from "../store.js";
import { sourceBadge } from "./card.js";

function itemLink(item) {
  const url = safeUrl(item.url);
  const label = item.author || item.source;
  const attrs = { class: "ref", title: item.title };
  return url
    ? h("a", { ...attrs, href: url, target: "_blank", rel: "noopener noreferrer" }, sourceBadge(item.source), label)
    : h("span", attrs, sourceBadge(item.source), label);
}

export function renderBrief(state) {
  const d = state.digest;
  const run = lastRun("digest");
  let meta = d ? `updated ${timeAgo(d.created_at)}` : "";
  if (run && run.status !== "ok" && run.status !== "running") meta = `last run: ${run.status.replace(/_/g, " ")}`;
  const body = d
    ? h("ul", { class: "brief-list" }, d.bullets.map((b) =>
        h("li", {}, h("span", {}, b.text), " ",
          b.item_ids.map((id) => state.items.get(id)).filter(Boolean).map(itemLink))))
    : h("p", { class: "hint" }, state.settings["ai.kill_switch"]
        ? "AI is off (kill switch). Turn it on to generate the Brief."
        : "No digest yet. Run the Digest job, or wait for its next scheduled time.");
  return h("section", { class: "brief", "aria-labelledby": "brief-title" },
    h("details", { open: true },
      h("summary", {}, h("h2", { id: "brief-title" }, "Brief"), h("span", { class: "updated" }, meta)),
      body));
}
