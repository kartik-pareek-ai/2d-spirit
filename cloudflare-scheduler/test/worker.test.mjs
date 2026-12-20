import assert from "node:assert/strict";
import test from "node:test";

import { handleScheduled } from "../src/index.mjs";

const ENV = {
  GITHUB_OWNER: "kartik-pareek-ai",
  GITHUB_REPO: "video-to-anime",
  GITHUB_WORKFLOW: "daily-video.yml",
  GITHUB_REF: "main",
  GITHUB_TOKEN: "test-token",
};

function response(body, ok = true, status = 200) {
  return {
    ok,
    status,
    async json() {
      return body;
    },
    async text() {
      return JSON.stringify(body);
    },
  };
}

function fakeFetch(runs, options = {}) {
  const calls = [];
  async function fetchImpl(url, init = {}) {
    calls.push({ url, init });
    if (url.includes("/runs")) {
      if (options.runsError) {
        return response({ message: "error" }, false, 500);
      }
      return response({ workflow_runs: runs });
    }
    if (url.includes("/dispatches")) {
      if (options.dispatchError) {
        return response({ message: "dispatch failed" }, false, 500);
      }
      return response({}, true, 204);
    }
    throw new Error(`unexpected url ${url}`);
  }
  fetchImpl.calls = calls;
  return fetchImpl;
}

test("returns outside window before 20:35 UTC", async () => {
  const fetchImpl = fakeFetch([]);
  const result = await handleScheduled(Date.UTC(2026, 11, 20, 20, 30), ENV, fetchImpl);
  assert.equal(result.action, "outside_window");
  assert.equal(fetchImpl.calls.length, 0);
});

test("returns outside window after 23:00 UTC", async () => {
  const fetchImpl = fakeFetch([]);
  const result = await handleScheduled(Date.UTC(2026, 11, 20, 23, 0), ENV, fetchImpl);
  assert.equal(result.action, "outside_window");
  assert.equal(fetchImpl.calls.length, 0);
});

test("uses 20:30 UTC on the same UTC date as the primary slot", async () => {
  const fetchImpl = fakeFetch([]);
  await handleScheduled(Date.UTC(2026, 11, 20, 20, 35), ENV, fetchImpl);
  assert.match(fetchImpl.calls[0].url, /per_page=100/);
  assert.match(fetchImpl.calls[0].url, /branch=main/);
});

test("dispatches when no run exists after 20:30 UTC", async () => {
  const fetchImpl = fakeFetch([]);
  const result = await handleScheduled(Date.UTC(2026, 11, 20, 20, 35), ENV, fetchImpl);
  assert.equal(result.action, "dispatch");
  const dispatch = fetchImpl.calls.find((call) => call.url.includes("/dispatches"));
  assert.ok(dispatch);
  assert.equal(dispatch.init.method, "POST");
  assert.deepEqual(JSON.parse(dispatch.init.body), {
    ref: "main",
    inputs: { source: "auto", dry_run: "false" },
  });
});

test("skips when a live run exists", async () => {
  const fetchImpl = fakeFetch([
    {
      id: 1,
      status: "in_progress",
      conclusion: null,
      created_at: "2026-12-20T20:35:00Z",
    },
  ]);
  const result = await handleScheduled(Date.UTC(2026, 11, 20, 20, 40), ENV, fetchImpl);
  assert.equal(result.action, "skip");
  assert.equal(result.runId, 1);
  assert.equal(fetchImpl.calls.some((call) => call.url.includes("/dispatches")), false);
});

test("skips when a successful run already exists", async () => {
  const fetchImpl = fakeFetch([
    {
      id: 2,
      status: "completed",
      conclusion: "success",
      created_at: "2026-12-20T20:30:00Z",
    },
  ]);
  const result = await handleScheduled(Date.UTC(2026, 11, 20, 20, 40), ENV, fetchImpl);
  assert.equal(result.action, "skip");
  assert.equal(result.reason, "live_or_successful");
});

test("retries failed runs until the daily cap", async () => {
  const runs = [
    { id: 3, status: "completed", conclusion: "failure", created_at: "2026-12-20T20:35:00Z" },
    { id: 4, status: "completed", conclusion: "failure", created_at: "2026-12-20T20:40:00Z" },
  ];
  const fetchImpl = fakeFetch(runs);
  const result = await handleScheduled(Date.UTC(2026, 11, 20, 20, 45), ENV, fetchImpl);
  assert.equal(result.action, "dispatch");
});

test("stops after three failed runs", async () => {
  const runs = [1, 2, 3].map((id) => ({
    id,
    status: "completed",
    conclusion: "failure",
    created_at: `2026-12-20T20:${30 + id * 5}:00Z`,
  }));
  const fetchImpl = fakeFetch(runs);
  const result = await handleScheduled(Date.UTC(2026, 11, 20, 21, 0), ENV, fetchImpl);
  assert.equal(result.action, "skip");
  assert.equal(result.reason, "max_retries");
  assert.equal(fetchImpl.calls.some((call) => call.url.includes("/dispatches")), false);
});

test("ignores runs from before today's primary slot", async () => {
  const fetchImpl = fakeFetch([
    {
      id: 5,
      status: "completed",
      conclusion: "success",
      created_at: "2026-12-20T20:29:00Z",
    },
  ]);
  const result = await handleScheduled(Date.UTC(2026, 11, 20, 20, 35), ENV, fetchImpl);
  assert.equal(result.action, "dispatch");
});

test("requires the GITHUB_TOKEN secret", async () => {
  const fetchImpl = fakeFetch([]);
  await assert.rejects(
    handleScheduled(Date.UTC(2026, 11, 20, 20, 35), { ...ENV, GITHUB_TOKEN: "" }, fetchImpl),
    /Missing Cloudflare secret: GITHUB_TOKEN/,
  );
});
