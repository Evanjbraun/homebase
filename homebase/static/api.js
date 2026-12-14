// REST helper. Mutating calls carry the per-launch session token.

export const token = document.querySelector('meta[name="homebase-token"]').content;

export async function api(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: {
      "X-Homebase-Token": token,
      ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new Error(await errorText(res, `${method} ${path}: ${res.status}`));
  return res.json();
}

// The server's own explanation (FastAPI `detail`), else the status line.
async function errorText(res, fallback) {
  try {
    const body = await res.json();
    const d = body.detail ?? body.error;
    if (Array.isArray(d)) return d.map((x) => `${(x.loc || []).slice(1).join(".")}: ${x.msg}`).join("; ");
    if (d) return String(d);
  } catch { /* not JSON */ }
  return fallback;
}
