import client from "./client";

/**
 * Supplier invoice line items, external invoice capture, credit notes, and
 * the material position — migrations 0084 and 0085.
 *
 * Separate from invoices.ts, which is the invoice header, and from
 * invoiceDeliveryLinks.ts, which relates the two documents. This module is
 * what the invoice is actually *for*.
 */

export type VatTreatment = "STANDARD" | "ZERO_RATED" | "EXEMPT" | "NON_VATABLE";
export type LineType =
  | "MATERIAL" | "TRANSPORT" | "FUEL_LEVY" | "DISCOUNT" | "ROUNDING" | "OTHER";
export type LineSource = "MANUAL" | "AI_EXTRACTED" | "IMPORTED";

export const VAT_TREATMENT_LABELS: Record<VatTreatment, string> = {
  STANDARD: "Standard rated",
  ZERO_RATED: "Zero rated",
  EXEMPT: "Exempt",
  NON_VATABLE: "Not vatable",
};

export const LINE_TYPE_LABELS: Record<LineType, string> = {
  MATERIAL: "Material",
  TRANSPORT: "Transport",
  FUEL_LEVY: "Fuel levy",
  DISCOUNT: "Discount",
  ROUNDING: "Rounding",
  OTHER: "Other",
};

/** Only material lines can be reconciled against a delivery note. */
export const isDeliverable = (lineType: LineType) => lineType === "MATERIAL";

export interface InvoiceItem {
  id: string;
  invoice_id: string;
  line_number: number;
  supplier_product_code: string | null;
  /** Verbatim, as the supplier printed it. Never overwritten by a correction. */
  description: string;
  normalised_description: string | null;
  item_id: string | null;
  quantity: number | null;
  unit: string | null;
  unit_price_excl_vat: number | null;
  discount_amount: number | null;
  discount_percent: number | null;
  vat_treatment: VatTreatment;
  vat_rate: number | null;
  vat_amount: number | null;
  line_total_excl_vat: number | null;
  line_total_incl_vat: number | null;
  line_type: LineType;
  project_id: string | null;
  site_id: string | null;
  boq_item_id: string | null;
  source_document_id: string | null;
  /** Null on a typed line: there is no model behind a human reading. */
  extraction_confidence: number | null;
  source: LineSource;
  notes: string | null;
  created_at: string;
  updated_at: string;
  /** Decorated on read from confirmed allocations, never stored. */
  delivered_quantity: number | null;
  outstanding_quantity: number | null;
}

export interface InvoiceItemWrite {
  description: string;
  supplier_product_code?: string | null;
  item_id?: string | null;
  quantity?: number | null;
  unit?: string | null;
  unit_price_excl_vat?: number | null;
  discount_amount?: number | null;
  discount_percent?: number | null;
  vat_treatment?: VatTreatment;
  vat_rate?: number | null;
  vat_amount?: number | null;
  line_total_excl_vat?: number | null;
  line_total_incl_vat?: number | null;
  line_type?: LineType;
  project_id?: string | null;
  site_id?: string | null;
  boq_item_id?: string | null;
  source?: LineSource;
  notes?: string | null;
}

/**
 * The lines compared with the header the supplier printed.
 *
 * A finding, not a correction: the header stays authoritative, and a
 * DISCREPANCY is a question about the paper document rather than a number
 * for the system to adjust.
 */
export interface HeaderReconciliation {
  state: "NO_LINES" | "BALANCED" | "PARTIAL_LINES" | "DISCREPANCY";
  header_total: number | null;
  line_total: number | null;
  difference: number | null;
  tolerance: number | null;
  message: string;
  line_count: number;
  subtotal_excl_vat: number | null;
  vat_amount: number | null;
  total_incl_vat: number | null;
  by_vat_treatment: Record<string, { excl_vat: number; vat: number; lines: number }>;
  by_line_type: Record<string, number>;
  lines_without_amount: number;
  warnings?: string[];
  allocations_discarded?: number;
}

export interface MaterialRow {
  key_type: "item" | "description";
  key: string;
  description: string;
  unit: string | null;
  item_id: string | null;
  invoiced_quantity: number;
  delivered_quantity: number;
  reconciled_quantity: number;
  returned_quantity: number;
  invoiced_value: number;
  invoiced_lines: number;
  delivered_lines: number;
  /** Paid for and not received. */
  outstanding_delivery_quantity: number;
  /** Received and not yet billed — cost the project does not know it has. */
  outstanding_invoicing_quantity: number;
  unreconciled_delivered_quantity: number;
  financial_variance: number;
  supplier_names: string[];
}

export interface MaterialPosition {
  project_id: string;
  materials: MaterialRow[];
  material_count: number;
  with_outstanding_delivery: number;
  with_outstanding_invoicing: number;
  note: string;
}

export interface LineSuggestion {
  invoice_item_id: string;
  invoice_description: string;
  invoice_quantity: number | null;
  invoice_unit: string | null;
  delivery_item_id: string;
  delivery_description: string;
  delivery_quantity: number;
  delivery_unit: string | null;
  similarity: number;
  /** Already capped at what was delivered and is still unclaimed. */
  suggested_quantity: number | null;
  unit_basis: string;
  notes: string | null;
}

