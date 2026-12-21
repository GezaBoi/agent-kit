import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { link, mkdtemp, mkdir, realpath, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test, type TestContext } from "node:test";
import { pathToFileURL } from "node:url";
import { boardLinkLabels, isLoopbackBoardUrl, parseBoardLinks, repeatsBoardText } from "../shared/board-links";
import { BoardCli } from "./cli";
import { readFilePreview } from "./file-preview";

test("duplicate Board copy keeps links missing from the displayed label", () => {
  assert.equal(repeatsBoardText("Review spec", "[Review spec](spec.md)"), false);
  assert.equal(repeatsBoardText("[Review spec](draft.md)", "[Review spec](spec.md)"), false);
  assert.equal(repeatsBoardText("[Review spec](spec.md)", "[Review spec](spec.md)"), true);
  assert.equal(repeatsBoardText(" Review spec ", "Review spec"), true);
});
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

test("bare question URLs preserve sentence punctuation and balanced URL delimiters", () => {
  const text = "Preview https://preview.example.test:8483/. Or (http://docs.example.test/part_(two)?v=1), then [open](guide.md).";
  assert.deepEqual(parseBoardLinks(text), [
    { text: "Preview " },
    { text: "https://preview.example.test:8483/", href: "https://preview.example.test:8483/" },
    { text: ". Or (" },
    { text: "http://docs.example.test/part_(two)?v=1", href: "http://docs.example.test/part_(two)?v=1" },
    { text: "), then " },
    { text: "open", path: "guide.md" },
    { text: "." },
  ]);
  assert.equal(boardLinkLabels(text), text.replace("[open](guide.md)", "open"));
});

test("bare web links do not change Markdown destinations or literal code", () => {
  const text = "`https://code.example.test/` <https://web.example.test/page> [Read](https://docs.example.test/end.)";
  assert.deepEqual(parseBoardLinks(text).filter(({ href }) => href), [
    { text: "https://web.example.test/page", href: "https://web.example.test/page" },
    { text: "Read", href: "https://docs.example.test/end." },
  ]);
  assert.deepEqual(parseBoardLinks("https://user:pass@web.example.test/"), [{ text: "https://user:pass@web.example.test/" }]);
});

test("single-quoted bare URLs exclude the matching quote and preserve apostrophes inside URLs", () => {
  const text = "See 'https://docs.example.test/O'Brien/', https://docs.example.test/don't, and [exact](https://docs.example.test/end').";
  assert.deepEqual(parseBoardLinks(text), [
    { text: "See '" },
    { text: "https://docs.example.test/O'Brien/", href: "https://docs.example.test/O'Brien/" },
    { text: "', " },
    { text: "https://docs.example.test/don't", href: "https://docs.example.test/don't" },
    { text: ", and " },
    { text: "exact", href: "https://docs.example.test/end'" },
    { text: "." },
  ]);
});

test("question links recognize loopback addresses and leave ordinary web destinations external", () => {
  for (const href of ["http://127.0.0.1:19843/review", "http://127.1:19843/", "http://localhost:19843/",
    "https://preview.localhost./", "http://[::1]:19843/", "http://[::ffff:127.0.0.1]:19843/"]) {
    assert.equal(isLoopbackBoardUrl(href), true, href);
  }
  for (const href of ["https://preview.example.test:19843/", "https://localhost.example.test/", "https://127.docs.example.test/"]) {
    assert.equal(isLoopbackBoardUrl(href), false, href);
  }
});

test("malformed escaped links remain plain text", () => {
  const damaged = "[" + "\\".repeat(16_384);
  assert.deepEqual(parseBoardLinks(damaged), [{ text: damaged }]);
});

test("file links accept relative destinations and discard location hints", () => {
  assert.deepEqual(parseBoardLinks("[Draft](./docs/DESIGN.md:19:2#revision) [Code](file:///repo/main.ts#L42) [Note](/repo/note.txt:3)"), [
    { text: "Draft", path: "./docs/DESIGN.md" }, { text: " " },
    { text: "Code", path: "/repo/main.ts" }, { text: " " }, { text: "Note", path: "/repo/note.txt" },
  ]);
  assert.deepEqual(parseBoardLinks("[Literal](file:///repo/chapter%3A1.md) [External](https://example.org/path#section)"), [
    { text: "Literal", path: "/repo/chapter:1.md" }, { text: " " },
    { text: "External", href: "https://example.org/path#section" },
  ]);
});

