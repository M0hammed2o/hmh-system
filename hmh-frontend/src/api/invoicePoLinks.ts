import client from "./client";

/**
 * Consolidated invoicing — many purchase orders to one invoice, and back.
 * Migration 0087.
 *
 * Separate from invoiceItems.ts (what an invoice is for) and from
 * invoiceDeliveryLinks.ts (what physically arrived). This module is about
 * what was *committed* and how much of that commitment an invoice discharges.
 */

export type POLinkStatus = "PROPOSED" | "CONFIRMED" | "REJECTED";

export type POLineState =
  | "NOT_INVOICED"
  | "PARTIALLY_INVOICED"
  | "FULLY_INVOICED"
  | "OVER_INVOICED";

export const PO_LINE_STATE_LABELS: Record<POLineState, string> = {
  NOT_INVOICED: "Not invoiced",
  PARTIALLY_INVOICED: "Part invoiced",
  FULLY_INVOICED: "Fully invoiced",
  OVER_INVOICED: "Over invoiced",
};

export type InvoicePOState =
  | "NO_PURCHASE_ORDER"
  | "LINKED_WITHOUT_LINE_DETAIL"
  | "PARTIALLY_ALLOCATED"
  | "FULLY_ALLOCATED";

export const INVOICE_PO_STATE_LABELS: Record<InvoicePOState, string> = {
  NO_PURCHASE_ORDER: "No purchase order",
  LINKED_WITHOUT_LINE_DETAIL: "Linked, no line detail",
  PARTIALLY_ALLOCATED: "Partly allocated",
  FULLY_ALLOCATED: "Fully allocated",
};

export interface LinkedPurchaseOrder {
  link_id: string;
  purchase_order_id: string;
  po_number: string | null;
  committed_total: number | null;
  status: POLinkStatus;
  confidence: number | null;
  basis: string | null;
}

export interface ProposedPOLink {
  link_id: string;
  purchase_order_id: string;
  confidence: number | null;
  basis: string | null;
}

export interface InvoicePOReconciliation {
  invoice_id: string;
  state: InvoicePOState;
  header_total: number;
  allocated_to_po_lines: number;
  unallocated: number;
  committed_total_across_orders: number | null;
  variance_against_commitment: number | null;
  over_commitment: boolean;
  purchase_orders: LinkedPurchaseOrder[];
  proposed: ProposedPOLink[];
}

export interface POLinePosition {
  po_item_id: string;
  description: string;
  unit: string | null;
  committed_quantity: number | null;
  committed_value: number | null;
  invoiced_quantity: number;
  invoiced_value: number;
  outstanding_quantity: number | null;
  outstanding_value: number | null;
  state: POLineState;
}

export interface PurchaseOrderPosition {
  purchase_order_id: string;
  committed_total: number | null;
  invoiced_total: number;
  invoiced_from_lines: number;
  invoiced_from_header_only_invoices: number;
  header_only_invoice_count: number;
  outstanding_commitment: number | null;
  invoice_count: number;
  proposed_link_count: number;
  lines: POLinePosition[];
}

export interface POAllocationWrite {
  po_item_id: string;
  invoice_item_id?: string | null;
  quantity?: number | null;
  amount?: number | null;
  notes?: string | null;
}

export interface AllocationResult {
  link_id: string;
  allocations: number;
  warnings: string[];
}

export const invoicePoLinksApi = {
  /** Which purchase orders this invoice covers, and whether the money agrees. */
  forInvoice: (invoiceId: string) =>
    client
      .get<{ data: InvoicePOReconciliation }>(
        `/invoices/${invoiceId}/purchase-orders`,
      )
      .then((r) => r.data.data),

  /** Relate this invoice to one more purchase order. */
  addLink: (invoiceId: string, purchaseOrderId: string, status: POLinkStatus = "CONFIRMED") =>
    client
      .post<{ data: InvoicePOReconciliation }>(
        `/invoices/${invoiceId}/purchase-orders`,
        { purchase_order_id: purchaseOrderId, status },
      )
      .then((r) => r.data.data),

  /** Search for purchase orders this invoice quotes. Idempotent. */
  match: (invoiceId: string) =>
    client
      .post<{ data: InvoicePOReconciliation }>(
        `/invoices/${invoiceId}/purchase-orders/match`,
        {},
      )
      .then((r) => r.data.data),

  setLinkStatus: (linkId: string, status: POLinkStatus) =>
    client
      .patch<{ data: InvoicePOReconciliation }>(`/invoice-po-links/${linkId}`, {
        status,
      })
      .then((r) => r.data.data),

  /** Replace the line-level allocations on one link. */
  setAllocations: (linkId: string, allocations: POAllocationWrite[]) =>
    client
      .put<{ data: AllocationResult }>(
        `/invoice-po-links/${linkId}/allocations`,
        { allocations },
      )
      .then((r) => r.data.data),

  /** What an order committed, what has been invoiced, what is outstanding. */
  purchaseOrderPosition: (poId: string) =>
    client
      .get<{ data: PurchaseOrderPosition }>(
        `/purchase-orders/${poId}/invoiced-position`,
      )
      .then((r) => r.data.data),
};

export default invoicePoLinksApi;
