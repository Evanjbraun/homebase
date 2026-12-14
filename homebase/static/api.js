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
  if (!res.ok) throw new Error(`${method} ${path}: ${res.status}`);
  return res.json();
}
