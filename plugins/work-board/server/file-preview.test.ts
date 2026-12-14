import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { link, mkdtemp, mkdir, realpath, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test, type TestContext } from "node:test";
import { pathToFileURL } from "node:url";
import { boardLinkLabels, parseBoardLinks } from "../shared/board-links";
import { BoardCli } from "./cli";

test("board links preserve surrounding text, readable labels and encoded paths", () => {
  const text = "Review [Product](file:///project/draft%20one/PRODUCT.md) and [Design](<file:///project/draft two/DESIGN.md>).";
  assert.deepEqual(parseBoardLinks(text), [
    { text: "Review " }, { text: "Product", path: "/project/draft one/PRODUCT.md" },
    { text: " and " }, { text: "Design", path: "/project/draft two/DESIGN.md" }, { text: "." },
  ]);
  assert.equal(boardLinkLabels(text), "Review Product and Design.");
  assert.deepEqual(parseBoardLinks("[Guide](https://example.org/doc_(v2))"), [
    { text: "Guide", href: "https://example.org/doc_(v2)" },
  ]);
});

test("board links make unsupported and malformed destinations inert", () => {
  for (const url of ["javascript:alert(1)", "file://elsewhere/project/file", "file:///project/%00",
    "file:///project/%GG", "file:relative", "https://user:pass@example.org"]) {
    assert.deepEqual(parseBoardLinks(`[label](${url})`), [{ text: "label" }]);
  }
});

test("malformed escaped links remain plain text", () => {
  const damaged = "[" + "\\".repeat(16_384);
  assert.deepEqual(parseBoardLinks(damaged), [{ text: damaged }]);
});

async function fixture(t: TestContext) {
  const temp = await realpath(await mkdtemp(join(tmpdir(), "board-preview-")));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const repo = join(temp, "repo");
  const worktree = join(temp, "worktree");
  const outside = join(temp, "repo-other");
  const evidence = join(temp, "evidence");
  await Promise.all([repo, outside, evidence].map((path) => mkdir(path)));
  const git = (...args: string[]) => execFileSync("git", ["-C", repo, ...args], { stdio: "pipe" });
  git("init", "-q");
  git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "Initial", "--allow-empty");
  git("worktree", "add", "-qb", "draft", worktree);
  const path = process.env.PATH ?? "";
  const key = (await new BoardCli("unused", path).identities([repo])).get(repo)!;
  const cli = new BoardCli("unused", path, null, null, { [key]: [join(evidence, "draft"), join(evidence, "credentials", "notes")] });
  assert.ok(key);
  const read = (path: string, root = repo, repositoryKey = key, compatibleImages = false) => cli.filePreview(root, {
    repositoryKey, path, compatibleImages,
  });
  async function file(path: string, content: string | Buffer) {
    await mkdir(dirname(path), { recursive: true });
    await writeFile(path, content);
    return path;
  }
  return { repo, worktree, outside, evidence, read, file };
}

test("previews repository files, linked worktrees, Git drafts and scoped evidence", async (t) => {
  const { repo, worktree, evidence, read, file } = await fixture(t);
  const draft = await file(join(repo, ".git", "agent-kit-design", "draft-one", "PRODUCT.md"), "# Draft");
  assert.deepEqual(parseBoardLinks(`[Draft](${pathToFileURL(draft).href})`), [{ text: "Draft", path: draft }]);
  assert.deepEqual(await read(draft, worktree), { kind: "markdown", name: "PRODUCT.md", size: 7, text: "# Draft" });
  const linked = await file(join(worktree, "review notes.txt"), "Review");
  assert.equal((await read(linked)).kind, "text");
  assert.equal((await read(await file(join(evidence, "draft", "run", "note.txt"), "evidence"))).kind, "text");
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg==", "base64");
  const result = await read(await file(join(repo, "preview.png"), png));
  assert.deepEqual(result, { kind: "image", name: "preview.png", size: png.length, mime: "image/png", data: png.toString("base64") });
  const webp = Buffer.from("UklGRi4AAABXRUJQVlA4ICIAAACQAQCdASoEAAYAAgA0JaQAAud9oRgA/vxg89wt/1owgAAA", "base64");
  const webpPath = await file(join(repo, "preview.webp"), webp);
  assert.deepEqual(await read(webpPath), { kind: "image", name: "preview.webp", size: webp.length,
    mime: "image/webp", data: webp.toString("base64") });
  if (process.platform === "darwin") {
    const portable = await read(webpPath, repo, undefined, true);
    assert.equal(portable.kind, "image");
    assert.equal(portable.mime, "image/png");
  }
  assert.equal((await read(await file(join(repo, "large-image.png"), Buffer.concat([png, Buffer.alloc(300_000)])))).kind, "image");
  assert.deepEqual(await read(await file(join(repo, "huge-image.png"), Buffer.concat([png, Buffer.alloc(4 * 1024 * 1024)]))),
    { kind: "too-large", name: "huge-image.png", limit: 4 * 1024 * 1024, size: png.length + 4 * 1024 * 1024 });

  assert.equal((await read(await file(join(repo, "source.ts"), "export const example = 1;"))).kind, "text");
  assert.equal((await read(await file(join(repo, "sample.svg"), "<svg/>"))).kind, "metadata");
  assert.equal((await read(await file(join(repo, "binary.txt"), Buffer.from([0, 255])))).kind, "metadata");
  assert.equal((await read(await file(join(repo, "large.txt"), "a".repeat(256 * 1024 + 1)))).kind, "too-large");
});

test("rejects foreign roots, traversal, secrets, secret aliases and symlink escapes", async (t) => {
  const { repo, outside, evidence, read, file } = await fixture(t);
  const foreign = await file(join(outside, "private.txt"), "outside");
  const secret = await file(join(repo, ".env.local"), "secret");
  const safe = await file(join(repo, "notes.txt"), "safe");
  await symlink(foreign, join(repo, "external.txt"));
  await symlink(secret, join(repo, "alias.txt"));
  await symlink(safe, join(repo, "KEY-notes.txt"));
  await symlink(outside, join(repo, "external-dir"));
  await symlink(safe, join(repo, "inside.txt"));
  await link(foreign, join(repo, "hardlink.txt"));
  assert.equal((await read(join(repo, "inside.txt"))).kind, "text");
  const otherEvidence = await file(join(evidence, "other-draft", "note.txt"), "outside");
  const invalidPaths = [foreign, `${repo}/../repo-other/private.txt`, secret, otherEvidence, repo,
    await file(join(evidence, "credentials", "notes", "fixture.txt"), "secret"),
    join(repo, "hardlink.txt"), join(repo, "external.txt"), join(repo, "external-dir", "private.txt"), join(repo, "alias.txt"), join(repo, "KEY-notes.txt"),
    await file(join(repo, "leaf.pem"), "secret"), await file(join(repo, "credentials", "notes.txt"), "secret"),
    await file(join(repo, ".ssh", "config"), "secret"), join(repo, ".git", "config")];
  for (const path of invalidPaths) await assert.rejects(read(path), /preview/i, path);
  await assert.rejects(read(safe, repo, "a".repeat(64)), /preview/i);
});
