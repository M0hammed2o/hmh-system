/**
 * Where a project's money is, stage by stage.
 *
 * The design problem this solves is a presentational one, and it is the whole
 * point of the component: a rand that has been committed, invoiced and paid
 * exists in three stages at once. Any layout that puts those three in a row of
 * tiles invites the reader to add them, and adding them reports three times the
 * spend on the same cement.
 *
 * So the stages are laid out as a **sequence with arrows**, not a row of
 * equals, each one labelled with where its figure comes from and whether it is
 * VAT-inclusive. The server's own `do_not_sum_note` is printed underneath
 * rather than paraphrased, because the warning has to survive somebody copying
 * this component into a different screen.
 */
import { useEffect, useState } from "react";
import { AlertTriangle, ArrowRight, Info, Loader2 } from "lucide-react";

import { boqFinancialApi, type BOQFinancialReport } from "@/api/boqFinancial";
import { Badge } from "@/components/ui/badge";

const rand = (value: number | null | undefined) =>
  value === null || value === undefined
    ? "—"
    : `R ${value.toLocaleString("en-ZA", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      })}`;

function Stage({
  title,
  amount,
  basis,
  source,
  tone = "neutral",
  children,
}: {
  title: string;
  amount: number | null;
  basis: "excl" | "incl";
  source: string;
  tone?: "neutral" | "warn";
  children?: React.ReactNode;
}) {
  return (
    <div
      className={`flex-1 min-w-[220px] rounded-lg border p-4 ${
        tone === "warn"
          ? "border-amber-300 bg-amber-50 dark:border-amber-800 dark:bg-amber-950/30"
          : "border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-900"
      }`}
    >
      <div className="flex items-baseline justify-between gap-2">
        <h4 className="text-sm font-medium text-slate-700 dark:text-slate-200">
          {title}
        </h4>
        <Badge variant="outline" className="text-[10px] uppercase tracking-wide">
          {basis === "excl" ? "excl VAT" : "incl VAT"}
        </Badge>
      </div>
      <p className="mt-1 text-xl font-semibold tabular-nums text-slate-900 dark:text-slate-50">
        {rand(amount)}
      </p>
      <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">from {source}</p>
      {children}
    </div>
  );
}

