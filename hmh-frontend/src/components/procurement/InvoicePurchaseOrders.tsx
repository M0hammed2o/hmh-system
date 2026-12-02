/**
 * Which purchase orders an invoice covers.
 *
 * This sits inside the proof pack an approver reads before releasing a payment,
 * because that is the moment the question matters: a consolidated invoice for
 * R26 600 against four orders is ordinary, and the same invoice against *no*
 * order is the thing to stop on.
 *
 * It shows one order or twelve with the same layout. Before migration 0087 an
 * invoice could reference exactly one, so a consolidated invoice silently
 * showed the first and the others stayed open as committed-but-never-invoiced.
 */
import { useCallback, useEffect, useState } from "react";
import { AlertTriangle, Check, Link2, Loader2, Search, X } from "lucide-react";

import {
  INVOICE_PO_STATE_LABELS,
  invoicePoLinksApi,
  type InvoicePOReconciliation,
} from "@/api/invoicePoLinks";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

const rand = (value: number | null | undefined) =>
  value === null || value === undefined
    ? "—"
    : `R ${value.toLocaleString("en-ZA", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      })}`;

export default function InvoicePurchaseOrders({
  invoiceId,
  canEdit = false,
}: {
  invoiceId: string;
  canEdit?: boolean;
}) {
  const [data, setData] = useState<InvoicePOReconciliation | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    setError("");
    try {
      setData(await invoicePoLinksApi.forInvoice(invoiceId));
    } catch (err: any) {
      setError(
        err?.response?.data?.message ??
          "The purchase orders for this invoice could not be loaded.",
      );
    } finally {
      setLoading(false);
    }
  }, [invoiceId]);

  useEffect(() => {
    void load();
  }, [load]);

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError("");
    try {
      await fn();
      await load();
    } catch (err: any) {
      setError(err?.response?.data?.message ?? "That did not work.");
    } finally {
      setBusy(false);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center gap-2 rounded-xl border p-4 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" />
        Loading purchase orders…
      </div>
    );
  }

  if (!data) return null;

  const noOrder = data.state === "NO_PURCHASE_ORDER";

  return (
    <div className="space-y-3 rounded-xl border p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Link2 className="h-4 w-4 text-muted-foreground" />
          <h3 className="text-sm font-semibold">Purchase orders</h3>
          <Badge variant={noOrder ? "outline" : "secondary"} className="text-xs">
            {INVOICE_PO_STATE_LABELS[data.state]}
          </Badge>
        </div>
        {canEdit && (
          <Button
            size="sm"
            variant="outline"
            disabled={busy}
            aria-label="Search for purchase orders this invoice quotes"
            onClick={() => void run(() => invoicePoLinksApi.match(invoiceId))}
          >
            <Search className="mr-1 h-4 w-4" />
            Find orders
          </Button>
        )}
      </div>

      {error && (
        <p className="flex items-start gap-1.5 text-xs text-destructive">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          {error}
        </p>
      )}

      {noOrder ? (
        <p className="text-sm text-muted-foreground">
          No purchase order is linked. That is normal for material bought outside
          the system — the invoice stands on its own.
        </p>
      ) : (
        <>
          <ul className="space-y-1.5">
            {data.purchase_orders.map((po) => (
              <li
                key={po.link_id}
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-muted/40 px-3 py-2 text-sm"
              >
                <span className="font-mono">{po.po_number ?? "—"}</span>
                <span className="tabular-nums text-muted-foreground">
                  committed {rand(po.committed_total)}
                </span>
              </li>
            ))}
          </ul>

          <dl className="grid grid-cols-2 gap-x-4 gap-y-1 text-xs sm:grid-cols-4">
            <div>
              <dt className="text-muted-foreground">Invoice total</dt>
              <dd className="tabular-nums font-medium">{rand(data.header_total)}</dd>
            </div>
            <div>
              <dt className="text-muted-foreground">Committed across orders</dt>
              <dd className="tabular-nums font-medium">
                {rand(data.committed_total_across_orders)}
              </dd>
            </div>
            <div>
              <dt className="text-muted-foreground">Allocated to lines</dt>
              <dd className="tabular-nums font-medium">
                {rand(data.allocated_to_po_lines)}
              </dd>
            </div>
            <div>
              <dt className="text-muted-foreground">Unallocated</dt>
              <dd className="tabular-nums font-medium">{rand(data.unallocated)}</dd>
            </div>
          </dl>

          {data.over_commitment && (
            <p className="flex items-start gap-1.5 rounded-lg bg-amber-50 p-2 text-xs text-amber-900 dark:bg-amber-950/30 dark:text-amber-200">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              This invoice is {rand(data.variance_against_commitment)} above what was
              committed. A price escalation or a surcharge is a normal reason — confirm
              it is one before paying.
            </p>
          )}
        </>
      )}

      {data.proposed.length > 0 && (
        <div className="space-y-1.5 border-t pt-3">
          <p className="text-xs font-medium text-muted-foreground">
            Suggested, not yet confirmed
          </p>
          {data.proposed.map((p) => (
            <div
              key={p.link_id}
              className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-dashed px-3 py-2 text-sm"
            >
              <span className="text-muted-foreground">{p.basis ?? "Possible match"}</span>
              {canEdit && (
                <span className="flex gap-1">
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={busy}
                    aria-label="Confirm this purchase order match"
                    onClick={() =>
                      void run(() =>
                        invoicePoLinksApi.setLinkStatus(p.link_id, "CONFIRMED"),
                      )
                    }
                  >
                    <Check className="h-4 w-4" />
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={busy}
                    aria-label="Reject this purchase order match"
                    onClick={() =>
                      void run(() =>
                        invoicePoLinksApi.setLinkStatus(p.link_id, "REJECTED"),
                      )
                    }
                  >
                    <X className="h-4 w-4" />
                  </Button>
                </span>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
