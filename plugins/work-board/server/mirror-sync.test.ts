import assert from "node:assert/strict";
import { EventEmitter, once } from "node:events";
import { renameSync, writeFileSync } from "node:fs";
import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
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
  const key = "a".repeat(64);
  const link = { key, checkout: root, file: key + ".json", origin: "https://board.example.test",
    source: "11111111-1111-4111-8111-111111111111", receives: false };
  const uploads = new EventEmitter();
  function nextUpload() {
    const deadline = new AbortController();
    const watchdog = setTimeout(() => deadline.abort(new Error("Mirror upload did not arrive")), 15_000);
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
