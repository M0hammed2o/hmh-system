/**
 * External procurement in the browser: capture, match, line-match, and the
 * material position.
 *
 * The case this covers: the client buys material outside the system, the
 * paperwork arrives afterwards in no particular order, and before this there
 * was no screen on which an invoice and a delivery note with no purchase
 * order between them could be related at all.
 *
 * Runs against the local audit stack, seeded by
 * hmh-backend/scripts/seed_external_procurement_audit.py. `test` comes from
 * the local-only guard, so nothing here can reach a remote host. Screenshots
 * are written outside the repository, because a screenshot of real
 * procurement data must never be committed and a path inside docs/ is one
 * careless `git add -A` from being.
 */

import { expect, test } from "../support/local-only.mjs";
import { mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const SHOTS = process.env.EXT_AUDIT_SHOTS ?? join(tmpdir(), "hmh-external-procurement-audit");
const EMAIL = process.env.AUDIT_EMAIL;
const PASSWORD = process.env.AUDIT_PASSWORD;
const PROJECT = process.env.AUDIT_EXTERNAL_PROJECT ?? "External Procurement Audit";

if (!EMAIL || !PASSWORD) {
  throw new Error(
    "Set AUDIT_EMAIL and AUDIT_PASSWORD to run the external procurement audit.",
  );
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

async function openExternal(page) {
  await page.goto("/reconciliation/external");
  await page.waitForLoadState("networkidle");
  await page.getByLabel(/^Project$/).selectOption({ label: PROJECT });
  // The tab counts only settle once the project's data has loaded.
  await expect(page.getByRole("button", { name: /Capture an external supplier invoice/ }))
    .toBeEnabled({ timeout: 30_000 });
  await page.waitForLoadState("networkidle");
}

/** Raise the proposals. Idempotent, so running it twice is harmless. */
async function searchAgain(page) {
  await page.getByRole("button", { name: /Search again for matches/ }).click();
  await page.waitForLoadState("networkidle");
}

test.beforeEach(async ({ page }) => {
  await login(page);
});

test("the four capture entry points are on the screen", async ({ page }) => {
  await openExternal(page);
  await page.screenshot({ path: `${SHOTS}/01-landing.png`, fullPage: true });

  // A straightforward external purchase must not need a purchase order
  // raised first, so each of these is one click from the landing screen.
  for (const name of [
    /Capture an external supplier invoice/, /Record a supplier credit note/, /Reconcile a supplier statement/,
    /Search again for matches/,
  ]) {
    await expect(page.getByRole("button", { name })).toBeVisible();
  }
});

test("an explicit cross-reference links itself and a resemblance does not",
  async ({ page }) => {
    await openExternal(page);
    await searchAgain(page);

    // Invoice 40156 quotes "delivery note 40258" in its notes. That is a
    // fact read off the paper, so it is linked automatically.
    await page.getByRole("button", { name: /Suggested matches/ }).click();
    await page.screenshot({ path: `${SHOTS}/02-suggested.png`, fullPage: true });

    // 40157 quotes nothing. Same supplier, same site, invoiced the day after
    // a delivery — a real candidate on circumstance alone, which must be
    // proposed for a decision rather than confirmed.
    // Wait for the queue to render at all before asking about one card in it.
    // The rematch returns, then the component fetches the proposals, and that
    // second request can land after `networkidle` has already settled -- so
    // asserting straight away tests the fetch rather than the matcher. The
    // assertion itself is unchanged: this card, specifically, must be there.
    await expect(page.locator("article").first()).toBeVisible({ timeout: 30_000 });

    const proposal = page.locator("article", { hasText: "40157" }).first();
    await expect(proposal).toBeVisible({ timeout: 30_000 });
    await expect(proposal.getByRole("button", { name: /^Confirm match/ })).toBeVisible();
    await expect(proposal.getByRole("button", { name: /^Reject match/ })).toBeVisible();

    // Every signal and its weight is on the card: a proposal nobody can
    // check is not reviewable.
    await expect(proposal.getByText(/\+0\.\d\d/).first()).toBeVisible();
  });

test("line matching pairs descriptions that differ in case and punctuation",
  async ({ page }) => {
    await openExternal(page);
    await searchAgain(page);
    await page.getByRole("button", { name: /Suggested matches/ }).click();

    const card = page.locator("article", { hasText: "40157" }).first();
    await card.getByRole("button", { name: /^Match lines/ }).click();

    const dialog = page.getByRole("dialog", { name: /Match invoice lines/ });
    await expect(dialog).toBeVisible();
    await page.screenshot({ path: `${SHOTS}/03-line-match.png`, fullPage: true });

    // The invoice says "River Sand", the delivery note says "River sand".
    // A matcher that only handles exact strings is no use on real paperwork.
    await expect(dialog.getByText(/River [Ss]and/).first()).toBeVisible();
    await expect(dialog.getByText(/% alike/).first()).toBeVisible();
    await dialog.getByRole("button", { name: /^Cancel$/ }).click();
  });

test("a partial delivery caps the suggested quantity at what arrived",
  async ({ page }) => {
    await openExternal(page);
    await searchAgain(page);
    await page.getByRole("button", { name: /Suggested matches/ }).click();

    // 86100 invoiced 100 bags; delivery note 90220 brought 40. Accepting the
    // suggestion as-is must not be able to create an over-allocation, so the
    // figure offered is 40 and the card says why.
    const card = page.locator("article", { hasText: "86100" }).first();
    await card.getByRole("button", { name: /^Match lines/ }).click();

    const dialog = page.getByRole("dialog", { name: /Match invoice lines/ });
    await expect(dialog.getByText(/Invoiced 100 against 40 delivered/)).toBeVisible();
    await expect(dialog.locator('input[inputmode="decimal"]').first()).toHaveValue("40");
    await page.screenshot({ path: `${SHOTS}/04-partial-delivery.png`, fullPage: true });
    await dialog.getByRole("button", { name: /^Cancel$/ }).click();
  });

test("an unbilled delivery note is listed and shows as unbilled material",
  async ({ page }) => {
    await openExternal(page);

    await page.getByRole("button", { name: /Unmatched delivery notes/ }).click();
    await expect(page.getByText("90114")).toBeVisible();
    await page.screenshot({ path: `${SHOTS}/05-unmatched-deliveries.png`, fullPage: true });

    // The same exposure from the other direction: material received that
    // nobody has billed is cost the project does not yet know it has.
    await page.getByRole("button", { name: /Material position/ }).click();
    await expect(page.getByText(/Received, not yet billed/)).toBeVisible();
    await expect(page.getByRole("columnheader", { name: /Unbilled/ })).toBeVisible();
    await page.screenshot({ path: `${SHOTS}/06-material-position.png`, fullPage: true });
  });

test("the material position reports returned material from the credit note",
  async ({ page }) => {
    await openExternal(page);
    await page.getByRole("button", { name: /Material position/ }).click();

    const row = page.locator("tr", { hasText: /Cement/ }).first();
    await expect(row).toBeVisible();
    // CN-0007 returned 12 bags. A credit note is the only record that
    // material went back, and it must show as returned rather than silently
    // reducing what was delivered.
    await expect(page.getByRole("columnheader", { name: /Returned/ })).toBeVisible();
    await expect(row.getByText("12 bag")).toBeVisible();
  });

test("capturing an external invoice needs no purchase order", async ({ page }) => {
  await openExternal(page);
  await page.getByRole("button", { name: /Capture an external supplier invoice/ }).click();

  const dialog = page.getByRole("dialog", { name: /Capture an external invoice/ });
  await expect(dialog).toBeVisible();
  // Nothing on this form asks for a purchase order, quotation, material
  // request or requisition, which is the whole point.
  await expect(dialog.getByText(/No purchase order, quotation or material request/))
    .toBeVisible();

  const unique = `AUDIT-${Date.now()}`;
  await dialog.getByLabel(/^Supplier$/).selectOption({ label: "Audit Readymix Supplies" });
  await dialog.getByLabel(/^Invoice number$/).fill(unique);
  await dialog.getByLabel(/^Invoice total including VAT$/).fill("1150.00");
  await dialog.getByLabel(/Description, as the supplier printed it/).first()
    .fill("Audit cement 50kg");
  await dialog.getByLabel(/^Quantity$/).first().fill("10");
  await dialog.getByLabel(/^Rate excl VAT$/).first().fill("100");
  await page.screenshot({ path: `${SHOTS}/07-capture-invoice.png`, fullPage: true });

  // The running total sits beside the header figure so a disagreement is
  // visible before saving, and the header is never written from the lines.
  await expect(dialog.getByText(/The lines add up to the header total/)).toBeVisible();

  await dialog.getByRole("button", { name: /^Capture invoice$/ }).click();
  await expect(page.getByRole("dialog", { name: new RegExp(`Invoice ${unique} captured`) }))
    .toBeVisible({ timeout: 30_000 });
  // The search for delivery notes happened as part of the save, not on a
  // second screen the user has to find.
  await expect(page.getByText(/delivery note/i).first()).toBeVisible();
  await page.screenshot({ path: `${SHOTS}/08-captured.png`, fullPage: true });
  await page.getByRole("button", { name: /^Done$/ }).click();
});

test("a material line with no figures is refused before saving", async ({ page }) => {
  await openExternal(page);
  await page.getByRole("button", { name: /Capture an external supplier invoice/ }).click();
  const dialog = page.getByRole("dialog", { name: /Capture an external invoice/ });

  await dialog.getByLabel(/^Supplier$/).selectOption({ label: "Audit Readymix Supplies" });
  await dialog.getByLabel(/^Invoice number$/).fill(`AUDIT-BAD-${Date.now()}`);
  await dialog.getByLabel(/^Invoice total including VAT$/).fill("500.00");
  // A description and nothing else. A zero in BOQ expenditure is worse than
  // a refusal, so the form says what to do instead.
  await dialog.getByLabel(/Description, as the supplier printed it/).first()
    .fill("Something, no figures");

  await expect(dialog.getByText(/neither a quantity nor an amount/)).toBeVisible();
  await expect(dialog.getByRole("button", { name: /^Capture invoice$/ })).toBeDisabled();
  await page.screenshot({ path: `${SHOTS}/09-incomplete-line.png`, fullPage: true });
  await dialog.getByRole("button", { name: /^Cancel$/ }).click();
});

test("a statement reconciliation creates nothing", async ({ page }) => {
  await openExternal(page);
  await page.getByRole("button", { name: /Reconcile a supplier statement/ }).click();

  const dialog = page.getByRole("dialog", { name: /Reconcile a supplier statement/ });
  await expect(dialog.getByText(/Nothing is created, changed or marked as paid/))
    .toBeVisible();

  await dialog.getByLabel(/^Supplier$/).selectOption({ label: "Audit Readymix Supplies" });
  // One line this system holds and one it has never seen. The second is the
  // finding worth having: an uncaptured invoice is a cost nobody knows about.
  await dialog.getByLabel(/^Statement lines$/).fill(
    "Tax Invoice 40156\t5 750.00\nTax Invoice 99999\t2 400.00\nTOTAL DUE\t8 150.00",
  );
  await expect(dialog.getByText(/2 line\(s\) read/)).toBeVisible();

  await dialog.getByRole("button", { name: /^Compare$/ }).click();
  await expect(dialog.getByText(/Recorded here/)).toBeVisible({ timeout: 30_000 });
  await expect(dialog.getByText(/Not recorded here/)).toBeVisible();
  await expect(dialog.getByText(/posting one would double every line/)).toBeVisible();
  await page.screenshot({ path: `${SHOTS}/10-statement.png`, fullPage: true });
  // Two controls are named Close: the dialog's X and the footer button.
  await dialog.getByRole("button", { name: /^Close$/ }).last().click();
});

test("the shortcuts from the invoice and delivery screens reach this one",
  async ({ page }) => {
    // Somebody holding an invoice for externally bought material lands on
    // Invoice Reconciliation first, and that screen is built around a
    // purchase order it does not have.
    // /reconciliation is the purchase-order reconciliation list; the proof
    // pack screen that carries the shortcut is /reconciliation/proof-packs.
    await page.goto("/reconciliation/proof-packs");
    await page.waitForLoadState("networkidle");
    await page.getByRole("link", { name: /Bought outside the system/ }).click();
    await expect(page.getByRole("heading", { name: /External procurement/ })).toBeVisible();

    await page.goto("/deliveries");
    await page.waitForLoadState("networkidle");
    await page.getByRole("link", { name: /Match delivery notes to supplier invoices/ })
      .click();
    await expect(page.getByRole("heading", { name: /External procurement/ })).toBeVisible();
    await page.screenshot({ path: `${SHOTS}/11-shortcuts.png`, fullPage: true });
  });

test("the screen works at phone width without sideways page scroll",
  async ({ page }) => {
    await page.setViewportSize({ width: 360, height: 640 });
    await openExternal(page);

    for (const tab of [/Suggested matches/, /Unmatched invoices/, /Material position/]) {
      await page.getByRole("button", { name: tab }).click();
      await page.waitForTimeout(200);
      // The material table scrolls sideways inside its own box on purpose —
      // a wrapped row of figures cannot be read across — so the assertion is
      // on the page, not on every element.
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      );
      expect(overflow, `page scrolls sideways on ${tab}`).toBeLessThanOrEqual(1);
    }
    await page.screenshot({ path: `${SHOTS}/12-phone.png`, fullPage: true });
  });
