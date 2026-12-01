/**
 * Capturing the lines off a supplier invoice.
 *
 * Shared by external invoice capture, credit note capture, and reviewing the
 * lines an extraction read, so all three agree on what a line is and on
 * which figures are derived.
 *
 * Two things this deliberately does NOT do:
 *
 *   It does not require a quantity. "Transport R450" and "Fuel levy R38.20"
 *   are real lines with nothing but an amount, and a form that demanded a
 *   quantity would make whoever captured the invoice invent one.
 *
 *   It does not write the invoice total from the lines. The running total is
 *   shown beside the header figure so a disagreement is visible, and the
 *   header stays as the supplier issued it.
 */
import { useMemo } from "react";
import { AlertTriangle, Plus, Trash2 } from "lucide-react";

import {
  LINE_TYPE_LABELS, VAT_TREATMENT_LABELS,
  type InvoiceItemWrite, type LineType, type VatTreatment,
} from "@/api/invoiceItems";
import { Button } from "@/components/ui/button";

export interface DraftLine {
  /** Client-side only, so rows keep their identity while being edited. */
  key: string;
  description: string;
  supplier_product_code: string;
  quantity: string;
  unit: string;
  unit_price_excl_vat: string;
  discount_amount: string;
  vat_treatment: VatTreatment;
  vat_rate: string;
  line_total_excl_vat: string;
  line_type: LineType;
}

export const blankLine = (): DraftLine => ({
  key: `line-${Math.random().toString(36).slice(2, 9)}`,
  description: "",
  supplier_product_code: "",
  quantity: "",
  unit: "",
  unit_price_excl_vat: "",
  discount_amount: "",
  vat_treatment: "STANDARD",
  vat_rate: "",
  line_total_excl_vat: "",
  line_type: "MATERIAL",
});

const num = (value: string): number | null => {
  const trimmed = value.trim();
  if (!trimmed) return null;
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) ? parsed : null;
};

/**
 * What a line comes to, for the running total only.
 *
 * The backend is what computes the stored figures, in Decimal. This is a
 * preview so the person capturing can see the total move as they type; it is
 * never sent, so the two cannot disagree in the database.
 */
export const previewExclVat = (line: DraftLine): number | null => {
  const stated = num(line.line_total_excl_vat);
  if (stated != null) return stated;
  const quantity = num(line.quantity);
  const rate = num(line.unit_price_excl_vat);
  if (quantity == null || rate == null) return null;
  return quantity * rate - (num(line.discount_amount) ?? 0);
};

export const previewVat = (line: DraftLine, fallbackRate: number): number | null => {
  if (line.vat_treatment !== "STANDARD") return 0;
  const net = previewExclVat(line);
  if (net == null) return null;
  const rate = num(line.vat_rate) ?? fallbackRate;
  return (net * rate) / 100;
};

/**
 * Build the request body.
 *
 * Fields are listed explicitly rather than spread, because an empty string
 * posted into a numeric field is a 422 and an unknown key is silently
 * discarded by the schema — so a spread would either break the request or
 * lose a figure with no error anywhere.
 */
export const toWriteRows = (lines: DraftLine[]): InvoiceItemWrite[] =>
  lines
    .filter((line) => line.description.trim())
    .map((line) => {
      const row: InvoiceItemWrite = {
        description: line.description.trim(),
        line_type: line.line_type,
        vat_treatment: line.vat_treatment,
      };
      if (line.supplier_product_code.trim()) {
        row.supplier_product_code = line.supplier_product_code.trim();
      }
      if (line.unit.trim()) row.unit = line.unit.trim();
      const quantity = num(line.quantity);
      if (quantity != null) row.quantity = quantity;
      const rate = num(line.unit_price_excl_vat);
      if (rate != null) row.unit_price_excl_vat = rate;
      const discount = num(line.discount_amount);
      if (discount != null) row.discount_amount = discount;
      // A zero-rated line carries no VAT; sending a rate for one is refused
      // by the database, so it is not sent.
      if (line.vat_treatment === "STANDARD") {
        const vatRate = num(line.vat_rate);
        if (vatRate != null) row.vat_rate = vatRate;
      }
      const total = num(line.line_total_excl_vat);
      if (total != null) row.line_total_excl_vat = total;
      return row;
    });

