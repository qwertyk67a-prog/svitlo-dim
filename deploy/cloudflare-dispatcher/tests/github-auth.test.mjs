import test from "node:test";
import assert from "node:assert/strict";
import { generateKeyPairSync, verify } from "node:crypto";
import { githubAuthorization } from "../src/github-auth.js";
import worker from "../src/index.js";

const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
const now = 1798300000000;
const config = { appId: "123", installationId: "456", repositoryId: "789", repository: "owner/repo",
  privateKey: privateKey.export({ type: "pkcs1", format: "pem" }) };
const environment = (overrides = {}) => ({ TARGET_REPOSITORY: "owner/repo", GH_WORKFLOW_TOKEN: "old-pat",
  GH_APP_CREDENTIALS: JSON.stringify({ ...config, ...overrides }) });
const tokenReply = (when = now) => Response.json({ token: "fake-installation-token", permissions: { actions: "write" },
  expires_at: new Date(when + 3600000).toISOString() }, { status: 201 });

test("signs a valid RS256 JWT, limits repository and actions, accepts installation token", async () => {
  const result = await githubAuthorization(environment(), async (url, options) => {
    assert.equal(url, "https://api.github.com/app/installations/456/access_tokens");
    assert.equal(options.method, "POST");
    assert.equal(options.redirect, "manual");
    assert.deepEqual(JSON.parse(options.body), { repository_ids: [789], permissions: { actions: "write" } });
    const [header, payload, signature] = options.headers.Authorization.slice(7).split(".");
    assert.equal(JSON.parse(Buffer.from(header, "base64url")).alg, "RS256");
    assert.deepEqual(JSON.parse(Buffer.from(payload, "base64url")), { iat: now / 1000 - 60, exp: now / 1000 + 540, iss: "123" });
    assert.ok(verify("RSA-SHA256", Buffer.from(header + "." + payload), publicKey, Buffer.from(signature, "base64url")));
    return tokenReply();
  }, now);
  assert.deepEqual(result, { token: "fake-installation-token", mode: "GitHub App" });
});

test("accepts PKCS8 keys and uses a fresh token per invocation", async () => {
  let n = 0;
  const env = environment({ privateKey: privateKey.export({ type: "pkcs8", format: "pem" }) });
  const fetchFn = async () => Response.json({ token: "token-" + ++n, permissions: { actions: "write" },
    expires_at: new Date(now + 3600000).toISOString() }, { status: 201 });
  assert.equal((await githubAuthorization(env, fetchFn, now)).token, "token-1");
  assert.equal((await githubAuthorization(env, fetchFn, now)).token, "token-2");
});

test("uses PAT only while App secret is absent", async () => {
  assert.deepEqual(await githubAuthorization({ GH_WORKFLOW_TOKEN: "old-pat" }), { token: "old-pat", mode: "legacy PAT" });
  await assert.rejects(githubAuthorization({ ...environment(), GH_APP_CREDENTIALS: "" }), /Invalid GH_APP_CREDENTIALS/);
});

test("rejects mismatched repo and invalid key before network access", async () => {
  const fetchFn = () => assert.fail("unexpected request");
  await assert.rejects(githubAuthorization(environment({ repository: "other/repo" }), fetchFn, now), /do not match/);
  await assert.rejects(githubAuthorization(environment({ privateKey: "not a key" }), fetchFn, now), /signing failed/);
});

test("does not follow redirects with the GitHub App assertion", async () => {
  let calls = 0;
  const fetchFn = async (_url, options) => {
    calls++;
    assert.equal(options.redirect, "manual");
    return new Response(null, { status: 302, headers: { Location: "https://example.invalid/" } });
  };
  await assert.rejects(githubAuthorization(environment(), fetchFn, now), /HTTP 302/);
  assert.equal(calls, 1);
});

test("rejects token denial, expired token, or missing write permission without logging response", async () => {
  await assert.rejects(githubAuthorization(environment(), async () => new Response("secret", { status: 401 }), now), /HTTP 401/);
  for (const result of [{ token: "fake", permissions: { actions: "read" }, expires_at: new Date(now+3600000).toISOString() },
    { token: "fake", permissions: { actions: "write" }, expires_at: new Date(now).toISOString() }]) {
    await assert.rejects(githubAuthorization(environment(), async () => Response.json(result, { status: 201 }), now), /invalid or insufficient/);
  }
});

test("scheduled dispatch uses minted token instead of PAT; issuance rejection does not dispatch", async () => {
  const original = globalThis.fetch;
  const env = { ...environment(), ENABLED: "true", WATCHDOG_ENABLED: "false" };
  try {
    let dispatches = 0;
    globalThis.fetch = async (url, options) => {
      if (url.includes("/access_tokens")) return tokenReply(Date.now());
      assert.ok(url.endsWith("/dispatches"));
      assert.equal(options.headers.Authorization, "Bearer fake-installation-token");
      dispatches++;
      return new Response(null, { status: 204 });
    };
    await worker.scheduled({}, env, {});
    assert.equal(dispatches, 1);
    globalThis.fetch = async url => {
      assert.ok(url.includes("/access_tokens"));
      return new Response(null, { status: 401 });
    };
    await assert.rejects(worker.scheduled({}, env, {}), /HTTP 401/);
  } finally { globalThis.fetch = original; }
});

test("one installation token authenticates all controllers and dispatch heartbeat", async () => {
  const original = globalThis.fetch;
  const env = { ...environment(), ENABLED: "true", WATCHDOG_ENABLED: "true",
    WATCHDOG_TELEGRAM_BOT_TOKEN: "fake", WATCHDOG_TELEGRAM_CHAT_ID: "123",
    WATCHDOG_KV: { get: async () => null, put: async () => {}, delete: async () => {} } };
  try {
    let issuances = 0, reads = 0, dispatches = 0;
    globalThis.fetch = async (url, options) => {
      if (url.includes("/access_tokens")) { issuances++; return tokenReply(Date.now()); }
      assert.equal(options.headers.Authorization, "Bearer fake-installation-token");
      if (url.endsWith("/dispatches")) {
        assert.deepEqual(JSON.parse(options.body), {ref:"main",inputs:{controller:"ok"}});
        dispatches++; return new Response(null, { status: 204 });
      }
      reads++;
      if (url.endsWith("/jobs")) return Response.json({jobs:[{steps:[{name:"Schedule pin confirmed",conclusion:"success"},{name:"Official sources assessed",conclusion:"success"}]}]});
      const recent = new Date(Date.now() - 1000).toISOString();
      return Response.json({workflow_runs:[{id:1,status:"completed",head_branch:"main",event:"workflow_dispatch",conclusion:"success",created_at:recent,updated_at:recent}]});
    };
    await worker.scheduled({}, env, {});
    assert.equal(issuances, 1);
    assert.ok(reads >= 3);
    assert.equal(dispatches, 1);
  } finally { globalThis.fetch = original; }
});
