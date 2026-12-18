// Badge library feedback inbox. Visitors POST /feedback; the Mac mini reads GET /feedback and deletes with POST /ack
// (both need the Bearer secret READ_TOKEN). Entries expire after 30 days. Max 30 posts per IP per day.
const KINDS = ["unclear", "wrong", "other"];
const CORS = { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "POST, OPTIONS", "Access-Control-Allow-Headers": "Content-Type" };
const json = (o, status = 200, extra = {}) => new Response(JSON.stringify(o), { status, headers: { "Content-Type": "application/json", ...extra } });
const str = (v, n) => String(v ?? "").trim().slice(0, n);

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (req.method === "OPTIONS") return new Response(null, { headers: CORS });
    if (url.pathname === "/feedback" && req.method === "POST") {
      let b;
      try { b = await req.json(); } catch { return json({ error: "bad request" }, 400, CORS); }
      const kind = str(b.kind, 10), id = str(b.id, 12);
      if (!KINDS.includes(kind) || !/^[0-9a-f]{12}$/.test(id)) return json({ error: "bad request" }, 400, CORS);
      const note = str(b.note, 600);
      if (kind === "other" && !note) return json({ error: "Please write what's wrong" }, 400, CORS);
      const ip = req.headers.get("CF-Connecting-IP") || "?";
      const day = new Date().toISOString().slice(0, 10);
      const rk = `rl:${ip}:${day}`;
      const n = +(await env.FB.get(rk)) || 0;
      if (n >= 30) return json({ error: "Thanks, that's plenty for today" }, 429, CORS);
      await env.FB.put(rk, String(n + 1), { expirationTtl: 172800 });
      const entry = { id, kind, note, make: str(b.make, 80), model: str(b.model, 120), page: str(b.page, 40),
                      at: new Date().toISOString(), ip };
      await env.FB.put(`fb:${Date.now()}:${crypto.randomUUID().slice(0, 8)}`, JSON.stringify(entry), { expirationTtl: 2592000 });
      return json({ ok: true }, 200, CORS);
    }
    const authed = env.READ_TOKEN && req.headers.get("Authorization") === `Bearer ${env.READ_TOKEN}`;
    if (url.pathname === "/feedback" && req.method === "GET") {
      if (!authed) return json({ error: "no" }, 401);
      const list = await env.FB.list({ prefix: "fb:", limit: 200 });
      const items = [];
      for (const k of list.keys) { const v = await env.FB.get(k.name); if (v) items.push({ key: k.name, ...JSON.parse(v) }); }
      return json({ items });
    }
    if (url.pathname === "/ack" && req.method === "POST") {
      if (!authed) return json({ error: "no" }, 401);
      const { keys = [] } = await req.json();
      for (const k of keys.slice(0, 200)) if (String(k).startsWith("fb:")) await env.FB.delete(k);
      return json({ ok: true, deleted: Math.min(keys.length, 200) });
    }
    return json({ error: "not found" }, 404);
  },
};
