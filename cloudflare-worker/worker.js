/**
 * Cloudflare Workers Cron dispatcher for A-Share Value Monitor.
 *
 * Single Cron Trigger (UTC Mon-Fri, pre-dispatched 1 min ahead of :00/:30 global spikes):
 *   29,59 1-7 * * 1-5
 *
 * Maps the 10 exact Asia/Shanghai (UTC+8, no DST) slots 1-to-1 and calls GitHub's
 * workflow_dispatch REST API with enforce_window="true" so GitHub Actions still
 * enforces on-time window (aligning early arrivals to scheduled_bj + 2s), trading
 * calendar, and per-slot deduplication guards.
 *
 * Required Cloudflare Worker Secret (encrypted):
 *   GITHUB_TOKEN - Fine-Grained PAT scoped ONLY to this repo with Actions: Read and write
 *
 * Optional Cloudflare Worker plain-text variables (defaults shown):
 *   GITHUB_OWNER    = "Jasmine-0614"
 *   GITHUB_REPO     = "a-share-value-monitor"
 *   GITHUB_WORKFLOW = "stock_monitor.yml"
 *   GITHUB_REF      = "main"
 *   DRY_RUN         = "false"
 */

export const UTC_TO_BJ_SLOT = Object.freeze({
  "01:29": "09:30",
  "01:59": "10:00",
  "02:29": "10:30",
  "03:29": "11:30",
  "03:59": "12:00",
  "04:29": "12:30",
  "04:59": "13:00",
  "05:59": "14:00",
  "06:29": "14:30",
  "07:29": "15:30",
});

const DEFAULT_OWNER = "Jasmine-0614";
const DEFAULT_REPO = "a-share-value-monitor";
const DEFAULT_WORKFLOW = "stock_monitor.yml";
const DEFAULT_REF = "main";
const BEIJING_OFFSET_MS = 8 * 60 * 60 * 1000;
const MAX_ATTEMPTS = 3;

function pad2(n) {
  return String(n).padStart(2, "0");
}

function defaultSleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * Resolve scheduledTimeMs (UTC epoch ms) to a target Beijing slot or skip reason.
 */
export function resolveSlotFromScheduledTime(scheduledTimeMs) {
  const ts = typeof scheduledTimeMs === "number" && Number.isFinite(scheduledTimeMs)
    ? scheduledTimeMs
    : Date.now();

  const utcDate = new Date(ts);
  const utcHm = `${pad2(utcDate.getUTCHours())}:${pad2(utcDate.getUTCMinutes())}`;

  const bjDate = new Date(ts + BEIJING_OFFSET_MS);
  const bjWeekday = bjDate.getUTCDay(); // 0=Sun, 6=Sat
  const bjIsoDate = `${bjDate.getUTCFullYear()}-${pad2(bjDate.getUTCMonth() + 1)}-${pad2(bjDate.getUTCDate())}`;
  const bjHm = `${pad2(bjDate.getUTCHours())}:${pad2(bjDate.getUTCMinutes())}`;

  if (bjWeekday === 0 || bjWeekday === 6) {
    return { shouldDispatch: false, reason: "weekend", utcHm, bjIsoDate, bjHm, slot: null };
  }

  const slot = UTC_TO_BJ_SLOT[utcHm] || null;
  if (!slot) {
    return { shouldDispatch: false, reason: "unmapped_tick", utcHm, bjIsoDate, bjHm, slot: null };
  }

  return { shouldDispatch: true, reason: "ok", utcHm, bjIsoDate, bjHm, slot };
}

function isRetryableStatus(status) {
  return status === 429 || status >= 500;
}

/**
 * Dispatch GitHub Actions workflow_dispatch with bounded retry for transient failures.
 * Never logs or includes env.GITHUB_TOKEN in error messages.
 */
