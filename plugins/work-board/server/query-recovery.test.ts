import assert from "node:assert/strict";
import { test } from "node:test";
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { boardReadRetry, refreshAfterHostReconnect } from "../client/query-recovery";

test("Work Board reads retry transient transport errors with bounded backoff", async () => {
  const cache = new QueryClient();
  const transportClosed = new Error("Transport closed (code 1006)");
  const delays: number[] = [];
  let attempts = 0;
  assert.equal(await cache.fetchQuery({
    queryKey: ["orchestrators"],
    ...boardReadRetry,
    retryDelay: (attempt) => {
      delays.push(boardReadRetry.retryDelay(attempt));
      return 0;
    },
    queryFn: async () => {
      if (++attempts < 4) throw transportClosed;
      return "project orchestrator";
    },
  }), "project orchestrator");
  assert.equal(attempts, 4);
  assert.deepEqual(delays, [250, 500, 1000]);

  attempts = 0;
  await assert.rejects(cache.fetchQuery({
    queryKey: ["board-list"],
    ...boardReadRetry,
    retryDelay: () => 0,
    queryFn: async () => {
      attempts++;
      throw Object.assign(new Error("Connection reset"), { code: "DAEMON_CONNECTION_LOST" });
    },
  }), /Connection reset/);
  assert.equal(attempts, 4);
});

test("Work Board reads surface permission and validation errors without retrying", async () => {
  const cache = new QueryClient();
  for (const error of [
    new Error("Permission denied"),
    new Error("Invalid board request"),
    Object.assign(new Error("Transport closed (code 1006)"), { code: "handler_error" }),
  ]) {
    let attempts = 0;
    await assert.rejects(cache.fetchQuery({
      queryKey: ["preview"],
      ...boardReadRetry,
      retryDelay: () => 0,
      queryFn: async () => {
        attempts++;
        throw error;
      },
    }), error);
    assert.equal(attempts, 1);
  }
});

test("a host reconnect refreshes its active enabled Work Board reads once", async (t) => {
  const cache = new QueryClient();
  const calls: string[] = [];
  const makeQuery = (key: string, hostId: string | null, enabled = true) => ({
    queryKey: [key],
    queryFn: async () => {
      calls.push(key);
      return "fresh";
    },
    initialData: "stale",
    staleTime: Infinity,
    enabled,
    // Work Board previews opt out of browser network reconnects.
    refetchOnReconnect: false,
    meta: { workBoardHostId: hostId },
  });
  const board = new QueryObserver(cache, makeQuery("board", "host-a"));
  const preview = new QueryObserver(cache, makeQuery("preview", "host-a"));
  const otherHost = new QueryObserver(cache, makeQuery("orchestrators", "host-b"));
  const sidebar = new QueryObserver(cache, makeQuery("sidebar", null));
  const disabled = new QueryObserver(cache, makeQuery("disabled", "host-a", false));
  const inactive = new QueryObserver(cache, makeQuery("inactive", "host-a"));
  for (const observer of [board, preview, otherHost, sidebar, disabled]) {
    t.after(observer.subscribe(() => {}));
  }
  t.after(() => cache.clear());

  await refreshAfterHostReconnect(cache, "host-a", true);
  await refreshAfterHostReconnect(cache, "host-b", true);
  await refreshAfterHostReconnect(cache, "host-a", false);
  assert.deepEqual(calls, []);
  await refreshAfterHostReconnect(cache, "host-a", true);
  await refreshAfterHostReconnect(cache, "host-a", true);
  assert.deepEqual(calls.sort(), ["board", "preview", "sidebar"]);
  assert.equal(preview.getCurrentResult().data, "fresh");
  assert.equal(otherHost.getCurrentResult().data, "stale");
  assert.equal(inactive.getCurrentResult().data, "stale");
});
