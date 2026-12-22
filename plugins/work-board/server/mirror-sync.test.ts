import assert from "node:assert/strict";
import { mkdtemp, mkdir, rename, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { test } from "node:test";
import { startMirrorSync } from "./mirror-sync";

test("the mirror worker watches atomic board writes, coalesces updates, and retries an offline copy", async t => {
  const root = await mkdtemp(join(tmpdir(), "mirror-sync-"));
  const boards = join(root, "boards");
  const bindings = join(root, "bindings");
  await Promise.all([mkdir(boards), mkdir(bindings)]);
  t.after(() => rm(root, { recursive: true, force: true }));
  const key = "a".repeat(64);
  const link = { key, checkout: root, file: key + ".json", origin: "https://board.example.test",
    source: "11111111-1111-4111-8111-111111111111", org: "fixture", project: "fixture", generation: "a".repeat(64), receives: false };
  let pushes = 0;
  let offline = false;
  const stop = startMirrorSync(async () => ({ boards, bindings, links: [link] }), async () => {
    pushes += 1;
    return { linked: true, origin: link.origin, org: "org-alpha", project: "project-beta",
      last_pushed: null, pending_since: null, reason: offline ? "offline" : null, disclosure: null };
  });
  t.after(stop);
  async function until(expected: number) {
    for (let attempt = 0; attempt < 40 && pushes < expected; attempt++) await sleep(100);
    assert.equal(pushes, expected);
  }
  await until(1);
  offline = true;
  for (let attempt = 0; attempt < 3; attempt++) {
    await writeFile(join(boards, ".tmp"), String(attempt));
    await rename(join(boards, ".tmp"), join(boards, link.file));
  }
  await until(2);
  offline = false;
  await until(3);
  stop();
  await writeFile(join(boards, link.file), "last fixture");
  await sleep(500);
  assert.equal(pushes, 3);
});