export async function dispatchGitHubWorkflow(
  { slot, env, fetchFn = fetch, sleepFn = defaultSleep }
) {
  const token = String(env?.GITHUB_TOKEN || "").trim();
  if (!token) {
    throw new Error("Missing required Worker secret: GITHUB_TOKEN");
  }

  const owner = String(env?.GITHUB_OWNER || DEFAULT_OWNER).trim() || DEFAULT_OWNER;
  const repo = String(env?.GITHUB_REPO || DEFAULT_REPO).trim() || DEFAULT_REPO;
  const workflow = String(env?.GITHUB_WORKFLOW || DEFAULT_WORKFLOW).trim() || DEFAULT_WORKFLOW;
  const ref = String(env?.GITHUB_REF || DEFAULT_REF).trim() || DEFAULT_REF;
  const dryRun = String(env?.DRY_RUN || "false").trim().toLowerCase() === "true" ? "true" : "false";

  const url =
    `https://api.github.com/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}` +
    `/actions/workflows/${encodeURIComponent(workflow)}/dispatches`;

  // GitHub REST API requires all workflow_dispatch input values to be strings.
  const payload = {
    ref,
    inputs: {
      slot,
      dry_run: dryRun,
      enforce_window: "true",
    },
  };

  let lastError = null;
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt += 1) {
    try {
      const resp = await fetchFn(url, {
        method: "POST",
        headers: {
          Accept: "application/vnd.github+json",
          Authorization: `Bearer ${token}`,
          "X-GitHub-Api-Version": "2022-11-28",
          "User-Agent": "a-share-value-monitor-cf-cron/1.0",
          "Content-Type": "application/json",
        },
        body: JSON.stringify(payload),
      });

      if (resp.status === 204) {
        return { dispatched: true, status: 204, attempts: attempt, slot, dryRun, url };
      }

      const bodyText = (await resp.text()).slice(0, 300);
      const errMsg = `GitHub dispatch HTTP ${resp.status} for slot ${slot}: ${bodyText}`;
      if (!isRetryableStatus(resp.status) || attempt === MAX_ATTEMPTS) {
        throw new Error(errMsg);
      }
      lastError = new Error(errMsg);
    } catch (err) {
      lastError = err instanceof Error ? err : new Error(String(err));
      // Do not retry non-retryable HTTP errors thrown above.
      if (/GitHub dispatch HTTP (4\d\d)/.test(lastError.message) && !/HTTP 429/.test(lastError.message)) {
        throw lastError;
      }
      if (attempt === MAX_ATTEMPTS) {
        throw lastError;
      }
    }

    await sleepFn(1500 * attempt);
  }

  throw lastError || new Error(`GitHub dispatch failed for slot ${slot}`);
}

export async function handleScheduled(controller, env, { fetchFn = fetch, sleepFn = defaultSleep } = {}) {
  const scheduledTime = controller?.scheduledTime;
  const resolved = resolveSlotFromScheduledTime(scheduledTime);

  if (!resolved.shouldDispatch) {
    console.log(
      JSON.stringify({
        event: "cron_skipped",
        reason: resolved.reason,
        cron: controller?.cron || null,
        utc_hm: resolved.utcHm,
        bj_date: resolved.bjIsoDate,
        bj_hm: resolved.bjHm,
      })
    );
    return { dispatched: false, ...resolved };
  }

  const result = await dispatchGitHubWorkflow({
    slot: resolved.slot,
    env,
    fetchFn,
    sleepFn,
  });

  console.log(
    JSON.stringify({
      event: "cron_dispatched",
      cron: controller?.cron || null,
      utc_hm: resolved.utcHm,
      bj_date: resolved.bjIsoDate,
      slot: resolved.slot,
      dry_run: result.dryRun,
      status: result.status,
      attempts: result.attempts,
    })
  );

  return { ...resolved, ...result };
}

export default {
  async scheduled(controller, env, _ctx) {
    await handleScheduled(controller, env);
  },

  async fetch(request) {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response(JSON.stringify({ error: "Method Not Allowed" }), {
        status: 405,
        headers: { "Content-Type": "application/json; charset=utf-8" },
      });
    }
    return new Response(
      JSON.stringify({
        service: "a-share-value-monitor-cron",
        status: "ok",
        slots: Object.values(UTC_TO_BJ_SLOT),
      }),
      {
        status: 200,
        headers: { "Content-Type": "application/json; charset=utf-8" },
      }
    );
  },
};
