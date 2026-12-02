import client from "./client";

/**
 * BOQ financial lifecycle — committed, invoiced, paid, and what is outstanding.
 *
 * The one rule to carry into any component built on this: **the stages are not
 * additive.** A rand that has been committed, invoiced and paid appears in all
 * three. The server returns `do_not_sum` naming the keys that must be kept
 * apart; a component that adds them reports three times the spend.
 */

export interface CommittedStage {
  label: string;
  source: string;
  total_excl_vat: number;
  allocated_to_boq_excl_vat: number;
  not_allocated_to_boq_excl_vat: number;
}

export interface HeaderOnlyInvoices {
  count: number;
  total_incl_vat: number;
  note: string;
}

export interface InvoicedStage {
  label: string;
  source: string;
  header_total_incl_vat: number;
  credit_notes_incl_vat: number;
  allocated_to_boq_excl_vat: number;
  credited_against_boq_excl_vat: number;
  net_allocated_to_boq_excl_vat: number;
  unallocated_excl_vat: number;
  header_only_invoices: HeaderOnlyInvoices;
}

export interface PaidStage {
  label: string;
  source: string;
  total_incl_vat: number;
  awaiting_approval_incl_vat: number;
}

export interface BOQItemPosition {
  boq_item_id: string;
  description: string;
  unit: string | null;
  planned_quantity: number | null;
  planned_total_excl_vat: number | null;
  committed_excl_vat: number;
  invoiced_excl_vat: number;
  invoiced_incl_vat: number;
  credited_excl_vat: number;
  net_invoiced_excl_vat: number;
  non_stock_charges_excl_vat: number;
  received_quantity: number;
  consumed_quantity: number;
  outstanding_commitment_excl_vat: number;
  variance_against_plan_excl_vat: number | null;
  invoice_line_count: number;
  warnings: string[];
}

export interface LifecycleSummary {
  project_id: string;
  committed: CommittedStage;
  invoiced: InvoicedStage;
  paid: PaidStage;
  outstanding_commitment_excl_vat: number;
  outstanding_liability_incl_vat: number;
  do_not_sum: string[];
  do_not_sum_note: string;
}

export interface BOQFinancialReport extends LifecycleSummary {
  boq_items: BOQItemPosition[];
  boq_item_count: number;
  vat_note: string;
}

export const boqFinancialApi = {
  report: (projectId: string) =>
    client
      .get<{ data: BOQFinancialReport }>(
        `/projects/${projectId}/boq-financial-position`,
      )
      .then((r) => r.data.data),

  summary: (projectId: string) =>
    client
      .get<{ data: LifecycleSummary }>(
        `/projects/${projectId}/boq-lifecycle-summary`,
      )
      .then((r) => r.data.data),
};

export default boqFinancialApi;
