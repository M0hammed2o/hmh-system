/**
 * The money position tab, and the purchase orders panel in the proof pack.
 *
 * What these two screens are for is a counting problem, not a layout one. A
 * rand spent on cement is committed on an order, invoiced by the supplier and
 * paid from the bank — three stages, one rand. Any screen that puts those
 * three figures in a row of equal tiles invites the reader to add them, and
 * adding them reports three times the spend. So the assertions here are about
 * what the screen must *not* let a reader do: there is no total expenditure
 * figure anywhere on it, and the warning that the stages are not addends is
 * on the page in words.
 *
 * Runs against the local audit stack on the throwaway `hmh_audit` database.
 * `test` comes from the local-only guard, so nothing here can reach a remote
 * backend. Screenshots are written outside the repository — a screenshot of
 * procurement data must never be committable.
 */

import { expect, test } from "../support/local-only.mjs";
import { mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const SHOTS = process.env.EXT_AUDIT_SHOTS ?? join(tmpdir(), "hmh-money-position-audit");
const EMAIL = process.env.AUDIT_EMAIL;
const PASSWORD = process.env.AUDIT_PASSWORD;
const PROJECT = process.env.AUDIT_EXTERNAL_PROJECT ?? "External Procurement Audit";

if (!EMAIL || !PASSWORD) {
  throw new Error("Set AUDIT_EMAIL and AUDIT_PASSWORD to run the money position audit.");
}
mkdirSync(SHOTS, { recursive: true });

test.use({ serviceWorkers: "block" });

async function login(page) {
  await page.goto("/login");
  await page.getByLabel(/email/i).fill(EMAIL);
  await page.getByLabel(/password/i).fill(PASSWORD);
  await page.getByRole("button", { name: /sign in/i }).click();
  await page.waitForURL((u) => !u.pathname.includes("/login"), { timeout: 30_000 });
}

async function openMoneyPosition(page) {
  await page.goto("/reconciliation/external");
  await page.waitForLoadState("networkidle");
  await page.getByLabel(/^Project$/).selectOption({ label: PROJECT });
  await expect(page.getByRole("button", { name: /Capture an external supplier invoice/ })).toBeEnabled({
    timeout: 30_000,
  });
  await page.getByRole("button", { name: /^Money position/ }).click();
  // The panel fetches its own report; wait for a stage rather than a spinner.
  await expect(page.getByRole("heading", { name: /^Committed$/ })).toBeVisible({
    timeout: 30_000,
  });
}

test("the money position tab is reachable from the external procurement screen", async ({
  page,
}) => {
  await login(page);
  await page.goto("/reconciliation/external");
  await page.waitForLoadState("networkidle");
  await expect(page.getByRole("button", { name: /^Money position/ })).toBeVisible();
});

test("every lifecycle stage is shown separately, with where its figure comes from", async ({
  page,
}) => {
  await login(page);
  await openMoneyPosition(page);

  for (const stage of [
    "Committed",
    "Invoiced",
    "Paid",
    "Outstanding commitment",
    "Outstanding liability",
  ]) {
    await expect(page.getByRole("heading", { name: stage, exact: true })).toBeVisible();
  }

  // Each stage names its source, so a reader can tell invoiced-from-headers
  // from received-from-deliveries without opening the code.
  await expect(page.getByText(/from purchase orders/i)).toBeVisible();
  await expect(page.getByText(/from invoice headers/i)).toBeVisible();
  await expect(page.getByText(/from approved payments/i)).toBeVisible();

  await page.screenshot({
    path: join(SHOTS, "money-position.png"),
    fullPage: true,
  });
});

test("the stages carry the warning that they are not added together", async ({ page }) => {
  await login(page);
  await openMoneyPosition(page);
  await expect(page.getByText(/These stages are not added together/i)).toBeVisible();
});

test("no total expenditure figure appears anywhere on the screen", async ({ page }) => {
  await login(page);
  await openMoneyPosition(page);

  // The whole point of the report. If a later change adds a convenience
  // total, this fails rather than the client quietly reading a number that is
  // two to three times the real spend.
  await expect(page.getByText(/total (project )?expenditure/i)).toHaveCount(0);
  await expect(page.getByText(/total spend/i)).toHaveCount(0);
});

test("VAT basis is stated on every stage so inclusive and exclusive cannot be mixed", async ({
  page,
}) => {
  await login(page);
  await openMoneyPosition(page);

  // Five stages, each badged excl VAT or incl VAT.
  const badges = page.getByText(/^(excl|incl) VAT$/i);
  expect(await badges.count()).toBeGreaterThanOrEqual(5);
  await expect(page.getByText(/VAT/).first()).toBeVisible();
});

test("the purchase orders panel is in the invoice proof pack", async ({ page }) => {
  await login(page);

  // Reach the pack through the invoice list, the way a person does, rather
  // than by constructing a URL.
  await page.goto("/reconciliation/proof-packs");
  await page.waitForLoadState("networkidle");
  const proofButton = page.getByRole("button", { name: /View Proof Pack/i }).first();
  await expect(proofButton).toBeVisible({ timeout: 30_000 });
  await proofButton.click();
  await page.waitForLoadState("networkidle");

  await expect(page.getByRole("heading", { name: /^Purchase orders$/ })).toBeVisible({
    timeout: 30_000,
  });
  await expect(
    page.getByLabel(/Search for purchase orders this invoice quotes/i),
  ).toBeVisible();
});

test("the money position reads at phone width without sideways page scroll", async ({
  page,
}) => {
  await page.setViewportSize({ width: 360, height: 640 });
  await login(page);
  await openMoneyPosition(page);

  // The stage cards have a 220px minimum and wrap; the BOQ table scrolls
  // inside its own container. Neither may push the page sideways.
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);

  await page.screenshot({
    path: join(SHOTS, "money-position-360.png"),
    fullPage: true,
  });
});
