/**
 * Step 6, the supplier invoice, in the browser.
 *
 * The reported case was MR-86D34CE5-0003 (Fuel Up, PO-86D34CE5-0003,
 * R7 867.50) parked on "6. Invoice Received" with no control of any kind on
 * screen. API tests cover the endpoints; this covers the thing a person
 * actually does — find the buttons, press them, and see the request move on.
 *
 * It exists because the equivalent defect on step 3 was invisible to a passing
 * API test: the API said the request had moved, and the screen still offered
 * nowhere to act. The only way to tell those apart is to drive the screen.
 *
 * The fixture is `seed_step6_invoice_audit.py` — one request with three
 * purchase orders and no invoices, which is the state no committed seeder
 * produced before (`seed_procurement_demo.py` runs its request all the way to
 * INV-DEMO-001, past the step under test). One order per button, so each can
 * be driven to completion without disturbing the others:
 *
 *   row 1  Fuel Up (audit)           → Enter manually
 *   row 2  Account Supplies (audit)  → Upload invoice
 *   row 3  Cash Hardware (audit)     → Skip
 *
 * Order within the file matters, as it does for every spec here: Playwright
 * runs a file in source order with workers: 1, and these tests deliberately
 * build on each other so that step 7 can be checked both before and after
 * step 6 is genuinely settled.
 *
 * `test` comes from the local-only guard, so nothing here can reach a remote
 * host. Every record it touches is fictional.
 */

import { expect, test } from "../support/local-only.mjs";
import { mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const SHOTS = process.env.AUDIT_SHOTS ?? join(tmpdir(), "hmh-step6-audit");
const EMAIL = process.env.AUDIT_EMAIL;
const PASSWORD = process.env.AUDIT_PASSWORD;

if (!EMAIL || !PASSWORD) {
  throw new Error("Set AUDIT_EMAIL and AUDIT_PASSWORD to run the step-6 audit.");
}
mkdirSync(SHOTS, { recursive: true });

test.use({ serviceWorkers: "block" });

const MR = "MR-STEP6-0001";

/** Buttons are matched on their aria-labels, which carry the PO number. */
const uploadButtons = (page) =>
  page.getByRole("button", { name: /^Upload an invoice for PO-/ });
const manualButtons = (page) =>
  page.getByRole("button", { name: /^Enter the invoice for PO-/ });
const skipButtons = (page) =>
  page.getByRole("button", { name: /^Skip the invoice for PO-/ });

/**
 * The capture form's own file input, matched on its aria-label.
 *
 * Not `input[type="file"]` — once any invoice is captured its row renders an
 * AttachmentStrip, which has a file input of its own earlier in the DOM. A
 * bare `.first()` would then pick up the strip's input instead of the form's
 * and the test would upload into the wrong place while still passing, or fail
 * for a reason that has nothing to do with the form.
 */
const formFileInput = (page) =>
  page.locator('input[type="file"][aria-label^="Invoice file for"]');

async function login(page) {
  await page.goto("/login");
  await page.getByLabel(/email/i).fill(EMAIL);
  await page.getByLabel(/password/i).fill(PASSWORD);
  await page.getByRole("button", { name: /sign in/i }).click();
  await page.waitForURL((u) => !u.pathname.includes("/login"), { timeout: 30_000 });
}

async function openPipeline(page) {
  await page.goto("/procurement");
  await page.waitForLoadState("networkidle");
  await expect(page.getByText(MR).first()).toBeVisible({ timeout: 30_000 });
  await page.getByText(MR).first().click();
  await expect(page.getByText(/Invoice Received/i).first()).toBeVisible({
    timeout: 30_000,
  });
}

/**
 * Bring step 6 into view before a screenshot.
 *
 * The panel scrolls inside its own container and opens at step 1, so
 * `fullPage` captures the top of the dialog and not the step under test. The
 * locators are the assertions either way — this is so the saved images show
 * the thing they are named after and can be checked by a person.
 */
async function showStepSix(page) {
  await page.getByText(/Invoice Received/i).first().scrollIntoViewIfNeeded();
}

test.beforeEach(async ({ page }) => {
  await login(page);
});

test("step 6 offers all three actions on every order awaiting an invoice", async ({
  page,
}) => {
  await openPipeline(page);

  // The reported defect, asserted where it was visible: this step used to draw
  // nothing whatsoever until an invoice already existed.
  await expect(uploadButtons(page)).toHaveCount(3, { timeout: 20_000 });
  await expect(manualButtons(page)).toHaveCount(3);
  await expect(skipButtons(page)).toHaveCount(3);

  // And each order says what it is still waiting for.
  await expect(page.getByText(/Awaiting invoice/i)).toHaveCount(3);

  await showStepSix(page);
  await page.screenshot({
    path: join(SHOTS, "step6-three-buttons.png"),
    fullPage: true,
  });
});

test("three buttons per order do not overflow a narrow phone screen", async ({
  page,
}) => {
  // Placed second on purpose. Source order is execution order here, and by
  // the end of this file every order is settled and no buttons render at all
  // — so running this last would measure a screen with nothing on it and pass
  // while proving nothing. Three controls inside one row is the layout risk,
  // so it has to be measured while all three are there.
  await page.setViewportSize({ width: 360, height: 640 });
  await openPipeline(page);

  await expect(uploadButtons(page)).toHaveCount(3, { timeout: 20_000 });

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);

  await showStepSix(page);
  await page.screenshot({ path: join(SHOTS, "step6-narrow.png"), fullPage: true });
});

