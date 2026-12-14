// Hash router: #/home, #/inbox?source=slack, #/agents/<id>.

export function parseHash(hash = location.hash) {
  const raw = hash.replace(/^#\/?/, "") || "home";
  const [path, query = ""] = raw.split("?");
  const [view, ...rest] = path.split("/");
  return { view: view || "home", params: rest, query: new URLSearchParams(query) };
}

export function startRouter(onRoute) {
  const fire = () => onRoute(parseHash());
  window.addEventListener("hashchange", fire);
  fire();
}
