/**
 * Optional five-minute trigger for an existing GitHub workflow.
 * Contains no address, provider URL, Telegram token or chat ID.
 * This Worker exposes no HTTP request handler.
 */
import { checkExternalHealth, checkPinHealth, checkSources } from "./watchdog.js";
import { githubAuthorization } from "./github-auth.js";

async function dispatchGitHub(env, heartbeat, mode) {
    if (env.ENABLED !== "true") {
      console.log("Dispatch disabled");
      return;
    }
    const repository = String(env.TARGET_REPOSITORY || "");
    const token = env.GH_WORKFLOW_TOKEN;
    const ref = String(env.GH_REF || "main");
    if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repository)) {
      throw new Error("Invalid TARGET_REPOSITORY");
    }
    if (!/^[A-Za-z0-9_.\/-]{1,200}$/.test(ref) || ref.includes("..")) {
      throw new Error("Invalid GH_REF");
    }
    if (!token) {
      throw new Error("Missing GitHub authorization");
    }
    const url = "https://api.github.com/repos/" + repository +
      "/actions/workflows/check.yml/dispatches";
    const response = await fetch(url, {
      method: "POST",
      signal: AbortSignal.timeout(15000),
      headers: {
        Authorization: "Bearer " + token,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "svitlo-cron-dispatcher",
        "Content-Type": "application/json",
      },
      body: JSON.stringify(heartbeat ? { ref, inputs: { controller: "ok" } } : { ref }),
    });
    if (response.status !== 204) {
      // Do not log response bodies or secrets.
      throw new Error("GitHub dispatch failed: HTTP " + response.status);
    }
    console.log("Workflow dispatch accepted (" + mode + ")");
}

export default {
  async scheduled(_event, env, _ctx) {
    const enabled = env.WATCHDOG_ENABLED === "true";
    let authorization = { token: undefined, mode: "none" };
    let authFailure;
    if (enabled || env.ENABLED === "true") {
      try { authorization = await githubAuthorization(env); }
      catch (error) { authFailure = error; }
    }
    // One short-lived token serves dispatch and all controllers. If issuance fails,
    // public-repository health reads may still run; dispatch must not use the PAT.
    const runtime = { ...env, GH_WORKFLOW_TOKEN: authorization.token };
    const results = enabled ? await Promise.allSettled([
      checkExternalHealth(runtime), checkPinHealth(runtime), checkSources(runtime),
    ]) : [];
    const failure = results.find(r => r.status === "rejected");
    // Dispatch even if a controller check failed. Never attach a false heartbeat.
    if (authFailure) throw authFailure;
    await dispatchGitHub(runtime, enabled && !failure, authorization.mode);
    if (failure) throw failure.reason;
  },
};
