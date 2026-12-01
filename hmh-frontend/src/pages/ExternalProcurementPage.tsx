/**
 * External procurement — matching supplier invoices to delivery notes.
 *
 * For material bought outside the system. There is no purchase order for
 * either document to hang off, so the existing Reconciliation screen (which
 * is built around a ProcurementReconciliation record anchored on a PO) has
 * nothing to show. This screen relates the two documents directly.
 *
 * Three lists, because that is the actual shape of the job: invoices with
 * nothing behind them, delivery notes nobody has billed, and the pairs the
 * matcher thinks go together and wants a decision on.
 */
import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle, CheckCircle2, FileText, Link2, RefreshCw, Search, Truck, X,
} from "lucide-react";

import { projectsApi, type Project } from "@/api/projects";
import {
  invoiceDeliveryApi, STATE_LABELS,
  type InvoiceDeliveryLink, type UnmatchedDelivery, type UnmatchedInvoice,
} from "@/api/invoiceDeliveryLinks";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

const money = (n: number | null | undefined) =>
  n == null ? "—" : `R ${n.toLocaleString("en-ZA", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

const day = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleDateString("en-ZA", { day: "numeric", month: "short", year: "numeric" }) : "—";

type Tab = "suggested" | "invoices" | "deliveries";

const TABS: { key: Tab; label: string }[] = [
  { key: "suggested", label: "Suggested matches" },
  { key: "invoices", label: "Unmatched invoices" },
  { key: "deliveries", label: "Unmatched delivery notes" },
];

export default function ExternalProcurementPage() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectId, setProjectId] = useState("");
  const [tab, setTab] = useState<Tab>("suggested");
  const [suggested, setSuggested] = useState<InvoiceDeliveryLink[]>([]);
  const [invoices, setInvoices] = useState<UnmatchedInvoice[]>([]);
  const [deliveries, setDeliveries] = useState<UnmatchedDelivery[]>([]);
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    void projectsApi.list().then((rows) => {
      setProjects(rows);
      setProjectId((current) => current || rows[0]?.id || "");
    }).catch(() => setError("Could not load projects."));
  }, []);

  const reload = useCallback(async () => {
    if (!projectId) return;
    setLoading(true); setError("");
    try {
      const [s, i, d] = await Promise.all([
        invoiceDeliveryApi.suggested(projectId),
        invoiceDeliveryApi.unmatchedInvoices(projectId),
        invoiceDeliveryApi.unmatchedDeliveries(projectId),
      ]);
      setSuggested(s); setInvoices(i); setDeliveries(d);
    } catch (e: any) {
      setError(e?.response?.data?.message || "Could not load reconciliation data.");
    } finally { setLoading(false); }
  }, [projectId]);

  useEffect(() => { void reload(); }, [reload]);

  // Every mutation routes through here so a failure lands in the one banner
  // and never leaves a row spinning.
  const run = async (id: string, action: () => Promise<unknown>, message?: string) => {
    setBusyId(id); setError(""); setNotice("");
    try {
      await action();
      if (message) setNotice(message);
      await reload();
    } catch (e: any) {
      setError(e?.response?.data?.message || e?.response?.data?.detail || "Action failed.");
    } finally { setBusyId(""); }
  };

  const searchFor = (kind: "invoice" | "delivery", id: string, label: string) =>
    run(id, async () => {
      const { message } = kind === "invoice"
        ? await invoiceDeliveryApi.proposeForInvoice(id)
        : await invoiceDeliveryApi.proposeForDelivery(id);
      setNotice(`${label}: ${message}`);
      setTab("suggested");
    });

  return (
    <div className="p-4 sm:p-6 max-w-7xl mx-auto space-y-5 overflow-x-hidden">
      <div className="flex flex-col sm:flex-row sm:items-start sm:justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold flex items-center gap-2">
            <Link2 className="w-6 h-6 text-blue-600" />External procurement
          </h1>
          <p className="text-sm text-muted-foreground mt-1">
            Match supplier invoices to delivery notes for material bought outside the system,
            where there is no purchase order to tie them together.
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={() => void reload()} disabled={loading}>
          <RefreshCw className={`w-4 h-4 ${loading ? "animate-spin" : ""}`} />Refresh
        </Button>
      </div>

      <div className="max-w-md">
        <label htmlFor="ep-project" className="text-sm font-medium">Project</label>
        <select id="ep-project" value={projectId} onChange={(e) => setProjectId(e.target.value)}
          className="mt-1 h-10 w-full rounded-md border bg-background px-3 text-sm">
          <option value="">Choose a project</option>
          {projects.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
      </div>

      <div className="flex gap-2 overflow-x-auto pb-1 -mx-1 px-1">
        {TABS.map((t) => (
          <button key={t.key} onClick={() => setTab(t.key)}
            className={`whitespace-nowrap rounded-md px-3 py-2 text-sm font-medium ${
              tab === t.key ? "bg-primary text-primary-foreground"
                            : "bg-muted text-muted-foreground hover:text-foreground"}`}>
            {t.label}
            <span className="ml-2 opacity-70">
              {t.key === "suggested" ? suggested.length
                : t.key === "invoices" ? invoices.length : deliveries.length}
            </span>
          </button>
        ))}
      </div>

      {error && <div className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700">{error}</div>}
      {notice && <div className="rounded-lg border border-blue-200 bg-blue-50 p-3 text-sm text-blue-800">{notice}</div>}

      {!projectId ? <Empty text="Choose a project to reconcile." />
        : tab === "suggested" ? (
          suggested.length === 0
            ? <Empty text="Nothing is waiting for a decision. Use Find matches on an unmatched invoice or delivery note." />
            : <div className="grid gap-3">
                {suggested.map((link) => (
                  <SuggestionCard key={link.id} link={link} busy={busyId === link.id}
                    onConfirm={() => run(link.id, () => invoiceDeliveryApi.confirm(link.id),
                      "Linked. The invoice now has a delivery note behind it.")}
                    onReject={() => {
                      const reason = window.prompt(
                        `Reject this match?\n\nInvoice ${link.invoice_number} ↔ delivery note ${link.delivery_reference}\n\n` +
                        `It will not be suggested again. Why is it wrong? (optional)`);
                      if (reason === null) return;
                      void run(link.id, () => invoiceDeliveryApi.reject(link.id, reason || undefined),
                        "Rejected. This pair will not be suggested again.");
                    }} />
                ))}
              </div>
        ) : tab === "invoices" ? (
          invoices.length === 0
            ? <Empty text="Every invoice on this project has a delivery note behind it." />
            : <div className="grid gap-3">
                {invoices.map((inv) => (
                  <article key={inv.invoice_id} className="rounded-xl border p-4">
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div className="min-w-0">
                        <p className="font-semibold break-words">
                          <FileText className="w-4 h-4 inline mr-1 text-muted-foreground" />
                          {inv.invoice_number}
                        </p>
                        <p className="text-sm text-muted-foreground">
                          {inv.supplier_name || "Supplier"} · {day(inv.invoice_date)} · {money(inv.total_amount)}
                        </p>
                        <p className="text-xs text-muted-foreground mt-1">
                          {STATE_LABELS[inv.proposed_links ? "RECONCILIATION_REQUIRED" : "AWAITING_DELIVERY_NOTE"]}
                          {inv.proposed_links > 0 && ` · ${inv.proposed_links} suggestion(s) waiting`}
                        </p>
                      </div>
                      <Button size="sm" variant="outline" disabled={busyId === inv.invoice_id}
                        aria-label={`Find matches for invoice ${inv.invoice_number}`}
                        onClick={() => void searchFor("invoice", inv.invoice_id, inv.invoice_number)}>
                        <Search className="w-4 h-4" />Find matches
                      </Button>
                    </div>
                  </article>
                ))}
              </div>
        ) : (
          deliveries.length === 0
            ? <Empty text="Every delivery note on this project has been billed." />
            : <div className="grid gap-3">
                {deliveries.map((d) => (
                  <article key={d.delivery_id} className="rounded-xl border p-4">
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div className="min-w-0">
                        <p className="font-semibold break-words">
                          <Truck className="w-4 h-4 inline mr-1 text-muted-foreground" />
                          {d.delivery_reference || "Delivery note"}
                        </p>
                        <p className="text-sm text-muted-foreground">{day(d.delivery_date)}</p>
                        <p className="text-xs text-muted-foreground mt-1">
                          {STATE_LABELS[d.proposed_links ? "RECONCILIATION_REQUIRED" : "AWAITING_INVOICE"]}
                          {d.proposed_links > 0 && ` · ${d.proposed_links} suggestion(s) waiting`}
                        </p>
                      </div>
                      <Button size="sm" variant="outline" disabled={busyId === d.delivery_id}
                        aria-label={`Find matches for delivery note ${d.delivery_reference}`}
                        onClick={() => void searchFor("delivery", d.delivery_id, d.delivery_reference || "Delivery note")}>
                        <Search className="w-4 h-4" />Find matches
                      </Button>
                    </div>
                  </article>
                ))}
              </div>
        )}
    </div>
  );
}

function SuggestionCard({ link, busy, onConfirm, onReject }: {
  link: InvoiceDeliveryLink; busy: boolean; onConfirm: () => void; onReject: () => void;
}) {
  const ambiguous = link.rationale?.ambiguous === true;
  const explicit = link.rationale?.explicit_reference === true;
  return (
    <article className="rounded-xl border p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="font-semibold break-words">
            {link.invoice_number} <span className="text-muted-foreground">↔</span> {link.delivery_reference}
          </p>
          <p className="text-sm text-muted-foreground">
            {link.supplier_name || "Supplier"} · invoice {day(link.invoice_date)} {money(link.invoice_total)}
            {" · delivered "}{day(link.delivery_date)}
          </p>
        </div>
        {/* A manual link carries no confidence, so it shows what it is rather
            than a score the system did not compute. */}
        {link.confidence == null
          ? <Badge className="bg-muted text-muted-foreground">Linked by hand</Badge>
          : <Badge className={explicit
              ? "bg-green-100 text-green-700"
              : link.confidence >= 0.4 ? "bg-blue-100 text-blue-700" : "bg-muted text-muted-foreground"}>
              {Math.round(link.confidence * 100)}% confidence
            </Badge>}
      </div>

      {ambiguous && (
        <p className="mt-3 flex gap-1 text-sm text-amber-700">
          <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
          Another delivery note scores just as well. Check which one this invoice is really for
          before confirming — the evidence cannot tell them apart.
        </p>
      )}

      {/* The signals, in full. A proposal nobody can check is not reviewable,
          and that includes the checks that could not be made. */}
      {link.rationale?.signals?.length ? (
        <ul className="mt-3 space-y-1 text-xs text-muted-foreground">
          {link.rationale.signals.map((s, i) => (
            <li key={`${s.name}-${i}`} className="flex gap-2">
              <span className={`shrink-0 tabular-nums ${s.weight > 0 ? "text-foreground" : "opacity-60"}`}>
                {s.weight > 0 ? `+${s.weight.toFixed(2)}` : "—"}
              </span>
              <span>{s.detail}</span>
            </li>
          ))}
        </ul>
      ) : null}

      <div className="flex flex-wrap gap-2 mt-4 pt-3 border-t">
        <Button size="sm" disabled={busy}
          aria-label={`Confirm match ${link.invoice_number} to ${link.delivery_reference}`}
          onClick={onConfirm}>
          <CheckCircle2 className="w-4 h-4" />Confirm
        </Button>
        <Button size="sm" variant="outline" disabled={busy}
          className="text-destructive hover:text-destructive"
          aria-label={`Reject match ${link.invoice_number} to ${link.delivery_reference}`}
          onClick={onReject}>
          <X className="w-4 h-4" />Not a match
        </Button>
      </div>
    </article>
  );
}

function Empty({ text }: { text: string }) {
  return <div className="rounded-xl border border-dashed p-8 text-center text-sm text-muted-foreground">{text}</div>;
}
