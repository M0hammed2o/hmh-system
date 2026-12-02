/**
 * Reconciling a supplier statement against what this system holds.
 *
 * A statement is never posted. Almost every line on it restates an invoice
 * already recorded, so posting it would create a second liability for each
 * one. What a statement is good for is the opposite question: which of the
 * documents the supplier is claiming has this system never seen? That gap
 * is a cost the project does not know it has.
 *
 * The lines are pasted rather than uploaded, because a statement's useful
 * content is two columns and typing them is faster than waiting for an
 * extraction. An imported statement document reconciles through its own
 * endpoint, from the import screen.
 */
import { useMemo, useState } from "react";
import { AlertTriangle, CheckCircle2, FileSearch, Loader2, X } from "lucide-react";

import {
  invoiceItemsApi, STATEMENT_STATUS_LABELS, type StatementReconciliation,
} from "@/api/invoiceItems";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

const money = (n: number | null | undefined) =>
  n == null ? "—" : `R ${n.toLocaleString("en-ZA", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

/**
 * Read "reference  amount" out of pasted text.
 *
 * Deliberately forgiving about the separator (tab, two or more spaces, a
 * comma, a semicolon) and about South African number formatting — "4 512,30"
 * and "4,512.30" are the same figure, and a statement prints whichever its
 * supplier's system uses. A line that yields no amount is skipped rather
 * than guessed at: statements carry headings, subtotals and ageing buckets,
 * and reading "120 DAYS" as an outstanding document would invent a
 * liability.
 */
export function parseStatementLines(text: string): Array<{ reference: string; amount: number }> {
  const out: Array<{ reference: string; amount: number }> = [];
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line) continue;
    const lowered = line.toLowerCase();
    if (/\b(total|balance|days|current|subtotal|vat|carried forward|opening|closing)\b/.test(lowered)) {
      continue;
    }
    // Split the reference from the amount by walking in from the **right**.
    //
    // The obvious single regex gets this wrong, and did: with a lazy
    // reference and an amount class that allows internal spaces (which it
    // must, because a statement prints "5 750.00"), the line
    //
    //     Tax Invoice 40156 <tab> 5 750.00
    //
    // splits as reference "Tax Invoice" and amount "40156 5 750.00", which
    // strips to 401 565 750.00 — a R5 750 line read as R401 million, and a
    // reference with the document number missing, so it matches nothing.
    //
    // So the amount is built from the last whitespace-separated token and
    // extended leftward only while the join is a real thousands group: the
    // token to the left must be one to three digits, and the part already
    // collected must begin with exactly three. "40156" is five digits, so it
    // stops there and stays in the reference, where it belongs.
    // A line made entirely of digits and separators carries no reference, so
    // there is nothing to match it to. It must be skipped rather than split:
    // splitting reads "5 750.00" -- one figure of R5 750 -- as a reference of
    // "5" and an amount of R750. That understates the line by R5 000 *and*
    // invents a reference matching no document, which the reconciliation then
    // reports as a missing invoice that never existed.
    //
    // The walk below reserves at least one token for the reference, which is
    // what makes the split happen. The guard belongs here instead, because the
    // question is whether the line has a reference at all.
    if (!/[A-Za-z]/.test(line)) continue;

    const tokens = line.split(/[\s   ]+/);
    let takenFrom = tokens.length - 1;
    if (takenFrom < 1) continue;
    const groups = [tokens[takenFrom]];
    if (!/^-?\(?\d[\d.,]*\)?$/.test(groups[0])) continue;
    // A further group may only be joined on when the group just collected is
    // a full three digits. "750.00" can be preceded by a thousands group;
    // "5750.00" cannot, so the token to its left is part of the reference.
    const leading = (s: string) => s.replace(/^[-(]+/, "").match(/^\d+/)?.[0] ?? "";
    let joinable = leading(groups[0]).length === 3;
    while (takenFrom > 1 && joinable) {
      const left = tokens[takenFrom - 1];
      if (!/^-?\(?\d{1,3}$/.test(left)) break;
      groups.unshift(left);
      takenFrom -= 1;
      joinable = leading(left).length === 3;
    }
    let figure = groups.join("");
    const reference = tokens.slice(0, takenFrom).join(" ").replace(/[,;:\t]+$/, "").trim();
    // "(1 234,56)" is a credit on a statement, not a reference.
    const negated = /^\(.*\)$/.test(figure);
    const bare = figure.replace(/[()]/g, "");
    // "4.512,30" (comma decimal) vs "4,512.30" (point decimal).
    const normalised = /,\d{1,2}$/.test(bare)
      ? bare.replace(/\./g, "").replace(",", ".")
      : bare.replace(/,/g, "");
    let amount = Number(normalised);
    if (!reference || !Number.isFinite(amount)) continue;
    if (negated) amount = -amount;
    out.push({ reference, amount });
  }
  return out;
}

export default function StatementReconcileDialog({
  projectId, suppliers, onClose,
}: {
  projectId: string;
  suppliers: Array<{ id: string; name: string }>;
  onClose: () => void;
}) {
  const [supplierId, setSupplierId] = useState("");
  const [text, setText] = useState("");
  const [statementTotal, setStatementTotal] = useState("");
  const [running, setRunning] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<StatementReconciliation | null>(null);

  const parsed = useMemo(() => parseStatementLines(text), [text]);

  const run = async () => {
    if (!supplierId || parsed.length === 0) return;
    setRunning(true); setError(""); setResult(null);
    try {
      const { data } = await invoiceItemsApi.reconcileStatement(supplierId, {
        project_id: projectId,
        lines: parsed,
        statement_total: statementTotal.trim() ? Number(statementTotal) : null,
      });
      setResult(data);
    } catch (e: any) {
      setError(e?.response?.data?.message || e?.response?.data?.detail
        || "Could not reconcile the statement.");
    } finally { setRunning(false); }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/40 p-4">
      <div role="dialog" aria-label="Reconcile a supplier statement"
        className="w-full max-w-3xl rounded-xl border bg-background p-4 sm:p-6 my-4 shadow-lg">
        <div className="flex items-start justify-between gap-3 mb-1">
          <h2 className="text-lg font-semibold">Reconcile a supplier statement</h2>
          <Button size="sm" variant="outline" onClick={onClose} aria-label="Close">
            <X className="w-4 h-4" />
          </Button>
        </div>
        <p className="text-sm text-muted-foreground mb-4">
          Nothing is created, changed or marked as paid. A statement restates invoices that
          are already recorded, so posting one would double every line on it.
        </p>

        {error && (
          <div className="mb-4 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700">
            {error}
          </div>
        )}

        <div className="grid sm:grid-cols-2 gap-3">
          <div>
            <label className="text-sm font-medium" htmlFor="st-supplier">Supplier</label>
            <select id="st-supplier" value={supplierId} disabled={running}
              onChange={(e) => setSupplierId(e.target.value)}
              className="mt-1 h-10 w-full rounded-md border bg-background px-3 text-sm">
              <option value="">Choose a supplier</option>
              {suppliers.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
            </select>
          </div>
          <div>
            <label className="text-sm font-medium" htmlFor="st-total">
              Balance the statement claims
            </label>
            <input id="st-total" value={statementTotal} inputMode="decimal" disabled={running}
              onChange={(e) => setStatementTotal(e.target.value)} placeholder="Optional"
              className="mt-1 h-10 w-full rounded-md border bg-background px-3 text-sm" />
          </div>
        </div>

        <div className="mt-3">
          <label className="text-sm font-medium" htmlFor="st-lines">Statement lines</label>
          <textarea id="st-lines" value={text} rows={7} disabled={running}
            onChange={(e) => setText(e.target.value)}
            placeholder={"Tax Invoice 40156\t4 512.30\nTax Invoice 40157\t1 208.00"}
            className="mt-1 w-full rounded-md border bg-background px-3 py-2 text-sm font-mono" />
          <p className="mt-1 text-xs text-muted-foreground">
            One document per line: the reference, then the amount. Headings, subtotals and
            ageing buckets are ignored.{" "}
            {parsed.length > 0 && (
              <span className="text-foreground">{parsed.length} line(s) read.</span>
            )}
          </p>
        </div>

        <div className="flex flex-wrap justify-end gap-2 mt-4">
          <Button type="button" variant="outline" onClick={onClose} disabled={running}>
            Close
          </Button>
          <Button type="button" onClick={() => void run()}
            disabled={running || !supplierId || parsed.length === 0}>
            {running ? <Loader2 className="w-4 h-4 animate-spin" />
              : <FileSearch className="w-4 h-4" />}
            Compare
          </Button>
        </div>

        {result && (
          <div className="mt-5 border-t pt-4 space-y-4">
            <p className="flex gap-2 text-sm">
              <CheckCircle2 className="w-4 h-4 shrink-0 mt-0.5 text-green-600" />
              <span>{result.message}</span>
            </p>

            <div className="grid grid-cols-2 sm:grid-cols-3 gap-3 text-sm">
              <Stat label="They claim" value={money(result.statement_claimed_total)} />
              <Stat label="We hold outstanding" value={money(result.our_outstanding_total)} />
              <Stat label="Difference" value={money(result.balance_difference)}
                warn={Math.abs(result.balance_difference) > 0.05} />
            </div>

            <ul className="space-y-2">
              {result.findings.map((finding) => (
                <li key={finding.reference} className="rounded-lg border p-3">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0">
                      <p className="text-sm font-medium break-words">{finding.reference}</p>
                      <p className="text-xs text-muted-foreground">
                        They say {money(finding.statement_amount)}
                        {finding.our_amount != null && ` · we hold ${money(finding.our_amount)}`}
                      </p>
                    </div>
                    <Badge className={
                      finding.status === "NOT_RECORDED" ? "bg-red-100 text-red-700"
                        : finding.status === "AMOUNT_DIFFERS" ? "bg-amber-100 text-amber-800"
                        : finding.status === "SETTLED_HERE" ? "bg-blue-100 text-blue-700"
                        : "bg-green-100 text-green-700"}>
                      {STATEMENT_STATUS_LABELS[finding.status]}
                    </Badge>
                  </div>
                  <p className="mt-2 text-xs text-muted-foreground">{finding.message}</p>
                  {finding.duplicates_here ? (
                    <p className="mt-1 flex gap-1 text-xs text-amber-700">
                      <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
                      {finding.duplicates_here} invoices here share this number.
                    </p>
                  ) : null}
                </li>
              ))}
            </ul>

            {result.not_on_statement.length > 0 && (
              <div className="rounded-lg border bg-muted/40 p-3">
                <p className="text-sm font-medium">
                  We hold {result.not_on_statement.length} document(s) this statement does
                  not mention
                </p>
                <p className="mt-1 text-xs text-muted-foreground">
                  Usually already settled. An unsettled one is worth a look — it is how a
                  duplicate capture on our side shows up.
                </p>
                <ul className="mt-2 space-y-1 text-xs">
                  {result.not_on_statement.map((row) => (
                    <li key={row.invoice_id} className="flex justify-between gap-3">
                      <span className="break-words">{row.invoice_number}</span>
                      <span className="tabular-nums shrink-0">
                        {money(row.our_amount)}
                        {row.settled ? " · paid" : " · unpaid"}
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

function Stat({ label, value, warn }: { label: string; value: string; warn?: boolean }) {
  return (
    <div className="rounded-lg border p-3">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className={`mt-1 font-semibold tabular-nums ${warn ? "text-amber-700" : ""}`}>
        {value}
      </p>
    </div>
  );
}
