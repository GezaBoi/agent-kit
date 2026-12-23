import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { delimiter, join } from "node:path";
import { fileURLToPath } from "node:url";

const server = fileURLToPath(new URL(".", import.meta.url));
const guard = fileURLToPath(new URL("../../../tests/fixtures/no-live-paseo/", import.meta.url));
const root = mkdtempSync(join(tmpdir(), "work-board-test-isolation-"));
const violation = join(root, "paseo-violation");

try {
  const env = Object.fromEntries(Object.entries(process.env)
    .filter(([key]) => !/^(PASEO_|AGENT_KIT_|HEAVY_|PR_WATCH_)/.test(key)));
  Object.assign(env, {
    HOME: root,
    XDG_CONFIG_HOME: join(root, "config"),
    XDG_DATA_HOME: join(root, "data"),
    XDG_STATE_HOME: join(root, "state"),
    XDG_RUNTIME_DIR: join(root, "runtime"),
    PASEO_HOME: join(root, "paseo"),
    CODEX_HOME: join(root, "codex"),
    CLAUDE_CONFIG_DIR: join(root, "claude"),
    PATH: [guard, process.env.PATH].join(delimiter),
    TEST_PASEO_VIOLATION: violation,
  });
  if (process.env.AGENT_KIT_PYTHON) env.AGENT_KIT_PYTHON = process.env.AGENT_KIT_PYTHON;
  const files = readdirSync(server).filter((file) => file.endsWith(".test.ts"))
    .map((file) => join(server, file));
  const result = spawnSync(process.execPath, [
    "--import", "tsx", "--test", "--test-reporter=dot", ...process.argv.slice(2), ...files,
  ], { env, stdio: "inherit" });
  if (result.error) throw result.error;
  if (existsSync(violation)) throw new Error("Unexpected Paseo CLI call. Install a fixture stub.");
  process.exitCode = result.status ?? 1;
} finally {
  rmSync(root, { recursive: true, force: true });
}
