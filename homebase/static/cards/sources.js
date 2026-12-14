// Which connectors feed a card, and an honest "last updated" label for it.

import { timeAgo } from "../dom.js";

// Sources the agent collector reads (agent:<name>) count for a card when they may produce
// any of the card's item kinds.
export function withCollector(connectors, ids, kinds) {
  const agent = connectors.filter((c) => c.collector && (c.collector.kinds || []).some((k) => kinds.includes(k)));
  return [...ids, ...agent.map((c) => c.id)];
}

export const connectorName = (cid) => cid.startsWith("agent:") ? `${cid.slice(6)} (agent)` : cid;

export function enabledConnectors(connectors, ids) {
  return connectors.filter((c) => c.enabled && (!ids || ids.includes(c.id)));
}

export function syncLabel(connectors, ids) {
  const live = enabledConnectors(connectors, ids);
  if (!live.length) return "no sources connected";
  const bad = live.filter((c) => c.health !== "ok");
  if (bad.length) return `${connectorName(bad[0].id)}: ${bad[0].health.replace(/_/g, " ")}`;
  const last = live.map((c) => c.last_sync_at).filter(Boolean).sort().pop();
  return last ? `synced ${timeAgo(last)}` : "not synced yet";
}