test("code examples in board text stay literal", () => {
  const cases = [
    "`[example](file:///repo/example.md)` [Open](README.md)",
    "``show this ` [example](file:///repo/example.md)`` [Open](README.md)",
    "```[example](file:///repo/example.md)```\n[Open](README.md)",
    "```md\n[example](file:///repo/example.md)\n```\n[Open](README.md)",
    "~~~md\n[example](file:///repo/example.md)\n~~~~\n[Open](README.md)",
  ];
  for (const text of cases) {
    const parts = parseBoardLinks(text);
    assert.deepEqual(parts.filter(({ path, href }) => path || href), [{ text: "Open", path: "README.md" }]);
    assert.equal(boardLinkLabels(text), text.replace("[Open](README.md)", "Open"));
  }
  assert.equal(boardLinkLabels("```md\n[example](file:///repo/example.md)"), "```md\n[example](file:///repo/example.md)");
});

test("only an odd backslash run escapes an opening code delimiter", () => {
  const example = "`[Code example](example.md)`";
  for (const count of [0, 2, 4]) {
    const text = "\\".repeat(count) + example;
    assert.deepEqual(parseBoardLinks(text), [{ text }]);
  }
  for (const count of [1, 3]) {
    const text = "\\".repeat(count) + example;
    assert.deepEqual(parseBoardLinks(text).filter(({ path }) => path), [{ text: "Code example", path: "example.md" }]);
  }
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
  return { repo, worktree, outside, evidence, read, file, key };
}

test("previews repository files, linked worktrees, Git drafts and scoped evidence", async (t) => {
  const { repo, worktree, evidence, read, file } = await fixture(t);
  const designDir = join(repo, ".git", "agent-kit-design", `draft-${"a".repeat(24)}`);
  for (const name of ["PRODUCT.md", "DESIGN.md"]) {
    const draft = await file(join(designDir, name), "# Draft");
    assert.deepEqual(parseBoardLinks(`[Draft](${pathToFileURL(draft).href})`), [{ text: "Draft", path: draft }]);
    assert.deepEqual(await read(draft, worktree), { kind: "markdown", name, size: 7, text: "# Draft" });
  }
  const linked = await file(join(worktree, "review notes.txt"), "Review");
  assert.equal((await read(linked)).kind, "text");
  assert.deepEqual(await read("review notes.txt", worktree), { kind: "text", name: "review notes.txt", size: 6, text: "Review" });
  await assert.rejects(read("../repo-other/review.txt", worktree), /preview/i);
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
  const gif = Buffer.from("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7", "base64");
  assert.equal((await read(await file(join(repo, "sample.gif"), gif))).kind, "metadata");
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
  await symlink(safe, join(repo, "preview.key"));
  await symlink(outside, join(repo, "external-dir"));
  await symlink(safe, join(repo, "inside.txt"));
  await link(foreign, join(repo, "hardlink.txt"));
  assert.equal((await read(join(repo, "inside.txt"))).kind, "text");
  for (const name of ["keyboard.ts", "monkey.txt", "donkey-notes.md", "docs/hosts.yml"]) {
    assert.equal((await read(await file(join(repo, name), "safe"))).kind, name.endsWith(".md") ? "markdown" : "text");
  }
  const otherEvidence = await file(join(evidence, "other-draft", "note.txt"), "outside");
  const invalidPaths = [foreign, `${repo}/../repo-other/private.txt`, secret, otherEvidence, repo,
    await file(join(evidence, "credentials", "notes", "fixture.txt"), "secret"),
    join(repo, "hardlink.txt"), join(repo, "external.txt"), join(repo, "external-dir", "private.txt"), join(repo, "alias.txt"), join(repo, "preview.key"),
    await file(join(repo, "leaf.pem"), "secret"), await file(join(repo, "credentials", "notes.txt"), "secret"),
    await file(join(repo, ".ssh", "config"), "secret"), join(repo, ".git", "config")];
  for (const name of ["auth.json", ".credentials.json", ".config/gh/hosts.yml", ".netrc", ".npmrc",
    "id_ed25519.pub", "cert.p12", "Library/Keychains/login.keychain-db", "session.key"]) {
    invalidPaths.push(await file(join(repo, name), "secret"));
  }
  for (const path of invalidPaths) await assert.rejects(read(path), /preview/i, path);
  await assert.rejects(read(safe, repo, "a".repeat(64)), /preview/i);
});

test("Git internals are unavailable except direct paths to the two exact draft files", async (t) => {
  const { repo, worktree, read, file } = await fixture(t);
  const gitDir = join(repo, ".git");
  const drafts = join(gitDir, "agent-kit-design");
  const approved = await file(join(drafts, `draft-${"a".repeat(24)}`, "PRODUCT.md"), "# Product");
  const linkedDraft = join(drafts, `draft-${"b".repeat(24)}`);
  await mkdir(linkedDraft);
  await symlink(approved, join(linkedDraft, "PRODUCT.md"));
  await symlink(approved, join(repo, "draft-alias.md"));
  const nestedRepo = join(repo, "nested");
  const denied = [join(gitDir, "config"), join(worktree, ".git"), join(repo, "draft-alias.md"),
    join(linkedDraft, "PRODUCT.md"),
    await file(join(gitDir, "modules", "x", "config"), "nested module config"),
    await file(join(gitDir, "worktrees", "x", "config"), "worktree config"),
    await file(join(drafts, `draft-${"a".repeat(24)}`, "NOTES.md"), "sibling notes"),
    await file(join(drafts, `draft-${"g".repeat(24)}`, "DESIGN.md"), "non-hex draft"),
    await file(join(drafts, `draft-${"a".repeat(23)}`, "DESIGN.md"), "short draft"),
    await file(join(drafts, `draft-${"B".repeat(24)}`, "DESIGN.md"), "uppercase draft"),
    await file(join(nestedRepo, ".git", "agent-kit-design", `draft-${"a".repeat(24)}`, "DESIGN.md"), "other draft")];
  execFileSync("git", ["-C", nestedRepo, "init", "-q"], { stdio: "pipe" });
  for (const path of denied) await assert.rejects(read(path), /preview/i, path);
});

function previewWithHook(cwd: string, key: string, path: string, hook: string): unknown {
  const source = readFilePreview.replace("\ntry:\n    result = preview", `${hook}\ntry:\n    result = preview`);
  assert.notEqual(source, readFilePreview);
  return JSON.parse(execFileSync("python3", ["-I", "-B", "-c", source], {
    cwd, input: JSON.stringify({ repositoryKey: key, path, extraRoots: [] }), encoding: "utf8",
  }));
}

test("a worktree substituted immediately after Git verification grants no access", async (t) => {
  const { repo, worktree, outside, key, file } = await fixture(t);
  const path = await file(join(worktree, "review.txt"), "Original");
  await file(join(outside, "review.txt"), "Foreign");
  const hook = String.raw`
original_git_path = git_path
identity_reads = 0

def git_path(directory, *args):
    global identity_reads
    result = original_git_path(directory, *args)
    if args[-1] == '--git-common-dir':
        identity_reads += 1
        if identity_reads == 2:
            worktree = Path(${JSON.stringify(worktree)})
            worktree.rename(worktree.with_name('original-worktree'))
            worktree.symlink_to(${JSON.stringify(outside)}, target_is_directory=True)
    return result
`;
  assert.equal(previewWithHook(repo, key, path, hook), null);
});

test("a parent substituted between descriptor open and read fails closed", async (t) => {
  const { repo, outside, key, file } = await fixture(t);
  const parent = join(repo, "notes");
  const path = await file(join(parent, "review.txt"), "Original");
  await file(join(outside, "review.txt"), "Foreign");
  const hook = String.raw`
original_open = os.open

def racing_open(path, flags, *args, **kwargs):
    fd = original_open(path, flags, *args, **kwargs)
    if path == 'review.txt' and 'dir_fd' in kwargs:
        parent = Path(${JSON.stringify(parent)})
        parent.rename(Path(${JSON.stringify(join(dirname(repo), "moved-notes"))}))
        parent.symlink_to(${JSON.stringify(outside)}, target_is_directory=True)
    return fd

os.open = racing_open
`;
  assert.equal(previewWithHook(repo, key, path, hook), null);
});
