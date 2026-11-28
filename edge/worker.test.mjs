import test from "node:test";
import {execFileSync} from "node:child_process";
import assert from "node:assert/strict";
import {createHash, createHmac} from "node:crypto";
import {DatabaseSync} from "node:sqlite";
import worker, {RevocationList} from "./worker.js";

const secret = "local-test-key-".repeat(3);
const origin = "https://fixture.invalid";
const token = "a".repeat(64);
const hash = createHash("sha256").update(token).digest("hex");
const subscription = origin + "/s/" + token + "/profile.yaml";
const endpoint = origin + "/__mcm/revocations";

function environment() {
  const db = new DatabaseSync(":memory:");
  const sql = {exec(query, ...bindings) {
    const stmt = db.prepare(query);
    if (query.startsWith("SELECT")) return {toArray: () => stmt.all(...bindings)};
    return {rowsWritten: stmt.run(...bindings).changes};
  }};
  const object = new RevocationList({storage: {sql, transactionSync: fn => fn()}});
  return {REVOCATION_SECRET: secret, REVOCATIONS: {idFromName: name => name, get: () => ({
    fetch: (url, init) => object.fetch(new Request(url, init))
  })}};
}
function signed(hashes, path = endpoint, ts = Math.floor(Date.now() / 1000), key = secret) {
  const body = JSON.stringify({ts, hashes});
  return new Request(path, {method: "POST", body, headers: {"X-MCM-Signature": createHmac("sha256", key).update(body).digest("hex")}});
}

test("rolled-back origin still serves the file, edge denies it after acknowledged append", async t => {
  const env = environment();
  const originFetch = t.mock.method(globalThis, "fetch", async req => new Response(req.url === subscription ? "yaml" : null,
    {status: req.url === subscription ? 200 : 404}));
  assert.equal(await (await worker.fetch(new Request(subscription), env)).text(), "yaml");
  for (const added of [1, 0]) {
    assert.deepEqual(await (await worker.fetch(signed([hash]), env)).json(), {added, accepted: 1, total: 1});
  }
  const check = await worker.fetch(signed([hash], endpoint + "/check"), env);
  assert.deepEqual(await check.json(), {revoked: true});
  for (const method of ["GET", "HEAD"]) {
    const response = await worker.fetch(new Request(subscription, {method}), env);
    assert.equal(response.status, 404);
    assert.equal(response.headers.get("content-type"), "text/html; charset=utf-8");
    assert.equal(response.headers.get("cache-control"), "private, no-store, max-age=0");
    assert.equal(response.headers.get("referrer-policy"), "no-referrer");
    assert.equal(response.headers.get("x-content-type-options"), "nosniff");
    if (method === "HEAD") assert.equal(await response.text(), "");
  }
  assert.equal(originFetch.mock.callCount(), 1);
  assert.equal((await worker.fetch(new Request(endpoint), env)).status, 404);
});

test("revoked GET and HEAD match an ordinary Nginx 404", {skip: !process.env.MCM_TEST_NGINX_URL}, async () => {
  const env = environment();
  assert.equal((await worker.fetch(signed([hash]), env)).status, 200);
  const missing = process.env.MCM_TEST_NGINX_URL + "/s/" + "b".repeat(64) + "/profile.yaml";
  for (const method of ["GET", "HEAD"]) {
    for (const agent of ["subscription-client", "Mozilla/5.0 Chrome/132.0.0.0 Safari/537.36"]) {
      const options = {method, headers: {"User-Agent": agent}};
      const ordinary = await worker.fetch(new Request(missing, options), env);
      const denied = await worker.fetch(new Request(subscription, options), env);
      assert.equal(ordinary.status, 404);
      assert.equal(denied.status, ordinary.status);
      assert.equal(denied.statusText, ordinary.statusText);
      for (const name of ["content-type", "content-length", "cache-control", "referrer-policy", "x-content-type-options"]) {
        assert.equal(denied.headers.get(name), ordinary.headers.get(name), name);
      }
      assert.deepEqual(await denied.arrayBuffer(), await ordinary.arrayBuffer());
    }
  }
});

test("invalid signatures, timestamps, hashes and oversized batches do not mutate the list", async () => {
  const env = environment();
  for (const request of [signed([hash], endpoint, 0), signed(["invalid"]), signed(Array(501).fill(hash)),
    signed([hash], endpoint, Math.floor(Date.now()/1000), "different key")]) {
    assert.ok((await worker.fetch(request, env)).status >= 400);
  }
  assert.equal((await (await worker.fetch(signed([hash], endpoint + "/check"), env)).json()).revoked, false);
});

test("lookup errors and timeout follow FAIL_MODE", async t => {
  t.mock.method(globalThis, "fetch", async () => new Response("origin"));
  const env = environment();
  for (const fetch of [async () => {throw new Error("offline");}, () => new Promise(() => {})]) {
    env.REVOCATIONS.get = () => ({fetch});
    assert.equal(await (await worker.fetch(new Request(subscription), env)).text(), "origin");
    assert.equal((await worker.fetch(new Request(subscription), {...env, FAIL_MODE: "closed"})).status, 404);
  }
});


test("Python management client and Worker share the raw HMAC message", async () => {
  const script = `import json, sys
from types import SimpleNamespace
from unittest.mock import patch, Mock
from app.edge import signed_request
with patch("app.edge.httpx.post", return_value=Mock()) as post:
    signed_request(SimpleNamespace(edge_revocation_url=sys.argv[1], edge_revocation_secret=sys.argv[2]), [sys.argv[3]])
    args = post.call_args.kwargs
    print(json.dumps(dict(body=args["content"].decode(), headers=args["headers"])))
`;
  const options = JSON.parse(execFileSync("python3", ["-c", script, endpoint, secret, hash], {encoding: "utf8"}));
  const result = await worker.fetch(new Request(endpoint, {method: "POST", ...options}), environment());
  assert.deepEqual(await result.json(), {added: 1, accepted: 1, total: 1});
});