/** A MATERIAL line needs a quantity or an amount; anything else is a note. */
export const incompleteMaterialLines = (lines: DraftLine[]): DraftLine[] =>
  lines.filter(
    (line) =>
      line.description.trim() &&
      line.line_type === "MATERIAL" &&
      num(line.quantity) == null &&
      previewExclVat(line) == null,
  );

const money = (n: number | null) =>
  n == null ? "—" : `R ${n.toLocaleString("en-ZA", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

export default function InvoiceLineEditor({
  lines, onChange, headerTotal, vatRate = 15, disabled = false,
}: {
  lines: DraftLine[];
  onChange: (lines: DraftLine[]) => void;
  /** The header figure, so a disagreement with the lines is visible here. */
  headerTotal: number | null;
  vatRate?: number;
  disabled?: boolean;
}) {
  const totals = useMemo(() => {
    let excl = 0;
    let vat = 0;
    let unpriced = 0;
    for (const line of lines) {
      if (!line.description.trim()) continue;
      const net = previewExclVat(line);
      if (net == null) { unpriced += 1; continue; }
      excl += net;
      vat += previewVat(line, vatRate) ?? 0;
    }
    return { excl, vat, incl: excl + vat, unpriced };
  }, [lines, vatRate]);

  const set = (key: string, patch: Partial<DraftLine>) =>
    onChange(lines.map((line) => (line.key === key ? { ...line, ...patch } : line)));

  const difference =
    headerTotal == null || totals.unpriced > 0 ? null : totals.incl - headerTotal;
  const outOfBalance = difference != null && Math.abs(difference) > 0.02;
  const incomplete = incompleteMaterialLines(lines);

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">Invoice lines</h3>
        <Button type="button" size="sm" variant="outline" disabled={disabled}
          aria-label="Add invoice line"
          onClick={() => onChange([...lines, blankLine()])}>
          <Plus className="w-4 h-4" />Add line
        </Button>
      </div>

      {lines.length === 0 ? (
        <p className="rounded-lg border border-dashed p-4 text-sm text-muted-foreground">
          No lines captured. An invoice can be recorded on its header total alone —
          that is how every invoice captured before line items existed still reads.
        </p>
      ) : (
        <div className="space-y-3">
          {lines.map((line, index) => (
            <div key={line.key} className="rounded-lg border p-3 space-y-2">
              <div className="flex items-start gap-2">
                <span className="mt-2 text-xs tabular-nums text-muted-foreground w-5 shrink-0">
                  {index + 1}
                </span>
                <div className="flex-1 min-w-0">
                  <label className="text-xs text-muted-foreground"
                    htmlFor={`desc-${line.key}`}>
                    Description, as the supplier printed it
                  </label>
                  <input id={`desc-${line.key}`} value={line.description} disabled={disabled}
                    onChange={(e) => set(line.key, { description: e.target.value })}
                    placeholder="Cement 42,5N 50kg"
                    className="mt-1 h-9 w-full rounded-md border bg-background px-2 text-sm" />
                </div>
                <Button type="button" size="sm" variant="outline" disabled={disabled}
                  className="mt-5 text-destructive hover:text-destructive shrink-0"
                  aria-label={`Remove line ${index + 1}`}
                  onClick={() => onChange(lines.filter((l) => l.key !== line.key))}>
                  <Trash2 className="w-4 h-4" />
                </Button>
              </div>

              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 pl-7">
                <Field label="Code" id={`code-${line.key}`} value={line.supplier_product_code}
                  disabled={disabled}
                  onChange={(v) => set(line.key, { supplier_product_code: v })} />
                <Field label="Quantity" id={`qty-${line.key}`} value={line.quantity}
                  disabled={disabled} inputMode="decimal"
                  onChange={(v) => set(line.key, { quantity: v })} />
                <Field label="Unit" id={`unit-${line.key}`} value={line.unit}
                  disabled={disabled} placeholder="bag"
                  onChange={(v) => set(line.key, { unit: v })} />
                <Field label="Rate excl VAT" id={`rate-${line.key}`}
                  value={line.unit_price_excl_vat} disabled={disabled} inputMode="decimal"
                  onChange={(v) => set(line.key, { unit_price_excl_vat: v })} />
                <Field label="Discount" id={`disc-${line.key}`} value={line.discount_amount}
                  disabled={disabled} inputMode="decimal"
                  onChange={(v) => set(line.key, { discount_amount: v })} />
                <Field label="Line total excl VAT" id={`total-${line.key}`}
                  value={line.line_total_excl_vat} disabled={disabled} inputMode="decimal"
                  onChange={(v) => set(line.key, { line_total_excl_vat: v })} />

                <div>
                  <label className="text-xs text-muted-foreground"
                    htmlFor={`type-${line.key}`}>Charge type</label>
                  <select id={`type-${line.key}`} value={line.line_type} disabled={disabled}
                    onChange={(e) => set(line.key, { line_type: e.target.value as LineType })}
                    className="mt-1 h-9 w-full rounded-md border bg-background px-2 text-sm">
                    {Object.entries(LINE_TYPE_LABELS).map(([key, label]) => (
                      <option key={key} value={key}>{label}</option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className="text-xs text-muted-foreground"
                    htmlFor={`vat-${line.key}`}>VAT</label>
                  <select id={`vat-${line.key}`} value={line.vat_treatment} disabled={disabled}
                    onChange={(e) => set(line.key, {
                      vat_treatment: e.target.value as VatTreatment,
                      vat_rate: e.target.value === "STANDARD" ? line.vat_rate : "",
                    })}
                    className="mt-1 h-9 w-full rounded-md border bg-background px-2 text-sm">
                    {Object.entries(VAT_TREATMENT_LABELS).map(([key, label]) => (
                      <option key={key} value={key}>{label}</option>
                    ))}
                  </select>
                </div>
              </div>

              {line.line_type !== "MATERIAL" && (
                <p className="pl-7 text-xs text-muted-foreground">
                  A {LINE_TYPE_LABELS[line.line_type].toLowerCase()} charge is not material,
                  so it is never matched against a delivery note.
                </p>
              )}
            </div>
          ))}
        </div>
      )}

      {incomplete.length > 0 && (
        <p className="flex gap-1 text-sm text-amber-700">
          <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
          {incomplete.length} material line(s) have neither a quantity nor an amount.
          Give them one, or set the charge type to Other if they are heading or note lines.
        </p>
      )}

      <div className="rounded-lg border bg-muted/40 p-3 text-sm space-y-1">
        <Row label="Lines, excluding VAT" value={money(totals.excl)} />
        <Row label="VAT on the lines" value={money(totals.vat)} />
        <Row label="Lines, including VAT" value={money(totals.incl)} strong />
        <Row label="Invoice header total" value={money(headerTotal)} />
        {totals.unpriced > 0 ? (
          <p className="pt-1 text-xs text-muted-foreground">
            {totals.unpriced} line(s) carry no amount, so the lines cannot be compared
            with the header total yet.
          </p>
        ) : outOfBalance ? (
          <p className="pt-1 flex gap-1 text-xs text-amber-700">
            <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
            The lines are {money(Math.abs(difference!))} {difference! > 0 ? "above" : "below"}
            {" "}the header total. The invoice is still saved exactly as the supplier issued
            it — check the document before changing either figure.
          </p>
        ) : lines.some((l) => l.description.trim()) ? (
          <p className="pt-1 text-xs text-green-700">The lines add up to the header total.</p>
        ) : null}
      </div>
    </div>
  );
}

function Field({ label, id, value, onChange, disabled, inputMode, placeholder }: {
  label: string; id: string; value: string; onChange: (v: string) => void;
  disabled?: boolean; inputMode?: "decimal" | "text"; placeholder?: string;
}) {
  return (
    <div>
      <label className="text-xs text-muted-foreground" htmlFor={id}>{label}</label>
      <input id={id} value={value} disabled={disabled} inputMode={inputMode}
        placeholder={placeholder} onChange={(e) => onChange(e.target.value)}
        className="mt-1 h-9 w-full rounded-md border bg-background px-2 text-sm" />
    </div>
  );
}

function Row({ label, value, strong }: { label: string; value: string; strong?: boolean }) {
  return (
    <div className="flex items-baseline justify-between gap-3">
      <span className={strong ? "font-medium" : "text-muted-foreground"}>{label}</span>
      <span className={`tabular-nums ${strong ? "font-semibold" : ""}`}>{value}</span>
    </div>
  );
}
