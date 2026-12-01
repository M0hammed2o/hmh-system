/**
 * Reconciling an invoice line against the delivered line that satisfies it.
 *
 * Document-level matching answers "are these two papers related", which is
 * not the question anybody actually has. The question is which of the
 * delivered lines this invoice has paid for, and with partial deliveries and
 * split allocations that is a per-line quantity.
 *
 * The suggested quantities arrive already capped at what was delivered and
 * what is still unclaimed by other invoices, so accepting the suggestion
 * as-is cannot create an over-allocation. The backend refuses one anyway —
 * on both sides — and the refusal names both figures.
 */
import { useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, Loader2, X } from "lucide-react";

import { invoiceDeliveryApi, type InvoiceDeliveryLink } from "@/api/invoiceDeliveryLinks";
import { invoiceItemsApi, type LineSuggestions } from "@/api/invoiceItems";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

interface Row {
  invoice_item_id: string;
  delivery_item_id: string;
  invoice_description: string;
  delivery_description: string;
  invoice_quantity: number | null;
  invoice_unit: string | null;
  delivery_quantity: number;
  delivery_unit: string | null;
  similarity: number;
  quantity: string;
  unit_basis: string;
  notes: string | null;
  include: boolean;
}

export default function LineMatchDialog({ link, onClose, onSaved }: {
  link: InvoiceDeliveryLink;
  onClose: () => void;
  onSaved: (message: string) => void;
}) {
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [data, setData] = useState<LineSuggestions | null>(null);
  const [rows, setRows] = useState<Row[]>([]);

  useEffect(() => {
    let cancelled = false;
    setLoading(true); setError("");
    void invoiceItemsApi.suggestedLines(link.id)
      .then((result) => {
        if (cancelled) return;
        setData(result);
        setRows(result.suggestions.map((s) => ({
          invoice_item_id: s.invoice_item_id,
          delivery_item_id: s.delivery_item_id,
          invoice_description: s.invoice_description,
          delivery_description: s.delivery_description,
          invoice_quantity: s.invoice_quantity,
          invoice_unit: s.invoice_unit,
          delivery_quantity: s.delivery_quantity,
          delivery_unit: s.delivery_unit,
          similarity: s.similarity,
          quantity: s.suggested_quantity != null ? String(s.suggested_quantity) : "",
          unit_basis: s.unit_basis,
          notes: s.notes,
          include: true,
        })));
      })
      .catch((e: any) => {
        if (!cancelled) {
          setError(e?.response?.data?.message || "Could not load the line suggestions.");
        }
      })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [link.id]);

  const set = (index: number, patch: Partial<Row>) =>
    setRows(rows.map((row, i) => (i === index ? { ...row, ...patch } : row)));

  const save = async () => {
    setSaving(true); setError("");
    try {
      // PUT replaces the link's whole allocation set, so an excluded row is
      // a row deliberately removed. That is the only way to clear one.
      const allocations = rows
        .filter((row) => row.include && row.quantity.trim())
        .map((row) => ({
          delivery_item_id: row.delivery_item_id,
          invoice_item_id: row.invoice_item_id,
          allocated_quantity: Number(row.quantity),
        }));
      await invoiceDeliveryApi.setAllocations(link.id, allocations);
      onSaved(
        allocations.length
          ? `${allocations.length} line(s) reconciled on invoice ${link.invoice_number}.`
          : `Line allocations cleared on invoice ${link.invoice_number}.`,
      );
      onClose();
    } catch (e: any) {
      setError(e?.response?.data?.message || e?.response?.data?.detail
        || "Could not save the line allocation.");
    } finally { setSaving(false); }
  };

  const included = rows.filter((r) => r.include && r.quantity.trim()).length;

  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/40 p-4">
      <div role="dialog" aria-label="Match invoice lines to delivered lines"
        className="w-full max-w-3xl rounded-xl border bg-background p-4 sm:p-6 my-4 shadow-lg">
        <div className="flex items-start justify-between gap-3 mb-1">
          <h2 className="text-lg font-semibold">Match the lines</h2>
          <Button size="sm" variant="outline" onClick={onClose} aria-label="Close">
            <X className="w-4 h-4" />
          </Button>
        </div>
        <p className="text-sm text-muted-foreground mb-4">
          Invoice {link.invoice_number} ↔ delivery note {link.delivery_reference}
        </p>

        {error && (
          <div className="mb-4 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700">
            {error}
          </div>
        )}

        {loading ? (
          <p className="flex items-center gap-2 text-sm text-muted-foreground py-8 justify-center">
            <Loader2 className="w-4 h-4 animate-spin" />Comparing the lines…
          </p>
        ) : rows.length === 0 ? (
          <div className="rounded-xl border border-dashed p-6 text-center text-sm text-muted-foreground">
            {data?.message || "No line pair could be suggested."}
          </div>
        ) : (
          <div className="space-y-3">
            {rows.map((row, index) => (
              <div key={`${row.invoice_item_id}-${row.delivery_item_id}`}
                className="rounded-lg border p-3">
                <div className="flex items-start gap-3">
                  <input type="checkbox" checked={row.include} disabled={saving}
                    className="mt-1.5 shrink-0"
                    aria-label={`Include ${row.invoice_description} in the allocation`}
                    onChange={(e) => set(index, { include: e.target.checked })} />
                  <div className="min-w-0 flex-1">
                    <p className="text-sm font-medium break-words">
                      {row.invoice_description}
                    </p>
                    <p className="text-sm text-muted-foreground break-words">
                      against delivered “{row.delivery_description}”
                    </p>
                    <p className="text-xs text-muted-foreground mt-1">
                      Invoiced{" "}
                      {row.invoice_quantity != null
                        ? `${row.invoice_quantity}${row.invoice_unit ? ` ${row.invoice_unit}` : ""}`
                        : "as a lump sum"}
                      {" · delivered "}
                      {row.delivery_quantity}{row.delivery_unit ? ` ${row.delivery_unit}` : ""}
                    </p>
                  </div>
                  <Badge className={row.similarity >= 0.9
                    ? "bg-green-100 text-green-700"
                    : "bg-blue-100 text-blue-700"}>
                    {Math.round(row.similarity * 100)}% alike
                  </Badge>
                </div>

                <div className="mt-3 flex flex-wrap items-end gap-3 pl-7">
                  <div>
                    <label className="text-xs text-muted-foreground"
                      htmlFor={`qty-${row.invoice_item_id}-${row.delivery_item_id}`}>
                      Quantity this invoice covers
                    </label>
                    <input id={`qty-${row.invoice_item_id}-${row.delivery_item_id}`}
                      value={row.quantity} inputMode="decimal"
                      disabled={saving || !row.include}
                      onChange={(e) => set(index, { quantity: e.target.value })}
                      className="mt-1 h-9 w-32 rounded-md border bg-background px-2 text-sm" />
                  </div>
                  {row.delivery_unit && (
                    <span className="pb-2 text-sm text-muted-foreground">
                      {row.delivery_unit}
                    </span>
                  )}
                </div>

                {row.notes && (
                  <p className="mt-2 pl-7 flex gap-1 text-xs text-amber-700">
                    <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />{row.notes}
                  </p>
                )}
                {row.unit_basis.startsWith("assumed") && (
                  <p className="mt-1 pl-7 text-xs text-muted-foreground">
                    {row.unit_basis.charAt(0).toUpperCase() + row.unit_basis.slice(1)}.
                  </p>
                )}
              </div>
            ))}
          </div>
        )}

        {(data?.unmatched_invoice_lines.length || data?.unmatched_delivery_lines.length) ? (
          <div className="mt-4 rounded-lg border bg-muted/40 p-3 text-xs text-muted-foreground space-y-1">
            {data.unmatched_invoice_lines.length > 0 && (
              <p>
                Not paired on the invoice:{" "}
                {data.unmatched_invoice_lines.map((l) => l.description).join(", ")}
              </p>
            )}
            {data.unmatched_delivery_lines.length > 0 && (
              <p>
                Not paired on the delivery note:{" "}
                {data.unmatched_delivery_lines.map((l) => l.description).join(", ")}
              </p>
            )}
            <p className="pt-1">
              Lines left unpaired are not guessed at. Nothing resembled them closely
              enough to suggest, so they stay outstanding until somebody says otherwise.
            </p>
          </div>
        ) : null}

        <div className="flex flex-wrap justify-end gap-2 border-t mt-4 pt-4">
          <Button type="button" variant="outline" onClick={onClose} disabled={saving}>
            Cancel
          </Button>
          <Button type="button" onClick={() => void save()}
            disabled={saving || loading || rows.length === 0}>
            {saving ? <Loader2 className="w-4 h-4 animate-spin" />
              : <CheckCircle2 className="w-4 h-4" />}
            Save {included} line allocation{included === 1 ? "" : "s"}
          </Button>
        </div>
      </div>
    </div>
  );
}
