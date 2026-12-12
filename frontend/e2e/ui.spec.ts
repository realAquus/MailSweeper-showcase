import { readFileSync } from "node:fs";
import { join } from "node:path";
import { expect, type Page, test } from "@playwright/test";

const token = (): string => readFileSync(join(process.env.MS_E2E_DIR ?? "", "token"), "utf8").trim();

async function refreshMailbox(page: Page): Promise<void> {
  const button = page.getByRole("button", { name: /^Refresh/ });
  await button.click();
  await expect(button).toHaveText("Refresh");
  await expect(page.getByRole("button", { name: "Create plan (0)" })).toBeVisible();
}

async function selectAllShown(page: Page): Promise<void> {
  await page.getByRole("button", { name: "Select all shown" }).click();
  await expect(page.getByRole("button", { name: /^Create plan \([1-9]\d*\)/ })).toBeEnabled();
}

async function openWithToken(page: Page): Promise<void> {
  await page.goto(`/#token=${token()}`);
  // The token leaves the address bar right away.
  await expect(page).toHaveURL(/\/$/);
}

test.describe.configure({ mode: "serial" });

test("without a token the UI explains how to start", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByRole("alert")).toContainText("No session token");
});

test("the API refuses requests without the session token", async ({ request, baseURL }) => {
  const anonymous = await request.get("/api/status");
  expect(anonymous.status()).toBe(401);

  const wrong = await request.get("/api/status", { headers: { Authorization: "Bearer wrong" } });
  expect(wrong.status()).toBe(401);

  const crossSite = await request.post("/api/refresh", {
    headers: {
      Authorization: `Bearer ${token()}`,
      Origin: "http://attacker.example",
      "Content-Type": "application/json",
    },
    data: {},
  });
  expect(crossSite.status()).toBe(403);

  const page = await request.get(baseURL ?? "/");
  expect(page.headers()["content-security-policy"]).toContain("frame-ancestors 'none'");
});

test("review, plan, export, move and roll back", async ({ page }) => {
  const consoleErrors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text());
  });

  await openWithToken(page);
  await expect(page.getByRole("status")).toContainText("No mailbox data yet");

  // Sync (read-only) and classify with the offline stage 2 provider.
  await refreshMailbox(page);
  await expect(page.getByText(/mock - [\d,]+ messages/)).toBeVisible();
  await expect(page.getByRole("button", { name: /^Cleanup proposals/ })).toHaveAttribute(
    "aria-pressed",
    "true",
  );

  // Protected clusters cannot be selected.
  await page.getByRole("button", { name: /^Protected/ }).click();
  await expect(page.getByText("Protected clusters are never moved")).toBeVisible();
  await expect(page.getByRole("checkbox", { name: /^Select / })).toHaveCount(0);

  // Plan every cleanup proposal.
  await page.getByRole("button", { name: /^Cleanup proposals/ }).click();
  await selectAllShown(page);
  await page.getByRole("button", { name: /^Create plan/ }).click();
  const plan = page.getByLabel("Plan 1");
  await expect(plan).toContainText("Plan 1:");
  const code = (await plan.locator("code").first().innerText()).trim();
  expect(code).toMatch(/^[0-9a-f]{8}$/);

  // Dry run changes nothing.
  await plan.getByRole("button", { name: "Dry run" }).click();
  await expect(plan.getByRole("status")).toContainText("Nothing was changed");

  // The move button stays disabled until the code is typed exactly.
  const move = plan.getByRole("button", { name: "Move messages" });
  await expect(move).toBeDisabled();
  await plan.getByLabel("Type the confirmation code").fill("00000000");
  await expect(move).toBeDisabled();
  await plan.getByLabel("Type the confirmation code").fill(code);
  await expect(move).toBeEnabled();

  // Receipts are not exported yet, so the server refuses.
  await move.click();
  await expect(page.getByRole("alert")).toContainText("export-receipts");
  await page.getByRole("button", { name: "Dismiss" }).click();

  // Export receipts, then move.
  await page.getByRole("tab", { name: /^Receipts/ }).click();
  await page.getByRole("button", { name: "Export PDFs" }).click();
  await expect(page.getByRole("status")).toContainText("PDFs written");
  await expect(page.locator("td", { hasText: /\.pdf$/ }).first()).toBeVisible();

  // Back to the plan: the typed code is still there.
  await page.getByRole("tab", { name: "Cluster review" }).click();
  await move.click();
  await expect(plan.getByRole("status")).toContainText(/Batch 1: \d+ messages moved/);

  // Roll the batch back from the UI.
  await page.getByRole("tab", { name: "Rollback history" }).click();
  await expect(page.getByTestId("batch-1-status")).toHaveText("Done");
  await page.getByRole("button", { name: "Roll back" }).click();
  await page.getByRole("button", { name: "Confirm rollback" }).click();
  const history = page.getByRole("tabpanel", { name: "Rollback history" });
  await expect(history.getByRole("status")).toContainText("messages moved back, 0 not found");
  await expect(page.getByTestId("batch-1-status")).toHaveText("Rolled back");

  expect(consoleErrors.filter((e) => !e.includes("409"))).toEqual([]);
});

test("a second plan is executed from the plan panel", async ({ page }) => {
  await openWithToken(page);
  await expect(page.getByText(/mock - [\d,]+ messages/)).toBeVisible();
  await refreshMailbox(page);
  await selectAllShown(page);
  await page.getByRole("button", { name: /^Create plan/ }).click();
  const plan = page.getByLabel("Plan 2");
  const code = (await plan.locator("code").first().innerText()).trim();
  await plan.getByLabel("Type the confirmation code").fill(code);
  await plan.getByRole("button", { name: "Move messages" }).click();
  await expect(plan.getByRole("status")).toContainText(/Batch 2: \d+ messages moved/);

  await page.getByRole("tab", { name: "Rollback history" }).click();
  await expect(page.getByTestId("batch-2-status")).toHaveText("Done");
  await expect(page.getByRole("cell", { name: "Passed" }).first()).toBeVisible();
});
