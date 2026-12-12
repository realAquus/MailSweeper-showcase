import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig, devices } from "@playwright/test";

// One throw-away data directory per test run. Workers inherit it via the environment.
process.env.MS_E2E_DIR ??= mkdtempSync(join(tmpdir(), "mailsweeper-e2e-"));
const dataDir = process.env.MS_E2E_DIR;
const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const port = Number(process.env.MS_E2E_PORT ?? 18766);

export default defineConfig({
  testDir: "e2e",
  fullyParallel: false,
  workers: 1,
  forbidOnly: !!process.env.CI,
  retries: 0,
  reporter: process.env.CI ? "list" : "line",
  use: {
    baseURL: `http://127.0.0.1:${port}`,
    trace: "off",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: {
    cwd: repoRoot,
    command: [
      `uv run mailsweeper --data-dir "${dataDir}/data" generate-mock --seed 42 --count 300`,
      `uv run mailsweeper --data-dir "${dataDir}/data" serve --port ${port} ` +
        `--token-file "${dataDir}/token" --ui-dir frontend/dist`,
    ].join(" && "),
    url: `http://127.0.0.1:${port}/`,
    reuseExistingServer: false,
    timeout: 120_000,
    stdout: "ignore",
    stderr: "pipe",
  },
});
