const endpoint = "/__mcm/revocations";
const validHash = /^[a-f0-9]{64}$/;
const privacy = {"Cache-Control": "private, no-store, max-age=0",
  "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"};
const encoder = new TextEncoder();
const notFoundBody = "<html>\r\n<head><title>404 Not Found</title></head>\r\n<body>\r\n<center><h1>404 Not Found</h1></center>\r\n<hr><center>nginx</center>\r\n</body>\r\n</html>\r\n";

function denied(method) {
  return new Response(method === "HEAD" ? null : notFoundBody, {status: 404, statusText: "Not Found",
    headers: {...privacy, "Content-Type": "text/html; charset=utf-8", "Content-Length": String(notFoundBody.length)}});
}
function list(env) {
  return env.REVOCATIONS.get(env.REVOCATIONS.idFromName("revocations"));
}

async function admin(request, env, check) {
  const sig = request.headers.get("X-MCM-Signature");
  if (!sig || !validHash.test(sig) || !env.REVOCATION_SECRET) return denied(request.method);
  // Bound streamed bodies as well as requests carrying Content-Length.
  const buffer = new Uint8Array(36 * 1024);
  let length = 0;
  if (!request.body) return denied(request.method);
  const reader = request.body.getReader();
  while (true) {
    const {done, value} = await reader.read();
    if (done) break;
    if (value.length > buffer.length - length) {
      await reader.cancel();
      return new Response(null, {status: 413, headers: privacy});
    }
    buffer.set(value, length);
    length += value.length;
  }
  const bytes = buffer.subarray(0, length);
  const key = await crypto.subtle.importKey("raw", encoder.encode(env.REVOCATION_SECRET),
    {name: "HMAC", hash: "SHA-256"}, false, ["verify"]);
  const signature = Uint8Array.from(sig.match(/../g), pair => parseInt(pair, 16));
  if (!await crypto.subtle.verify("HMAC", key, signature, bytes)) return denied(request.method);
  let data;
  try { data = JSON.parse(new TextDecoder().decode(bytes)); }
  catch { return new Response(null, {status: 400, headers: privacy}); }
  if (!Number.isSafeInteger(data?.ts) || Math.abs(Math.floor(Date.now() / 1000) - data.ts) > 300 ||
      !Array.isArray(data.hashes) || data.hashes.length < 1 || data.hashes.length > (check ? 1 : 500) ||
      data.hashes.some(h => typeof h !== "string" || !validHash.test(h))) {
    return new Response(null, {status: 400, headers: privacy});
  }
  return list(env).fetch(check ? "https://list/check" : "https://list/append",
    {method: "POST", body: JSON.stringify(data.hashes)});
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "POST" && !url.search && [endpoint, endpoint + "/check"].includes(url.pathname)) {
      try { return await admin(request, env, url.pathname.endsWith("/check")); }
      catch { return new Response(null, {status: 503, headers: privacy}); }
    }
    const match = /^\/s\/([0-9a-f]{64})\/profile\.yaml$/.exec(url.pathname);
    if (!match || url.search || !["GET", "HEAD"].includes(request.method)) return fetch(request);
    let timer;
    try {
      const hash = await crypto.subtle.digest("SHA-256", encoder.encode(match[1]));
      const hex = Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, "0")).join("");
      const lookup = async () => {
        const response = await list(env).fetch("https://list/check", {method: "POST", body: JSON.stringify([hex])});
        if (!response.ok) throw new Error("lookup");
        const result = await response.json();
        if (typeof result.revoked !== "boolean") throw new Error("lookup");
        return result.revoked;
      };
      const timeout = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error("timeout")), 1500); });
      if (await Promise.race([lookup(), timeout])) return denied(request.method);
    } catch {
      if (env.FAIL_MODE === "closed") return denied(request.method);
    } finally { clearTimeout(timer); }
    return fetch(request);
  }
};

export class RevocationList {
  constructor(ctx) {
    this.storage = ctx.storage;
    this.sql = ctx.storage.sql;
    this.sql.exec("CREATE TABLE IF NOT EXISTS revoked(hash TEXT PRIMARY KEY, revoked_at INTEGER NOT NULL)");
  }
  async fetch(request) {
    const hashes = await request.json();
    if (new URL(request.url).pathname === "/check") {
      const revoked = this.sql.exec("SELECT 1 FROM revoked WHERE hash=?", hashes[0]).toArray().length > 0;
      return Response.json({revoked}, {headers: privacy});
    }
    if (new URL(request.url).pathname !== "/append") return denied(request.method);
    return this.storage.transactionSync(() => {
      const [{total: before}] = this.sql.exec("SELECT COUNT(*) AS total FROM revoked").toArray();
      const ts = Math.floor(Date.now() / 1000);
      for (const hash of hashes) this.sql.exec("INSERT OR IGNORE INTO revoked VALUES (?,?)", hash, ts);
      const [{total}] = this.sql.exec("SELECT COUNT(*) AS total FROM revoked").toArray();
      return Response.json({accepted: hashes.length, added: total - before, total}, {headers: privacy});
    });
  }
}
