/**
 * Capture a supplier invoice for material bought outside the system.
 *
 * One screen, one request. No purchase order, quotation, material request or
 * requisition has to exist first, and none is created to satisfy a
 * workflow — the whole point is that the client bought externally and the
 * paperwork arrived afterwards.
 *
 * The supplier is chosen from the ones on file. A free-typed name is not
 * offered, because that is how a second "Buildit" appears beside "Build It",
 * after which the supplier balance is split across two accounts and neither
 * is right.
 */
import { useEffect, useMemo, useState } from "react";
import { AlertTriangle, CheckCircle2, FileText, Loader2, X } from "lucide-react";

import { invoiceItemsApi, type ExternalInvoiceResult } from "@/api/invoiceItems";
import { sitesApi, type Site } from "@/api/sites";
import { suppliersApi, type Supplier } from "@/api/suppliers";
import { Button } from "@/components/ui/button";
import InvoiceLineEditor, {
  blankLine, incompleteMaterialLines, previewExclVat, previewVat,
  toWriteRows, type DraftLine,
} from "./InvoiceLineEditor";

const money = (n: number) =>
  `R ${n.toLocaleString("en-ZA", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

const today = () => new Date().toISOString().slice(0, 10);

export default function ExternalInvoiceDialog({
  projectId, mode = "invoice", onClose, onSaved,
}: {
  projectId: string;
  /** A credit note is the same capture with the sign reversed on save. */
  mode?: "invoice" | "credit_note";
  onClose: () => void;
  onSaved: (message: string) => void;
}) {
  const isCredit = mode === "credit_note";
  const [suppliers, setSuppliers] = useState<Supplier[]>([]);
  const [sites, setSites] = useState<Site[]>([]);
  const [supplierId, setSupplierId] = useState("");
  const [siteId, setSiteId] = useState("");
  const [number, setNumber] = useState("");
  const [issueDate, setIssueDate] = useState(today());
  const [dueDate, setDueDate] = useState("");
  const [paymentTerms, setPaymentTerms] = useState("");
  const [notes, setNotes] = useState("");
  const [total, setTotal] = useState("");
  const [vatAmount, setVatAmount] = useState("");
  const [lines, setLines] = useState<DraftLine[]>([blankLine()]);
  const [autoMatch, setAutoMatch] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<ExternalInvoiceResult | null>(null);

  useEffect(() => {
    void suppliersApi.list().then(setSuppliers).catch(
      () => setError("Could not load suppliers."));
  }, []);
  useEffect(() => {
    if (!projectId) return;
    void sitesApi.list(projectId).then(setSites).catch(() => setSites([]));
  }, [projectId]);

  const headerTotal = useMemo(() => {
    const parsed = Number(total.trim());
    return total.trim() && Number.isFinite(parsed) ? parsed : null;
  }, [total]);

  /**
   * Fill the header from the lines, when the person would rather type the
   * lines. It writes the input they can still edit — it never computes the
   * stored total behind their back, because the header is what the supplier
   * issued.
   */
  const fillFromLines = () => {
    let excl = 0;
    let vat = 0;
    for (const line of lines) {
      if (!line.description.trim()) continue;
      excl += previewExclVat(line) ?? 0;
      vat += previewVat(line, 15) ?? 0;
    }
    setTotal((excl + vat).toFixed(2));
    setVatAmount(vat.toFixed(2));
  };

  const incomplete = incompleteMaterialLines(lines);
  const canSave =
    Boolean(supplierId) && Boolean(number.trim()) && headerTotal != null
    && headerTotal > 0 && incomplete.length === 0 && !saving;

  const save = async () => {
    if (!canSave || headerTotal == null) return;
    setSaving(true); setError("");
    try {
      const items = toWriteRows(lines);
      if (isCredit) {
        const { data } = await invoiceItemsApi.createCreditNote(projectId, {
          supplier_id: supplierId,
          credit_note_number: number.trim(),
          credit_note_date: issueDate || null,
          site_id: siteId || null,
          vat_amount: vatAmount.trim() ? Number(vatAmount) : null,
          total_amount: headerTotal,
          reason: notes.trim() || null,
          items,
        });
        onSaved(
          `Credit note ${data.invoice_number} recorded for ${money(Math.abs(data.total_amount))}. `
          + `It reduces what is owed to this supplier.`,
        );
        onClose();
        return;
      }
      const { data } = await invoiceItemsApi.createExternal(projectId, {
        supplier_id: supplierId,
        invoice_number: number.trim(),
        invoice_date: issueDate || null,
        due_date: dueDate || null,
        site_id: siteId || null,
        vat_amount: vatAmount.trim() ? Number(vatAmount) : null,
        total_amount: headerTotal,
        payment_terms: paymentTerms.trim() || null,
        notes: notes.trim() || null,
        items,
        auto_match: autoMatch,
      });
      // The result is kept on screen rather than closing straight away,
      // because the search for delivery notes happened as part of the save
      // and what it found is the most useful thing on the screen.
      setResult(data);
    } catch (e: any) {
      setError(e?.response?.data?.message || e?.response?.data?.detail
        || "Could not save the invoice.");
    } finally { setSaving(false); }
  };

  if (result) {
    const confirmed = result.proposed_links.filter((l) => l.status === "CONFIRMED").length;
    const reconciliation = result.line_reconciliation;
    return (
      <Shell title={`Invoice ${result.invoice.invoice_number} captured`} onClose={() => {
        onSaved(`Invoice ${result.invoice.invoice_number} captured.`);
        onClose();
      }}>
        <div className="space-y-4">
          <p className="flex gap-2 text-sm text-green-700">
            <CheckCircle2 className="w-4 h-4 shrink-0 mt-0.5" />
            Recorded for {money(result.invoice.total_amount)} with no purchase order —
            captured as external procurement.
          </p>

          {reconciliation && reconciliation.state === "DISCREPANCY" && (
            <p className="flex gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">
              <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
              {reconciliation.message}
            </p>
          )}
          {reconciliation?.warnings?.length ? (
            <ul className="space-y-1 text-xs text-amber-700">
              {reconciliation.warnings.map((w, i) => <li key={i}>{w}</li>)}
            </ul>
          ) : null}

          <div className="rounded-lg border p-3 text-sm">
            {result.proposed_links.length === 0 ? (
              <p className="text-muted-foreground">
                No delivery note from this supplier matches this invoice yet. When one is
                scanned, the search runs again from that side.
              </p>
            ) : (
              <>
                <p className="font-medium">
                  {result.proposed_links.length} possible delivery note(s) found
                  {confirmed > 0 && `, ${confirmed} linked automatically on an exact reference`}.
                </p>
                <p className="mt-1 text-muted-foreground">
                  {confirmed < result.proposed_links.length
                    ? "The rest are on the Suggested matches tab for a decision."
                    : "Nothing is waiting for a decision."}
                </p>
              </>
            )}
          </div>

          <div className="flex justify-end">
            <Button onClick={() => {
              onSaved(`Invoice ${result.invoice.invoice_number} captured.`);
              onClose();
            }}>Done</Button>
          </div>
        </div>
      </Shell>
    );
  }

  return (
    <Shell title={isCredit ? "Record a supplier credit note" : "Capture an external invoice"}
      onClose={onClose}>
      <div className="space-y-4">
        <p className="text-sm text-muted-foreground">
          {isCredit
            ? "Material returned, or an invoice overcharged. Enter the credit as a positive "
              + "figure; it is recorded against the supplier as a reduction of what is owed."
            : "For material bought outside the system. No purchase order, quotation or "
              + "material request is needed, and none is created."}
        </p>

        {error && (
          <div className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700">
            {error}
          </div>
        )}

        <div className="grid sm:grid-cols-2 gap-3">
          <div>
            <label className="text-sm font-medium" htmlFor="ei-supplier">Supplier</label>
            <select id="ei-supplier" value={supplierId} disabled={saving}
              onChange={(e) => setSupplierId(e.target.value)}
              className="mt-1 h-10 w-full rounded-md border bg-background px-3 text-sm">
              <option value="">Choose a supplier</option>
              {suppliers.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
            </select>
            <p className="mt-1 text-xs text-muted-foreground">
              Not on the list? Create the supplier first, so this is recorded against one
              account rather than a new duplicate.
            </p>
          </div>
          <div>
            <label className="text-sm font-medium" htmlFor="ei-number">
              {isCredit ? "Credit note number" : "Invoice number"}
            </label>
            <input id="ei-number" value={number} disabled={saving}
              onChange={(e) => setNumber(e.target.value)}
              placeholder={isCredit ? "CN-00142" : "85956"}
              className="mt-1 h-10 w-full rounded-md border bg-background px-3 text-sm" />
          </div>
          <div>
            <label className="text-sm font-medium" htmlFor="ei-date">
              {isCredit ? "Credit note date" : "Invoice date"}
            </label>
            <input id="ei-date" type="date" value={issueDate} disabled={saving}
              onChange={(e) => setIssueDate(e.target.value)}
              className="mt-1 h-10 w-full rounded-md border bg-background px-3 text-sm" />
            <p className="mt-1 text-xs text-muted-foreground">
              The date on the document, not today — a historical invoice keeps its own date.
            </p>
          </div>
          {!isCredit && (
            <div>
              <label className="text-sm font-medium" htmlFor="ei-due">Due date</label>
              <input id="ei-due" type="date" value={dueDate} disabled={saving}
                onChange={(e) => setDueDate(e.target.value)}
                className="mt-1 h-10 w-full rounded-md border bg-background px-3 text-sm" />
              <p className="mt-1 text-xs text-muted-foreground">
                Left blank, it is worked out from the supplier's payment terms.
              </p>
            </div>
          )}
          <div>
            <label className="text-sm font-medium" htmlFor="ei-site">Site</label>
            <select id="ei-site" value={siteId} disabled={saving}
              onChange={(e) => setSiteId(e.target.value)}
              className="mt-1 h-10 w-full rounded-md border bg-background px-3 text-sm">
              <option value="">Not site specific</option>
              {sites.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
            </select>
          </div>
          {!isCredit && (
            <div>
              <label className="text-sm font-medium" htmlFor="ei-terms">Payment terms</label>
              <input id="ei-terms" value={paymentTerms} disabled={saving}
                onChange={(e) => setPaymentTerms(e.target.value)}
                placeholder="30 days from statement"
                className="mt-1 h-10 w-full rounded-md border bg-background px-3 text-sm" />
            </div>
          )}
          <div>
            <label className="text-sm font-medium" htmlFor="ei-total">
              {isCredit ? "Credit total including VAT" : "Invoice total including VAT"}
            </label>
            <input id="ei-total" value={total} disabled={saving} inputMode="decimal"
              onChange={(e) => setTotal(e.target.value)} placeholder="5750.00"
              className="mt-1 h-10 w-full rounded-md border bg-background px-3 text-sm" />
            <p className="mt-1 text-xs text-muted-foreground">
              As printed on the document. This figure stays exactly as the supplier issued
              it, whatever the lines come to.
            </p>
          </div>
          <div>
            <label className="text-sm font-medium" htmlFor="ei-vat">VAT amount</label>
            <input id="ei-vat" value={vatAmount} disabled={saving} inputMode="decimal"
              onChange={(e) => setVatAmount(e.target.value)} placeholder="750.00"
              className="mt-1 h-10 w-full rounded-md border bg-background px-3 text-sm" />
          </div>
        </div>

        <div>
          <label className="text-sm font-medium" htmlFor="ei-notes">
            {isCredit ? "Reason for the credit" : "Notes"}
          </label>
          <textarea id="ei-notes" value={notes} disabled={saving} rows={2}
            onChange={(e) => setNotes(e.target.value)}
            placeholder={isCredit ? "12 bags returned, damaged on arrival"
              : "Reference the delivery note number here if the invoice quotes one."}
            className="mt-1 w-full rounded-md border bg-background px-3 py-2 text-sm" />
          {!isCredit && (
            <p className="mt-1 text-xs text-muted-foreground">
              A delivery note number mentioned here is read as a cross-reference and is the
              strongest signal the matcher has.
            </p>
          )}
        </div>

        <div className="border-t pt-4">
          <InvoiceLineEditor lines={lines} onChange={setLines} disabled={saving}
            headerTotal={headerTotal} />
          <div className="mt-2 flex flex-wrap gap-2">
            <Button type="button" size="sm" variant="outline" disabled={saving}
              onClick={fillFromLines}>
              Fill the total from the lines
            </Button>
          </div>
        </div>

        {!isCredit && (
          <label className="flex items-start gap-2 text-sm">
            <input type="checkbox" checked={autoMatch} disabled={saving} className="mt-1"
              onChange={(e) => setAutoMatch(e.target.checked)} />
            <span>
              Look for the delivery notes this invoice covers on save.
              <span className="block text-xs text-muted-foreground">
                Only an exact, unambiguous cross-reference is linked automatically.
                Anything less is left as a suggestion with its reasoning attached.
              </span>
            </span>
          </label>
        )}

        <div className="flex flex-wrap justify-end gap-2 border-t pt-4">
          <Button type="button" variant="outline" onClick={onClose} disabled={saving}>
            Cancel
          </Button>
          <Button type="button" onClick={() => void save()} disabled={!canSave}>
            {saving ? <Loader2 className="w-4 h-4 animate-spin" /> : <FileText className="w-4 h-4" />}
            {isCredit ? "Record credit note" : "Capture invoice"}
          </Button>
        </div>
      </div>
    </Shell>
  );
}

function Shell({ title, onClose, children }: {
  title: string; onClose: () => void; children: React.ReactNode;
}) {
  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/40 p-4">
      <div role="dialog" aria-label={title}
        className="w-full max-w-3xl rounded-xl border bg-background p-4 sm:p-6 my-4 shadow-lg">
        <div className="flex items-start justify-between gap-3 mb-4">
          <h2 className="text-lg font-semibold">{title}</h2>
          <Button size="sm" variant="outline" onClick={onClose} aria-label="Close">
            <X className="w-4 h-4" />
          </Button>
        </div>
        {children}
      </div>
    </div>
  );
}
