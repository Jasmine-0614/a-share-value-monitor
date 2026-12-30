import test from "node:test";
import assert from "node:assert/strict";
import worker, {
  UTC_TO_BJ_SLOT,
  resolveSlotFromScheduledTime,
  handleScheduled,
} from "./worker.js";

test("all 10 UTC pre-dispatch ticks map 1-to-1 to exact Beijing slots on weekdays", () => {
  const expected = {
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
  };
  assert.deepEqual(UTC_TO_BJ_SLOT, expected);

  // Wednesday 2026-12-23
  for (const [utcHm, bjSlot] of Object.entries(expected)) {
    const ms = Date.parse(`2026-12-23T${utcHm}:00Z`);
    const res = resolveSlotFromScheduledTime(ms);
    assert.equal(res.shouldDispatch, true);
    assert.equal(res.slot, bjSlot);
    assert.equal(res.bjIsoDate, "2026-12-23");
    const [sh, sm] = bjSlot.split(":").map(Number);
    const totalMin = sh * 60 + sm - 1;
    const expectedBjHm = `${String(Math.floor(totalMin / 60)).padStart(2, "0")}:${String(totalMin % 60).padStart(2, "0")}`;
    assert.equal(res.bjHm, expectedBjHm);
  }
});

test("unmapped ticks (11:00, 13:30, 15:00, 16:00 CST) and weekends skip without calling fetch", async () => {
  let fetchCalled = 0;
  const mockFetch = async () => {
    fetchCalled += 1;
    return new Response(null, { status: 204 });
  };

  for (const utcHm of ["01:00", "02:59", "05:29", "06:59", "07:59"]) {
    const res = await handleScheduled(
      { scheduledTime: Date.parse(`2026-12-23T${utcHm}:00Z`), cron: "29,59 1-7 * * 1-5" },
      { GITHUB_TOKEN: "ghp_dummy_test_token" },
      { fetchFn: mockFetch, sleepFn: async () => {} }
    );
    assert.equal(res.dispatched, false);
    assert.equal(res.reason, "unmapped_tick");
  }

  // Saturday 2026-12-26 01:29 UTC (09:29 CST -> 09:30 slot)
  const weekendRes = await handleScheduled(
    { scheduledTime: Date.parse("2026-12-26T01:29:00Z"), cron: "29,59 1-7 * * 1-5" },
    { GITHUB_TOKEN: "ghp_dummy_test_token" },
    { fetchFn: mockFetch, sleepFn: async () => {} }
  );
  assert.equal(weekendRes.dispatched, false);
  assert.equal(weekendRes.reason, "weekend");
  assert.equal(fetchCalled, 0);
});

test("dispatches GitHub workflow_dispatch with string inputs and enforce_window='true'", async () => {
  const calls = [];
  const mockFetch = async (url, init) => {
    calls.push({ url, init });
    return new Response(null, { status: 204 });
  };

  const res = await handleScheduled(
    { scheduledTime: Date.parse("2026-12-23T07:29:00Z"), cron: "29,59 1-7 * * 1-5" },
    { GITHUB_TOKEN: "ghp_fake_token_123456" },
    { fetchFn: mockFetch, sleepFn: async () => {} }
  );

  assert.equal(res.dispatched, true);
  assert.equal(res.slot, "15:30");
  assert.equal(res.status, 204);
  assert.equal(res.attempts, 1);
  assert.equal(calls.length, 1);

  const { url, init } = calls[0];
  assert.equal(
    url,
    "https://api.github.com/repos/Jasmine-0614/a-share-value-monitor/actions/workflows/stock_monitor.yml/dispatches"
  );
  assert.equal(init.method, "POST");
  assert.equal(init.headers.Authorization, "Bearer ghp_fake_token_123456");
  assert.equal(init.headers.Accept, "application/vnd.github+json");

  const body = JSON.parse(init.body);
  assert.deepEqual(body, {
    ref: "main",
    inputs: {
      slot: "15:30",
      dry_run: "false",
      enforce_window: "true",
    },
  });
  // Verify every input value is a string (GitHub API returns 422 on JSON booleans)
  for (const val of Object.values(body.inputs)) {
    assert.equal(typeof val, "string");
  }
});

test("retries transient 502 error and succeeds on second attempt", async () => {
  let count = 0;
  const delays = [];
  const mockFetch = async () => {
    count += 1;
    if (count === 1) {
      return new Response("Bad Gateway", { status: 502 });
    }
    return new Response(null, { status: 204 });
  };

  const res = await handleScheduled(
    { scheduledTime: Date.parse("2026-12-23T03:59:00Z"), cron: "29,59 1-7 * * 1-5" },
    { GITHUB_TOKEN: "ghp_fake_token_123456" },
    { fetchFn: mockFetch, sleepFn: async (ms) => delays.push(ms) }
  );

  assert.equal(res.dispatched, true);
  assert.equal(res.attempts, 2);
  assert.deepEqual(delays, [1500]);
});

test("does not retry 401/403/422 errors and never leaks token in error message", async () => {
  let count = 0;
  const secretToken = "github_pat_SUPER_SECRET_SHOULD_NOT_LEAK";
  const mockFetch = async () => {
    count += 1;
    return new Response('{"message":"Bad credentials"}', { status: 401 });
  };

  await assert.rejects(
    async () => {
      await handleScheduled(
        { scheduledTime: Date.parse("2026-12-23T01:29:00Z"), cron: "29,59 1-7 * * 1-5" },
        { GITHUB_TOKEN: secretToken },
        { fetchFn: mockFetch, sleepFn: async () => {} }
      );
    },
    (err) => {
      assert.match(err.message, /HTTP 401/);
      assert.ok(!err.message.includes(secretToken), "Token must never appear in error messages");
      return true;
    }
  );
  assert.equal(count, 1);
});

test("throws clear error when GITHUB_TOKEN secret is missing", async () => {
  await assert.rejects(
    async () => {
      await handleScheduled(
        { scheduledTime: Date.parse("2026-12-23T01:29:00Z"), cron: "29,59 1-7 * * 1-5" },
        {},
        { fetchFn: async () => { throw new Error("should not call fetch"); }, sleepFn: async () => {} }
      );
    },
    /Missing required Worker secret: GITHUB_TOKEN/
  );
});

test("public HTTP fetch handler is strictly read-only health check and never dispatches", async () => {
  const getResp = await worker.fetch(new Request("https://example.workers.dev/", { method: "GET" }));
  assert.equal(getResp.status, 200);
  const data = await getResp.json();
  assert.equal(data.status, "ok");
  assert.equal(data.slots.length, 10);

  const postResp = await worker.fetch(new Request("https://example.workers.dev/", { method: "POST" }));
  assert.equal(postResp.status, 405);
});
