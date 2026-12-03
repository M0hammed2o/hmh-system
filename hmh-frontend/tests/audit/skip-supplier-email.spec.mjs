/**
 * Skipping the supplier email, in the browser.
 *
 * The reported case was MR-86D34CE5-0003: the supplier had quoted and the
 * request still read "3. Email to Supplier". API tests cover the endpoint; this
 * covers the thing a person actually does — find the button, press it, and see
 * the request move on.
 *
 * Runs against the local demo stack on synthetic records only. The fixture is
 * `seed_procurement_demo.py`, whose MR-DEMO-001 is an approved request with no
 * email log, which is exactly the state that parks a request on step 3. `test`
 * comes from the local-only guard, so nothing here can reach a remote host —
 * no real supplier can be emailed by this spec.
 */

import { expect, test } from "../support/local-only.mjs";
import { mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const SHOTS = process.env.AUDIT_SHOTS ?? join(tmpdir(), "hmh-skip-email-audit");
const EMAIL = process.env.AUDIT_EMAIL;
const PASSWORD = process.env.AUDIT_PASSWORD;

if (!EMAIL || !PASSWORD) {
  throw new Error("Set AUDIT_EMAIL and AUDIT_PASSWORD to run the skip-email audit.");
}
mkdirSync(SHOTS, { recursive: true });

test.use({ serviceWorkers: "block" });

const MR = "MR-DEMO-001";

async function login(page) {
  await page.goto("/login");
  await page.getByLabel(/email/i).fill(EMAIL);
  await page.getByLabel(/password/i).fill(PASSWORD);
  await page.getByRole("button", { name: /sign in/i }).click();
  await page.waitForURL((u) => !u.pathname.includes("/login"), { timeout: 30_000 });
}

/** Open the pipeline for the demo request. */
async function openPipeline(page) {
  await page.goto("/procurement");
  await page.waitForLoadState("networkidle");
  await expect(page.getByText(MR).first()).toBeVisible({ timeout: 30_000 });
  await page.getByText(MR).first().click();
  // The pipeline lists all seven steps; wait for the email step specifically.
  await expect(page.getByText(/Email to Supplier/i).first()).toBeVisible({
    timeout: 30_000,
  });
}

test.beforeEach(async ({ page }) => {
  await login(page);
});

test("step 3 offers Skip Email beside Resend Email", async ({ page }) => {
  await openPipeline(page);

  const skip = page.getByRole("button", { name: /^Skip Email$/ }).first();
  await expect(skip).toBeVisible({ timeout: 20_000 });
  await expect(
    page.getByRole("button", { name: /Resend Email/i }).first(),
  ).toBeVisible();

  await page.screenshot({
    path: join(SHOTS, "step3-skip-button.png"),
    fullPage: true,
  });
});

test("the confirmation says what skipping does, and Cancel changes nothing", async ({
  page,
}) => {
  await openPipeline(page);

  let message = "";
  // Cancel the prompt: window.prompt returning null must abort.
  page.once("dialog", async (dialog) => {
    message = dialog.message();
    await dialog.dismiss();
  });

  await page.getByRole("button", { name: /^Skip Email$/ }).first().click();
  await page.waitForTimeout(1000);

  expect(message).toContain("Skip the supplier email");
  expect(message).toMatch(/recorded as skipped, never as sent/i);

  // Still on step 3, still offering to skip — nothing was written.
  await expect(
    page.getByRole("button", { name: /^Skip Email$/ }).first(),
  ).toBeVisible();
});

test("skipping moves the request off step 3 without sending an email", async ({
  page,
}) => {
  await openPipeline(page);

  // Accept the prompt with a reason, the way a person would.
  page.once("dialog", async (dialog) => {
    await dialog.accept("Phoned the supplier instead");
  });

  await page.getByRole("button", { name: /^Skip Email$/ }).first().click();

  // The step reloads from the server. Skip Email is only offered while the
  // supplier has not been contacted and the step has not been skipped, so its
  // disappearance is the UI reporting the server's new answer rather than
  // local state.
  await expect(
    page.getByRole("button", { name: /^Skip Email$/ }),
  ).toHaveCount(0, { timeout: 30_000 });

  await page.screenshot({
    path: join(SHOTS, "step3-after-skip.png"),
    fullPage: true,
  });

  // And the quotation step is now reachable: its manual entry box is gated on
  // step 4 no longer being WAITING, which is precisely what was blocked.
  await expect(
    page.getByRole("button", { name: /Record Quote/i }).first(),
  ).toBeVisible({ timeout: 30_000 });
});

test("the skip survives a reload, so it was persisted and not just local state", async ({
  page,
}) => {
  await openPipeline(page);

  const skip = page.getByRole("button", { name: /^Skip Email$/ });
  // Either this spec ran first and the skip is already recorded, or it has not
  // been — both are valid starting points, so record which and assert
  // accordingly rather than depending on file order.
  const offeredBefore = await skip.count();
  if (offeredBefore > 0) {
    page.once("dialog", async (dialog) => {
      await dialog.accept("");
    });
    await skip.first().click();
    await expect(skip).toHaveCount(0, { timeout: 30_000 });
  }

  await page.reload();
  await openPipeline(page);

  await expect(page.getByRole("button", { name: /^Skip Email$/ })).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: /Record Quote/i }).first(),
  ).toBeVisible({ timeout: 30_000 });
});
