import assert from "node:assert/strict";
import { EventEmitter, once } from "node:events";
import fs, { readFileSync, renameSync, writeFileSync, type FSWatcher } from "node:fs";
import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import { syncBuiltinESMExports } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { test, type TestContext } from "node:test";
import { startMirrorSync } from "./mirror-sync";

test("the mirror worker watches atomic board writes, coalesces updates, and retries an offline copy", async t => {
  const root = await mkdtemp(join(tmpdir(), "mirror-sync-"));
  const boards = join(root, "boards");
  const bindings = join(root, "bindings");
  await Promise.all([mkdir(boards), mkdir(bindings)]);
  const key = "a".repeat(64);
  const link = { key, checkout: root, file: key + ".json", origin: "https://board.example.test",
    source: "11111111-1111-4111-8111-111111111111", receives: false };
  const uploads = new EventEmitter();
  function nextUpload() {
    const deadline = new AbortController();
    const watchdog = setTimeout(() => deadline.abort(), 15_000);
    return once(uploads, "upload", { signal: deadline.signal }).finally(() => clearTimeout(watchdog));
  }

  let pushes = 0;
  let offline = false;
  const stop = startMirrorSync(async () => ({ boards, bindings, links: [link] }), async () => {
    const reason = offline ? "offline" : null;
    uploads.emit("upload", ++pushes, reason);
    return { linked: true, origin: link.origin, org: "org-alpha", project: "project-beta",
      last_pushed: null, pending_since: null, reason, disclosure: null };
  });
  t.after(async () => {
    stop();
    await rm(root, { recursive: true, force: true });
  });

  assert.deepEqual(await nextUpload(), [1, null]);
  offline = true;
  // Issue one burst so file I/O cannot yield between the atomic replacements.
  for (let attempt = 0; attempt < 3; attempt++) {
    writeFileSync(join(boards, ".tmp"), String(attempt));
    renameSync(join(boards, ".tmp"), join(boards, link.file));
  }
  assert.deepEqual(await nextUpload(), [2, "offline"]);
  offline = false;
  assert.deepEqual(await nextUpload(), [3, null]);
  stop();
  await writeFile(join(boards, link.file), "last fixture");
  await sleep(500);
  assert.equal(pushes, 3);
});

async function controlledMirror(t: TestContext) {
  const root = await mkdtemp(join(tmpdir(), "mirror-clock-"));
  const boards = join(root, "boards");
  const bindings = join(root, "bindings");
  t.after(() => rm(root, { recursive: true, force: true }));
  await Promise.all([mkdir(boards), mkdir(bindings)]);
  const key = "a".repeat(64);
  const link = { key, checkout: root, file: key + ".json", origin: "https://board.example.test",
    source: "11111111-1111-4111-8111-111111111111", receives: false };
  const notices = new Map<string, (event: string, file: string) => void>();
  const watch = t.mock.method(fs, "watch", (directory: string, _options: unknown,
    listener: (event: string, file: string) => void) => {
    notices.set(directory, listener);
    return Object.assign(new EventEmitter(), { close: () => { notices.delete(directory); } }) as FSWatcher;
  });
  syncBuiltinESMExports();
  t.after(() => {
    watch.mock.restore();
    syncBuiltinESMExports();
  });
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const advance = async (ms: number) => {
    t.mock.timers.tick(ms);
    await new Promise<void>((ready) => setImmediate(ready));
  };
  const board = join(boards, link.file);
  const replace = (value: string) => {
    writeFileSync(join(boards, ".tmp"), value);
    renameSync(join(boards, ".tmp"), board);
  };
  const notify = () => notices.get(boards)?.("rename", link.file);
  const status = (reason: string | null) => ({
    linked: true as const, origin: link.origin, org: "org-alpha", project: "project-beta",
    last_pushed: null, pending_since: null, reason, disclosure: null,
  });
  const start = (upload: Parameters<typeof startMirrorSync>[1]) => {
    const stop = startMirrorSync(async () => ({ boards, bindings, links: [link] }), upload);
    t.after(stop);
    return stop;
  };
  return { advance, board, replace, notify, status, start, notices };
}

test("mirror reconciliation uploads a revision without a watch notice", async (t) => {
  const f = await controlledMirror(t);
  const uploads: string[] = [];
  f.replace("initial");
  const stop = f.start(async () => {
    uploads.push(readFileSync(f.board, "utf8"));
    return f.status(null);
  });
  await f.advance(0);
  await f.advance(400);
  assert.deepEqual(uploads, ["initial"]);
  assert.equal(f.notices.size, 2);

  f.replace("missed");
  await f.advance(2600);
  await f.advance(400);
  assert.deepEqual(uploads, ["initial", "missed"]);

  // An eventual notice for that revision and another check are both no-ops.
  f.notify();
  await f.advance(3000);
  assert.deepEqual(uploads, ["initial", "missed"]);
  stop();
  assert.equal(f.notices.size, 0);
  f.replace("after stop");
  await f.advance(6000);
  assert.deepEqual(uploads, ["initial", "missed"]);
});

test("mirror reconciliation coalesces a notice and a check and keeps an in-flight change", async (t) => {
  const f = await controlledMirror(t);
  const uploads: string[] = [];
  let release!: () => void;
  const held = new Promise<void>((ready) => { release = ready; });
  f.replace("initial");
  f.start(async () => {
    uploads.push(readFileSync(f.board, "utf8"));
    if (uploads.length === 2) await held;
    return f.status(null);
  });
  await f.advance(0);
  await f.advance(400);

  await f.advance(2200);
  f.replace("notified");
  f.notify();
  await f.advance(400);
  assert.deepEqual(uploads, ["initial", "notified"]);

  f.replace("during upload");
  f.notify();
  await f.advance(3000);
  assert.deepEqual(uploads, ["initial", "notified"]);
  release();
  await f.advance(0);
  await f.advance(400);
  f.notify();
  await f.advance(3000);
  assert.deepEqual(uploads, ["initial", "notified", "during upload"]);
});

test("mirror reconciliation leaves offline backoff and CLI pauses in control", async (t) => {
  const f = await controlledMirror(t);
  t.mock.method(Math, "random", () => 0);
  const uploads: string[] = [];
  f.replace("initial");
  f.start(async () => {
    uploads.push(readFileSync(f.board, "utf8"));
    return f.status(uploads.length < 4 ? "offline" : "credential");
  });
  await f.advance(0);
  await f.advance(400);

  f.replace("during backoff");
  f.notify();
  await f.advance(1499);
  assert.deepEqual(uploads, ["initial"]);
  await f.advance(1);
  assert.deepEqual(uploads, ["initial", "during backoff"]);

  await f.advance(1100);
  f.replace("silent during backoff");
  await f.advance(1899);
  assert.equal(uploads.length, 2);
  await f.advance(1);
  assert.deepEqual(uploads, ["initial", "during backoff", "silent during backoff"]);

  f.replace("latest");
  f.notify();
  await f.advance(1100);
  await f.advance(3000);
  await f.advance(1899);
  assert.equal(uploads.length, 3);
  await f.advance(1);
  assert.deepEqual(uploads, ["initial", "during backoff", "silent during backoff", "latest"]);

  f.notify();
  await f.advance(3000);
  await f.advance(3000);
  assert.equal(uploads.length, 4);
});