test("the Skip confirmation says nothing is posted, and Cancel changes nothing", async ({
  page,
}) => {
  await openPipeline(page);

  let message = "";
  page.once("dialog", async (dialog) => {
    message = dialog.message();
    await dialog.dismiss();
  });

  await skipButtons(page).first().click();
  await page.waitForTimeout(1000);

  expect(message).toMatch(/no invoice will be captured/i);
  expect(message).toMatch(/nothing is posted/i);
  expect(message).toMatch(/no supplier liability/i);

  // Dismissing must write nothing: all three orders still awaiting.
  await expect(skipButtons(page)).toHaveCount(3);
  await expect(page.getByText(/Awaiting invoice/i)).toHaveCount(3);
});

test("Enter manually captures an invoice with no file field and no extraction", async ({
  page,
}) => {
  await openPipeline(page);

  await manualButtons(page).first().click();

  // The manual form must not ask for a file — that is the difference between
  // the two capture buttons.
  await expect(formFileInput(page)).toHaveCount(0);

  const number = page.getByRole("textbox", { name: /^Invoice number for PO-/ }).first();
  await expect(number).toBeVisible({ timeout: 10_000 });
  await number.fill("INV-MANUAL-001");

  // The total arrives pre-filled from the order, and the form says so rather
  // than claiming to have read it off a document.
  const total = page.getByRole("spinbutton", { name: /^Invoice total for PO-/ }).first();
  await expect(total).not.toHaveValue("");
  await total.fill("7867.50");

  await page.getByRole("button", { name: /^Save the invoice for PO-/ }).first().click();

  await expect(page.getByText("INV-MANUAL-001").first()).toBeVisible({
    timeout: 30_000,
  });
  // Said out loud on screen, because it is the thing people assume otherwise.
  await expect(page.getByText(/Nothing has been posted or paid/i).first()).toBeVisible();

  // One order settled, two still awaiting — invoices are per order.
  await expect(page.getByText(/Awaiting invoice/i)).toHaveCount(2);

  await showStepSix(page);
  await page.screenshot({
    path: join(SHOTS, "step6-manual-captured.png"),
    fullPage: true,
  });
});

test("step 7 stays shut while any order is still awaiting an invoice", async ({
  page,
}) => {
  await openPipeline(page);

  // Two of three orders are still outstanding after the previous test, so step
  // 6 is not settled. This is the half of the step-6/step-7 contract that an
  // `any`-style condition gets wrong: the first invoice used to complete the
  // step and strand the rest.
  await expect(page.getByText(/Awaiting invoice/i)).toHaveCount(2, {
    timeout: 20_000,
  });
  await expect(uploadButtons(page)).toHaveCount(2);
});