export default function LifecyclePanel({ projectId }: { projectId: string }) {
  const [report, setReport] = useState<BOQFinancialReport | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError("");
    boqFinancialApi
      .report(projectId)
      .then((data) => {
        if (!cancelled) setReport(data);
      })
      .catch((err) => {
        if (!cancelled) {
          setError(
            err?.response?.data?.message ??
              "The financial position could not be loaded.",
          );
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [projectId]);

  if (loading) {
    return (
      <div className="flex items-center gap-2 p-6 text-sm text-slate-500">
        <Loader2 className="h-4 w-4 animate-spin" />
        Loading the financial position…
      </div>
    );
  }

  if (error) {
    return (
      <div className="flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-800 dark:border-red-900 dark:bg-red-950/30 dark:text-red-200">
        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
        <span>{error}</span>
      </div>
    );
  }

  if (!report) return null;

  const headerOnly = report.invoiced.header_only_invoices;

  return (
    <div className="space-y-4">
      {/* The sequence. Arrows, not a tile row — see the file comment. */}
      <div className="flex flex-wrap items-stretch gap-3">
        <Stage
          title="Committed"
          amount={report.committed.total_excl_vat}
          basis="excl"
          source="purchase orders"
        >
          {report.committed.not_allocated_to_boq_excl_vat > 0 && (
            <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
              {rand(report.committed.not_allocated_to_boq_excl_vat)} not allocated to a
              BOQ item
            </p>
          )}
        </Stage>

        <div className="hidden items-center text-slate-300 sm:flex dark:text-slate-600">
          <ArrowRight className="h-5 w-5" />
        </div>

        <Stage
          title="Invoiced"
          amount={report.invoiced.header_total_incl_vat}
          basis="incl"
          source="invoice headers, net of credit notes"
        >
          {report.invoiced.credit_notes_incl_vat > 0 && (
            <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
              includes {rand(report.invoiced.credit_notes_incl_vat)} of credit notes
            </p>
          )}
          {report.invoiced.unallocated_excl_vat > 0 && (
            <p className="mt-1 text-xs text-amber-700 dark:text-amber-400">
              {rand(report.invoiced.unallocated_excl_vat)} on lines with no BOQ item
            </p>
          )}
        </Stage>

        <div className="hidden items-center text-slate-300 sm:flex dark:text-slate-600">
          <ArrowRight className="h-5 w-5" />
        </div>

        <Stage
          title="Paid"
          amount={report.paid.total_incl_vat}
          basis="incl"
          source="approved payments"
        >
          {report.paid.awaiting_approval_incl_vat > 0 && (
            <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
              {rand(report.paid.awaiting_approval_incl_vat)} awaiting approval, not
              counted
            </p>
          )}
        </Stage>
      </div>

      {/* What is still open. These two are genuinely separate amounts. */}
      <div className="flex flex-wrap gap-3">
        <Stage
          title="Outstanding commitment"
          amount={report.outstanding_commitment_excl_vat}
          basis="excl"
          source="committed less invoiced"
        />
        <Stage
          title="Outstanding liability"
          amount={report.outstanding_liability_incl_vat}
          basis="incl"
          source="invoiced less paid"
        />
      </div>

      {headerOnly.count > 0 && (
        <div className="flex items-start gap-2 rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs text-slate-600 dark:border-slate-700 dark:bg-slate-800/50 dark:text-slate-300">
          <Info className="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            <strong>{headerOnly.count}</strong>{" "}
            {headerOnly.count === 1 ? "invoice" : "invoices"} totalling{" "}
            {rand(headerOnly.total_incl_vat)} {headerOnly.count === 1 ? "has" : "have"}{" "}
            no line items. {headerOnly.note}
          </span>
        </div>
      )}

      {/* Printed, not paraphrased: the warning has to survive this component
          being copied into another screen. */}
      <div className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900 dark:border-amber-900 dark:bg-amber-950/30 dark:text-amber-200">
        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
        <span>
          <strong>These stages are not added together.</strong>{" "}
          {report.do_not_sum_note}
        </span>
      </div>

      <p className="text-xs text-slate-500 dark:text-slate-400">{report.vat_note}</p>

      {report.boq_items.length > 0 && (
        <div className="overflow-x-auto rounded-lg border border-slate-200 dark:border-slate-700">
          <table className="w-full min-w-[720px] text-sm">
            <thead className="bg-slate-50 text-left text-xs uppercase tracking-wide text-slate-500 dark:bg-slate-800 dark:text-slate-400">
              <tr>
                <th className="px-3 py-2 font-medium">BOQ item</th>
                <th className="px-3 py-2 text-right font-medium">Planned</th>
                <th className="px-3 py-2 text-right font-medium">Committed</th>
                <th className="px-3 py-2 text-right font-medium">Net invoiced</th>
                <th className="px-3 py-2 text-right font-medium">Variance</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
              {report.boq_items.map((item) => (
                <tr key={item.boq_item_id}>
                  <td className="px-3 py-2">
                    <span className="text-slate-800 dark:text-slate-100">
                      {item.description}
                    </span>
                    {item.warnings.map((warning) => (
                      <span
                        key={warning}
                        className="mt-1 block text-xs text-amber-700 dark:text-amber-400"
                      >
                        {warning}
                      </span>
                    ))}
                  </td>
                  <td className="px-3 py-2 text-right tabular-nums">
                    {rand(item.planned_total_excl_vat)}
                  </td>
                  <td className="px-3 py-2 text-right tabular-nums">
                    {rand(item.committed_excl_vat)}
                  </td>
                  <td className="px-3 py-2 text-right tabular-nums">
                    {rand(item.net_invoiced_excl_vat)}
                  </td>
                  <td
                    className={`px-3 py-2 text-right tabular-nums ${
                      (item.variance_against_plan_excl_vat ?? 0) > 0
                        ? "text-red-700 dark:text-red-400"
                        : "text-slate-600 dark:text-slate-300"
                    }`}
                  >
                    {rand(item.variance_against_plan_excl_vat)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
