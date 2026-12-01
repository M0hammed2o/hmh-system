import client from "./client";

/**
 * Reconciling supplier invoices against delivery notes.
 *
 * Separate from reconciliation.ts, which covers the purchase-order-anchored
 * ProcurementReconciliation record. This one is for material bought outside
 * the system, where there is no purchase order for either document to hang
 * off and the two have to be related directly.
 */

export type LinkStatus = "PROPOSED" | "CONFIRMED" | "REJECTED";

/** Derived, never stored — see invoice_delivery_link_service. */
export type ReconciliationState =
  | "AWAITING_INVOICE"
  | "AWAITING_DELIVERY_NOTE"
  | "PARTIALLY_INVOICED"
  | "FULLY_INVOICED"
  | "PARTIALLY_DELIVERED"
  | "FULLY_DELIVERED"
  | "RECONCILIATION_REQUIRED"
  | "DISCREPANCY_DETECTED";

export const STATE_LABELS: Record<ReconciliationState, string> = {
  AWAITING_INVOICE: "Awaiting invoice",
  AWAITING_DELIVERY_NOTE: "Awaiting delivery note",
  PARTIALLY_INVOICED: "Partially invoiced",
  FULLY_INVOICED: "Fully invoiced",
  PARTIALLY_DELIVERED: "Partially delivered",
  FULLY_DELIVERED: "Fully delivered",
  RECONCILIATION_REQUIRED: "Reconciliation required",
  DISCREPANCY_DETECTED: "Discrepancy detected",
};

export interface LinkSignal { name: string; weight: number; detail: string }

export interface LinkRationale {
  signals: LinkSignal[];
  explicit_reference: boolean;
  ambiguous?: boolean;
}

export interface Allocation {
  id: string;
  delivery_item_id: string;
  allocated_quantity: number | null;
  allocated_amount: number | null;
  notes: string | null;
}

export interface InvoiceDeliveryLink {
  id: string;
  project_id: string;
  invoice_id: string;
  delivery_id: string;
  status: LinkStatus;
  /** null on a link made by hand: there is no model behind a human decision. */
  confidence: number | null;
  method: string;
  rationale: LinkRationale | null;
  decided_at: string | null;
  created_at: string;
  allocations: Allocation[];
  invoice_number: string | null;
  invoice_total: number | null;
  invoice_date: string | null;
  delivery_reference: string | null;
  delivery_date: string | null;
  supplier_name: string | null;
}

export interface DeliveryLineState {
  delivery_item_id: string;
  description: string;
  quantity_received: number;
  quantity_invoiced: number;
  state: "NOT_INVOICED" | "PARTIALLY_INVOICED" | "FULLY_INVOICED" | "OVER_INVOICED";
}

export interface DeliveryReconciliation {
  delivery_id: string;
  state: ReconciliationState;
  confirmed_links: number;
  proposed_links: number;
  lines: DeliveryLineState[];
  links: InvoiceDeliveryLink[];
}

export interface InvoiceReconciliation {
  invoice_id: string;
  state: ReconciliationState;
  confirmed_links: number;
  proposed_links: number;
  allocated_lines: number;
  links: InvoiceDeliveryLink[];
}

export interface UnmatchedInvoice {
  invoice_id: string;
  invoice_number: string;
  invoice_date: string | null;
  total_amount: number | null;
  supplier_id: string;
  supplier_name: string | null;
  proposed_links: number;
}

export interface UnmatchedDelivery {
  delivery_id: string;
  delivery_reference: string | null;
  delivery_date: string | null;
  supplier_id: string;
  proposed_links: number;
}

const BASE = "/procurement/invoice-delivery";
const data = <T>(promise: Promise<{ data: { data: T } }>) => promise.then((r) => r.data.data);
/** Proposing reports what it found, so the message is worth keeping. */
const withMessage = <T>(promise: Promise<{ data: { data: T; message?: string } }>) =>
  promise.then((r) => ({ data: r.data.data, message: r.data.message ?? "" }));

export const invoiceDeliveryApi = {
  proposeForInvoice: (invoiceId: string, options: { auto_confirm_explicit?: boolean } = {}) =>
    withMessage<InvoiceDeliveryLink[]>(client.post(`${BASE}/invoices/${invoiceId}/propose`, options)),
  proposeForDelivery: (deliveryId: string, options: { auto_confirm_explicit?: boolean } = {}) =>
    withMessage<InvoiceDeliveryLink[]>(client.post(`${BASE}/deliveries/${deliveryId}/propose`, options)),

  linkByHand: (invoiceId: string, deliveryId: string) =>
    data<InvoiceDeliveryLink>(client.post(`${BASE}/links`, {
      invoice_id: invoiceId, delivery_id: deliveryId,
    })),
  confirm: (linkId: string) =>
    data<InvoiceDeliveryLink>(client.post(`${BASE}/links/${linkId}/confirm`)),
  reject: (linkId: string, reason?: string) =>
    data<InvoiceDeliveryLink>(client.post(`${BASE}/links/${linkId}/reject`,
      reason ? { reason } : {})),
  // PUT, because the body is the complete allocation state: a line left out
  // is removed, which is the only way to clear one.
  setAllocations: (linkId: string, allocations: Array<{
    delivery_item_id: string; allocated_quantity?: number | null;
    allocated_amount?: number | null; notes?: string | null;
  }>) =>
    data<InvoiceDeliveryLink>(client.put(`${BASE}/links/${linkId}/allocations`, { allocations })),

  forInvoice: (invoiceId: string) =>
    data<InvoiceReconciliation>(client.get(`${BASE}/invoices/${invoiceId}`)),
  forDelivery: (deliveryId: string) =>
    data<DeliveryReconciliation>(client.get(`${BASE}/deliveries/${deliveryId}`)),

  unmatchedInvoices: (projectId: string) =>
    data<UnmatchedInvoice[]>(client.get(
      `/projects/${projectId}/procurement/invoice-delivery/unmatched-invoices`)),
  unmatchedDeliveries: (projectId: string) =>
    data<UnmatchedDelivery[]>(client.get(
      `/projects/${projectId}/procurement/invoice-delivery/unmatched-deliveries`)),
  suggested: (projectId: string) =>
    data<InvoiceDeliveryLink[]>(client.get(
      `/projects/${projectId}/procurement/invoice-delivery/suggested`)),
};