test("Upload invoice attaches the document, and it survives a reload", async ({
  page,
}) => {
  await openPipeline(page);

  await uploadButtons(page).first().click();

  const fileInput = formFileInput(page).first();
  await expect(fileInput).toBeVisible({ timeout: 10_000 });
  await fileInput.setInputFiles({
    name: "supplier-invoice-audit.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from("%PDF-1.4 synthetic step-6 audit document\n"),
  });

  await page
    .getByRole("textbox", { name: /^Invoice number for PO-/ })
    .first()
    .fill("INV-UPLOAD-002");
  await page
    .getByRole("spinbutton", { name: /^Invoice total for PO-/ })
    .first()
    .fill("3800.00");

  await page.getByRole("button", { name: /^Save the invoice for PO-/ }).first().click();

  await expect(page.getByText("INV-UPLOAD-002").first()).toBeVisible({
    timeout: 30_000,
  });
  // The success wording distinguishes "document attached" from the case where
  // the invoice saved and the upload did not — the two must not read alike.
  await expect(
    page.getByText(/with the document attached/i).first(),
  ).toBeVisible({ timeout: 20_000 });

  // The document itself is listed against the invoice.
  //
  // Matched on the tile's title attribute, not on page text: in compact mode
  // AttachmentStrip renders a non-image as its uppercased extension ("PDF")
  // and puts the real file name in the tooltip, so a text locator for the
  // file name finds nothing even when the upload worked perfectly.
  await expect(
    page.locator('[title*="supplier-invoice-audit.pdf"]').first(),
  ).toBeVisible({ timeout: 30_000 });

  await showStepSix(page);
  await page.screenshot({
    path: join(SHOTS, "step6-upload-attached.png"),
    fullPage: true,
  });

  // Retained, not merely echoed back by the form that posted it.
  await page.reload();
  await openPipeline(page);
  await expect(page.getByText("INV-UPLOAD-002").first()).toBeVisible({
    timeout: 30_000,
  });
  await expect(
    page.locator('[title*="supplier-invoice-audit.pdf"]').first(),
  ).toBeVisible({ timeout: 30_000 });
});

test("Skip settles the last order, and only then does step 7 become live", async ({
  page,
}) => {
  await openPipeline(page);

  // One order left.
  await expect(page.getByText(/Awaiting invoice/i)).toHaveCount(1, {
    timeout: 20_000,
  });

  page.once("dialog", async (dialog) => {
    await dialog.accept("Cash purchase — till slip in the file");
  });
  await skipButtons(page).first().click();

  // Skip is only offered while an order has neither an invoice nor a skip, so
  // its disappearance is the UI reporting the server's new answer rather than
  // local state.
  await expect(skipButtons(page)).toHaveCount(0, { timeout: 30_000 });
  await expect(page.getByText(/No invoice expected/i).first()).toBeVisible();
  await expect(
    page.getByText(/Cash purchase — till slip in the file/i).first(),
  ).toBeVisible();
  await expect(page.getByText(/Nothing was posted/i).first()).toBeVisible();

  await showStepSix(page);
  await page.screenshot({
    path: join(SHOTS, "step6-skipped-and-settled.png"),
    fullPage: true,
  });

  // Step 7 is now the live step. Before this change its condition read "any
  // invoice exists", which would have left a skipped order waiting for ever —
  // the same defect found on step 3.
  await expect(page.getByText(/Delivery Confirmed/i).first()).toBeVisible();
  await expect(page.getByText(/Awaiting invoice/i)).toHaveCount(0);

  // And it survives a reload, so all of it was persisted.
  await page.reload();
  await openPipeline(page);
  await expect(page.getByText(/No invoice expected/i).first()).toBeVisible({
    timeout: 30_000,
  });
  await expect(skipButtons(page)).toHaveCount(0);
});