export interface LineSuggestions {
  link_id: string;
  suggestions: LineSuggestion[];
  unmatched_invoice_lines: Array<{
    invoice_item_id: string; description: string; quantity: number | null; unit: string | null;
  }>;
  unmatched_delivery_lines: Array<{
    delivery_item_id: string; description: string;
    quantity_received?: number; unit?: string | null;
  }>;
  message: string;
}

export interface StatementFinding {
  reference: string;
  statement_amount: number;
  status: "RECORDED" | "AMOUNT_DIFFERS" | "NOT_RECORDED" | "SETTLED_HERE";
  invoice_id: string | null;
  our_amount: number | null;
  difference: number | null;
  duplicates_here?: number | null;
  message: string;
}

export interface StatementReconciliation {
  supplier_id: string;
  supplier_name: string;
  project_id: string | null;
  lines_examined: number;
  counts: Record<string, number>;
  findings: StatementFinding[];
  not_on_statement: Array<{
    invoice_id: string; invoice_number: string; our_amount: number;
    invoice_date: string | null; settled: boolean;
  }>;
  statement_claimed_total: number;
  statement_declared_total: number | null;
  our_outstanding_total: number;
  balance_difference: number;
  /** Always false. A statement restates invoices already recorded. */
  liability_created: boolean;
  message: string;
}

export const STATEMENT_STATUS_LABELS: Record<StatementFinding["status"], string> = {
  RECORDED: "Recorded here",
  AMOUNT_DIFFERS: "Amount differs",
  NOT_RECORDED: "Not recorded here",
  SETTLED_HERE: "Already paid",
};

export interface ExternalInvoiceResult {
  invoice: {
    id: string; invoice_number: string; supplier_id: string; project_id: string;
    total_amount: number; purchase_order_id: string | null; document_kind: string;
    invoice_date: string | null; status: string;
  };
  line_reconciliation: HeaderReconciliation | null;
  proposed_links: Array<{
    link_id: string; delivery_id: string; status: string;
    confidence: number | null; method: string;
  }>;
}

const data = <T>(promise: Promise<{ data: { data: T } }>) => promise.then((r) => r.data.data);
const withMessage = <T>(promise: Promise<{ data: { data: T; message?: string } }>) =>
  promise.then((r) => ({ data: r.data.data, message: r.data.message ?? "" }));

export const invoiceItemsApi = {
  list: (invoiceId: string) =>
    data<InvoiceItem[]>(client.get(`/invoices/${invoiceId}/items`)),

  // PUT, because the body is the complete set of lines: a line left out is
  // removed, which is the only way to drop one captured in error from a scan.
  replace: (invoiceId: string, items: InvoiceItemWrite[]) =>
    withMessage<HeaderReconciliation>(client.put(`/invoices/${invoiceId}/items`, { items })),

  add: (invoiceId: string, item: InvoiceItemWrite) =>
    data<InvoiceItem>(client.post(`/invoices/${invoiceId}/items`, item)),

  update: (itemId: string, changes: Partial<InvoiceItemWrite>) =>
    data<InvoiceItem>(client.patch(`/invoice-items/${itemId}`, changes)),

  remove: (itemId: string) =>
    withMessage<{ deleted: string; allocations_discarded: number; remaining_lines: number }>(
      client.delete(`/invoice-items/${itemId}`)),

  headerReconciliation: (invoiceId: string) =>
    data<HeaderReconciliation>(client.get(`/invoices/${invoiceId}/line-reconciliation`)),

  createExternal: (projectId: string, body: {
    supplier_id?: string | null; supplier_name?: string | null;
    invoice_number: string; invoice_date?: string | null; due_date?: string | null;
    site_id?: string | null; subtotal_amount?: number | null; vat_amount?: number | null;
    total_amount: number; vat_rate_used?: number | null; payment_terms?: string | null;
    notes?: string | null; items?: InvoiceItemWrite[]; auto_match?: boolean;
  }) =>
    withMessage<ExternalInvoiceResult>(
      client.post(`/projects/${projectId}/procurement/external-invoices`, body)),

  createCreditNote: (projectId: string, body: {
    supplier_id: string; credit_note_number: string; credits_invoice_id?: string | null;
    credit_note_date?: string | null; site_id?: string | null;
    subtotal_amount?: number | null; vat_amount?: number | null;
    // Supplied positive; stored negative so it reduces what is owed.
    total_amount: number; reason?: string | null; items?: InvoiceItemWrite[];
  }) =>
    withMessage<ExternalInvoiceResult["invoice"]>(
      client.post(`/projects/${projectId}/procurement/credit-notes`, body)),

  materialPosition: (projectId: string) =>
    data<MaterialPosition>(client.get(
      `/projects/${projectId}/procurement/invoice-delivery/material-position`)),

  suggestedLines: (linkId: string) =>
    data<LineSuggestions>(client.get(
      `/procurement/invoice-delivery/links/${linkId}/suggested-lines`)),

  rematch: (projectId: string) =>
    withMessage<{
      invoices_examined: number; deliveries_examined: number;
      links_proposed: number; links_auto_confirmed: number;
    }>(client.post(`/projects/${projectId}/procurement/invoice-delivery/rematch`)),

  reconcileStatement: (supplierId: string, body: {
    project_id: string;
    lines: Array<{ reference: string; amount: number }>;
    statement_total?: number | null; statement_date?: string | null;
  }) =>
    withMessage<StatementReconciliation>(
      client.post(`/suppliers/${supplierId}/statement-reconciliation`, body)),
};
