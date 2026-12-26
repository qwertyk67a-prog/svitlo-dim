// GitHub App credentials are supplied only as an encrypted runtime secret.
// A new scoped installation token is issued once per scheduled invocation.
const text = new TextEncoder();
const algorithm = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" };

function base64url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
}

function concat(...parts) {
  const result = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let offset = 0;
  for (const part of parts) { result.set(part, offset); offset += part.length; }
  return result;
}

function der(tag, bytes) {
  let length = bytes.length;
  if (length < 128) return concat(Uint8Array.of(tag, length), bytes);
  const encoded = [];
  while (length) { encoded.unshift(length & 255); length = Math.floor(length / 256); }
  return concat(Uint8Array.of(tag, 128 + encoded.length, ...encoded), bytes);
}

function privateKeyBytes(pem) {
  if (typeof pem !== "string") throw new Error("GitHub App private key missing");
  const match = pem.trim().match(/^-----BEGIN (RSA PRIVATE KEY|PRIVATE KEY)-----\s*([A-Za-z0-9+/=\s]+)-----END \1-----$/);
  if (!match) throw new Error("GitHub App private key format invalid");
  const bytes = Uint8Array.from(atob(match[2].replace(/\s/g, "")), ch => ch.charCodeAt(0));
  if (match[1] === "PRIVATE KEY") return bytes;
  // GitHub supplies PKCS#1 PEM. Web Crypto requires a PKCS#8 wrapper.
  const rsaEncryption = Uint8Array.of(0x30,0x0d,0x06,0x09,0x2a,0x86,0x48,0x86,0xf7,0x0d,0x01,0x01,0x01,0x05,0x00);
  return der(0x30, concat(Uint8Array.of(0x02,0x01,0x00), rsaEncryption, der(0x04, bytes)));
}

function credentials(env) {
  let config;
  try { config = JSON.parse(env.GH_APP_CREDENTIALS); }
  catch { throw new Error("Invalid GH_APP_CREDENTIALS JSON"); }
  const id = value => typeof value === "string" && /^[1-9]\d*$/.test(value) && Number.isSafeInteger(Number(value));
  if (!config || !id(config.appId) || !id(config.installationId) || !id(config.repositoryId) ||
      typeof config.repository !== "string" || !/^[\w.-]+\/[\w.-]+$/.test(config.repository) ||
      config.repository.toLowerCase() !== String(env.TARGET_REPOSITORY || "").toLowerCase()) {
    throw new Error("GitHub App credentials do not match target repository");
  }
  return config;
}

async function jwt(config, nowMs) {
  try {
    const key = await crypto.subtle.importKey("pkcs8", privateKeyBytes(config.privateKey), algorithm, false, ["sign"]);
    const seconds = Math.floor(nowMs / 1000);
    const input = base64url(text.encode(JSON.stringify({ alg: "RS256", typ: "JWT" }))) + "." +
      base64url(text.encode(JSON.stringify({ iat: seconds - 60, exp: seconds + 540, iss: config.appId })));
    const signature = await crypto.subtle.sign(algorithm, key, text.encode(input));
    return input + "." + base64url(new Uint8Array(signature));
  } catch { throw new Error("GitHub App JWT signing failed"); }
}

export async function githubAuthorization(env, fetchFn = fetch, nowMs = Date.now()) {
  if (env.GH_APP_CREDENTIALS === undefined) {
    return { token: env.GH_WORKFLOW_TOKEN, mode: "legacy PAT" };
  }
  const config = credentials(env);
  const assertion = await jwt(config, nowMs);
  let response;
  try {
    response = await fetchFn("https://api.github.com/app/installations/" + config.installationId + "/access_tokens", {
      method: "POST",
      // Older Workers compatibility dates do not support redirect: "error".
      // Never follow a redirect with a signed assertion; only HTTP 201 is accepted.
      redirect: "manual",
      signal: AbortSignal.timeout(15000),
      headers: {
        Authorization: "Bearer " + assertion,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "svitlo-cron-dispatcher",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ repository_ids: [Number(config.repositoryId)], permissions: { actions: "write" } }),
    });
  } catch { throw new Error("GitHub App token request failed"); }
  if (response.status !== 201) throw new Error("GitHub App token request failed: HTTP " + response.status);
  let result;
  try { result = await response.json(); }
  catch { throw new Error("GitHub App token response invalid"); }
  if (typeof result?.token !== "string" || !result.token || result.permissions?.actions !== "write" ||
      !(Date.parse(result.expires_at) > nowMs + 60000)) {
    throw new Error("GitHub App token response invalid or insufficient permission");
  }
  return { token: result.token, mode: "GitHub App" };
}
