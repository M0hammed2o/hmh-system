/**
 * Reading "reference  amount" off a pasted supplier statement.
 *
 * The defect these are written against produced a statement total of
 * R1.86 billion. The parser split each line with one lazy regex, and because
 * the amount class has to permit internal spaces -- a statement prints
 * "5 750.00" -- the line
 *
 *     Tax Invoice 40156 <tab> 5 750.00
 *
 * split as reference "Tax Invoice" and amount "40156 5 750.00", which strips
 * to 401 565 750.00. A R5 750 line read as R401 million, with a reference
 * that had lost its document number and therefore matched nothing.
 *
 * It was found in a browser, by a human reading a number that was obviously
 * wrong. Nothing in the repository could have caught it: there was no
 * frontend test runner at all. That is the real finding, and this file plus
 * the `test:unit` script is the fix for it.
 *
 * Every parsed amount here is checked against the figure a person reading the
 * statement would write down.
 */

import { describe, expect, it } from "vitest";

import { parseStatementLines } from "./StatementReconcileDialog";

describe("parseStatementLines", () => {
  // ---- The regression itself ------------------------------------------------

  it("does not absorb a document number into the amount", () => {
    const [line] = parseStatementLines("Tax Invoice 40156\t5 750.00");
    expect(line.amount).toBe(5750);
    // The reference has to keep its number, or it matches nothing.
    expect(line.reference).toBe("Tax Invoice 40156");
  });

  it("reads a five-figure document number and a four-figure amount apart", () => {
    const [line] = parseStatementLines("Invoice 85012\t1 250.00");
    expect(line.amount).toBe(1250);
    expect(line.reference).toBe("Invoice 85012");
  });

  it("does not produce a billion-rand total from a page of ordinary lines", () => {
    const rows = parseStatementLines(
      [
        "Tax Invoice 40156\t5 750.00",
        "Tax Invoice 40157\t1 208.00",
        "Tax Invoice 40158\t12 430.55",
      ].join("\n"),
    );
    const total = rows.reduce((sum, r) => sum + r.amount, 0);
    expect(rows).toHaveLength(3);
    expect(total).toBeCloseTo(19388.55, 2);
  });

  // ---- Separators -----------------------------------------------------------

  it("reads a tab-separated statement", () => {
    const [line] = parseStatementLines("INV-001\t1234.56");
    expect(line).toEqual({ reference: "INV-001", amount: 1234.56 });
  });

  it("reads a space-separated statement", () => {
    const [line] = parseStatementLines("INV-002    987.65");
    expect(line.reference).toBe("INV-002");
    expect(line.amount).toBe(987.65);
  });

  it("strips a trailing separator off the reference", () => {
    for (const raw of ["INV-003,\t500.00", "INV-003;\t500.00", "INV-003:\t500.00"]) {
      const [line] = parseStatementLines(raw);
      expect(line.reference).toBe("INV-003");
      expect(line.amount).toBe(500);
    }
  });

  // ---- South African number formats ----------------------------------------

  it("reads a space as a thousands separator", () => {
    expect(parseStatementLines("A 4 512.30")[0].amount).toBe(4512.3);
    expect(parseStatementLines("B 1 234 567.89")[0].amount).toBe(1234567.89);
  });

  it("reads a comma as a decimal separator", () => {
    // "4 512,30" and "4,512.30" are the same figure; a statement prints
    // whichever its supplier's system uses.
    expect(parseStatementLines("A 4 512,30")[0].amount).toBe(4512.3);
    expect(parseStatementLines("B 4,512.30")[0].amount).toBe(4512.3);
  });

  it("reads a comma as a thousands separator", () => {
    expect(parseStatementLines("A 1,234,567.89")[0].amount).toBe(1234567.89);
  });

  it("reads a non-breaking space as a thousands separator", () => {
    // Pasting from a PDF or a spreadsheet routinely yields U+00A0.
    expect(parseStatementLines("A 4 512.30")[0].amount).toBe(4512.3);
    expect(parseStatementLines("B 4 512.30")[0].amount).toBe(4512.3);
  });

  it("does not join a group that is not three digits", () => {
    // "5750.00" cannot be preceded by a thousands group, so the token to its
    // left belongs to the reference. This is the rule the first fix got wrong.
    const [line] = parseStatementLines("Statement 1 859 55 5750.00");
    expect(line.amount).toBe(5750);
    expect(line.reference).toBe("Statement 1 859 55");
  });

  it("joins as many thousands groups as the figure really has", () => {
    // "1 859 558 150,00" is one figure, and reading it as one is correct
    // number formatting -- every group after the first is exactly three
    // digits, which is what a thousands group is.
    const [line] = parseStatementLines("Statement 1 859 558 150,00");
    expect(line.amount).toBe(1859558150);
    expect(line.reference).toBe("Statement");
  });

  it("stops joining at the first group that is not three digits", () => {
    // This is what keeps a document number out of the amount, and it works
    // for a short number too: "123" is never reached, because the join
    // already stopped at the single-digit "5".
    const [line] = parseStatementLines("Invoice 123	5 750.00");
    expect(line.amount).toBe(5750);
    expect(line.reference).toBe("Invoice 123");
  });

  // ---- Credits and negatives ------------------------------------------------

  it("reads a bracketed figure as a credit", () => {
    const [line] = parseStatementLines("Credit Note CN-0012\t(1 234,56)");
    expect(line.amount).toBe(-1234.56);
    expect(line.reference).toBe("Credit Note CN-0012");
  });

  it("reads a leading minus as a credit", () => {
    const [line] = parseStatementLines("CN-0013\t-450.00");
    expect(line.amount).toBe(-450);
  });

  it("keeps a credit note reference intact", () => {
    const [line] = parseStatementLines("Credit Note 40199\t(2 500.00)");
    expect(line.reference).toBe("Credit Note 40199");
    expect(line.amount).toBe(-2500);
  });

  // ---- Lines that must be skipped ------------------------------------------

  it("skips headings, subtotals and ageing buckets", () => {
    const rows = parseStatementLines(
      [
        "STATEMENT OF ACCOUNT",
        "Opening Balance\t12 000.00",
        "Tax Invoice 40156\t5 750.00",
        "120 DAYS\t3 400.00",
        "Current\t1 000.00",
        "VAT\t862.50",
        "Balance Carried Forward\t17 750.00",
        "TOTAL DUE\t17 750.00",
      ].join("\n"),
    );
    // Reading "120 DAYS" as an outstanding document invents a liability.
    expect(rows).toHaveLength(1);
    expect(rows[0].reference).toBe("Tax Invoice 40156");
  });

  it("skips a line with no amount at all", () => {
    expect(parseStatementLines("Please remit by month end")).toEqual([]);
  });

  it("skips a line with no reference", () => {
    // An amount with nothing to attach it to cannot be matched to anything --
    // and splitting it is actively wrong. "5 750.00" used to come back as a
    // reference of "5" and an amount of R750: understated by R5 000, and
    // reported as a missing invoice that never existed.
    expect(parseStatementLines("5 750.00")).toEqual([]);
    expect(parseStatementLines("1 234 567,89")).toEqual([]);
    expect(parseStatementLines("(2 500.00)")).toEqual([]);
  });

  it("skips blank lines and trims whitespace", () => {
    const rows = parseStatementLines("\n\n   \nINV-9\t100.00\n\n");
    expect(rows).toHaveLength(1);
    expect(rows[0].reference).toBe("INV-9");
  });

  it("skips a malformed row rather than guessing at it", () => {
    for (const raw of ["INV-10\tR", "INV-11\t--", "INV-12\t.", "INV-13\t,"]) {
      expect(parseStatementLines(raw)).toEqual([]);
    }
  });

  // ---- Shape ----------------------------------------------------------------

  it("returns one row per document, in the order they were pasted", () => {
    const rows = parseStatementLines(
      ["INV-A\t1.00", "INV-B\t2.00", "INV-C\t3.00"].join("\n"),
    );
    expect(rows.map((r) => r.reference)).toEqual(["INV-A", "INV-B", "INV-C"]);
  });

  it("keeps a duplicated statement line as two rows", () => {
    // Deduplication is the backend's job: two rows with the same reference is
    // exactly the signal that a statement was pasted twice, and silently
    // collapsing them here would hide it.
    const rows = parseStatementLines("INV-D\t500.00\nINV-D\t500.00");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toEqual(rows[1]);
  });

  it("handles an empty paste", () => {
    expect(parseStatementLines("")).toEqual([]);
    expect(parseStatementLines("   ")).toEqual([]);
  });

  it("reads a currency symbol without treating it as part of the figure", () => {
    const [line] = parseStatementLines("INV-E\tR 1 500.00");
    expect(line.amount).toBe(1500);
    // "R" stays with the reference rather than corrupting the amount; what
    // matters is that the figure is right.
    expect(line.amount).not.toBeNaN();
  });

  it("never returns a non-finite amount", () => {
    const pasted = [
      "INV-F\t1 000.00",
      "INV-G\tNaN",
      "INV-H\tInfinity",
      "INV-I\t2 000.00",
    ].join("\n");
    for (const row of parseStatementLines(pasted)) {
      expect(Number.isFinite(row.amount)).toBe(true);
    }
  });
});
