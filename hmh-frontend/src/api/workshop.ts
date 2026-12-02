import client from "./client";

export type MRPriority = "LOW" | "NORMAL" | "HIGH" | "URGENT";
export type WorkshopMRStatus = "DRAFT" | "SUBMITTED" | "APPROVED" | "REJECTED";

export interface WorkshopCategory {
  id: string;
  name: string;
  description: string | null;
  created_at: string;
  updated_at: string;
}

export interface WorkshopItem {
  id: string;
  category_id: string;
  name: string;
  part_number: string | null;
  unit: string;
  description: string | null;
  reorder_level: number | null;
  is_active: boolean;
  quantity_on_hand: number;
  // Both are @computed_field on WorkshopItemRead in
  // app/schemas/workshop.py, so the API returns them; they were simply
  // missing here, which made the stock list's category column look like a
  // mistake to the compiler.
  category_name: string | null;
  created_at: string;
  updated_at: string;
}

export interface WorkshopMRLineBrief {
  id: string;
  workshop_mr_id: string;
  item_id: string;
  quantity_requested: number;
  quantity_approved: number | null;
  preferred_supplier_id: string | null;
  remarks: string | null;
  item: { id: string; name: string; unit: string; part_number: string | null } | null;
}

export interface WorkshopMREmailLog {
  id: string;
  workshop_mr_id: string;
  supplier_id: string | null;
  sent_to_email: string;
  email_subject: string | null;
  status: "SENT" | "MOCK_SENT" | "FAILED";
  error_message: string | null;
  sent_at: string | null;
  created_at: string;
  supplier: { id: string; name: string; email: string | null } | null;
}

export interface WorkshopMRApproval {
  id: string;
  mr_id: string;
  approved_by: string | null;
  approved_at: string;
  is_override: boolean;
  notes: string | null;
  voter: { id: string; full_name: string; email: string } | null;
}

export interface WorkshopQuoteApproval {
  id: string;
  quote_id: string;
  approved_by: string | null;
  approved_at: string;
  is_override: boolean;
  notes: string | null;
  voter: { id: string; full_name: string; email: string } | null;
}

export interface WorkshopQuote {
  id: string;
  workshop_mr_id: string;
  supplier_id: string | null;
  supplier_name: string | null;
  quote_file_url: string | null;
  total_amount: number | null;
  currency: string;
  notes: string | null;
  status: "PENDING" | "APPROVED" | "REJECTED";
  rejection_reason: string | null;
  submitted_at: string | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
  approvals: WorkshopQuoteApproval[];
  vote_count: number;
  supplier: { id: string; name: string; email: string | null } | null;
}

export interface WorkshopPurchaseOrder {
  id: string;
  workshop_mr_id: string;
  quote_id: string | null;
  po_number: string;
  supplier_id: string | null;
  supplier_name: string | null;
  total_amount: number | null;
  currency: string;
  notes: string | null;
  status: "DRAFT" | "SENT" | "CANCELLED";
  po_file_url: string | null;
  sent_at: string | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
  supplier: { id: string; name: string; email: string | null } | null;
}

export interface WorkshopInvoice {
  id: string;
  workshop_mr_id: string;
  po_id: string | null;
  invoice_number: string | null;
  supplier_id: string | null;
  supplier_name: string | null;
  invoice_file_url: string | null;
  total_amount: number | null;
  currency: string;
  invoice_date: string | null;
  notes: string | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
  supplier: { id: string; name: string; email: string | null } | null;
}

export interface WorkshopDeliveryNote {
  id: string;
  workshop_mr_id: string;
  po_id: string | null;
  delivery_number: string | null;
  delivery_file_url: string | null;
  delivery_date: string | null;
  received_by_name: string | null;
  notes: string | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
}

export interface WorkshopMR {
  id: string;
  mr_number: string;
  site_id: string;
  vehicle_id: string;
  reason: string;
  status: WorkshopMRStatus;
  priority: MRPriority;
  needed_by_date: string | null;
  requested_by: string;
  approved_by: string | null;
  approved_at: string | null;
  rejection_reason: string | null;
  notes: string | null;
  created_at: string;
  updated_at: string;
  lines: WorkshopMRLineBrief[];
  approvals: WorkshopMRApproval[];
  vote_count: number;
  email_logs: WorkshopMREmailLog[];
  quotes: WorkshopQuote[];
  purchase_orders: WorkshopPurchaseOrder[];
  invoices: WorkshopInvoice[];
  delivery_notes: WorkshopDeliveryNote[];
  // Resolved names (embedded by backend)
  site: { id: string; name: string; site_type: string } | null;
  vehicle: { id: string; registration: string; name: string } | null;
}

export interface WorkshopIssuance {
  id: string;
  item_id: string;
  vehicle_id: string;
  workshop_mr_id: string | null;
  quantity_issued: number;
  issued_by: string;
  issued_at: string;
  notes: string | null;
  created_at: string;
  item: { id: string; name: string; unit: string; part_number: string | null } | null;
  vehicle: { id: string; registration: string; name: string } | null;
}

export interface WorkshopIssuanceCreate {
  item_id: string;
  vehicle_id: string;
  workshop_mr_id?: string | null;
  quantity_issued: number;
  notes?: string | null;
}

export interface WorkshopSupplierLink {
  id: string;
  category_id: string;
  supplier_id: string;
  is_preferred: boolean;
  category: { id: string; name: string; description: string | null } | null;
  supplier: { id: string; name: string; email: string | null } | null;
}

export interface WorkshopCategoryCreate {
  name: string;
  description?: string | null;
}

export interface WorkshopItemCreate {
  category_id: string;
  name: string;
  part_number?: string | null;
  unit?: string;
  description?: string | null;
  reorder_level?: number | null;
}

export interface WorkshopItemUpdate {
  name?: string;
  part_number?: string | null;
  unit?: string;
  description?: string | null;
  reorder_level?: number | null;
  is_active?: boolean;
}

export interface WorkshopSupplierLinkCreate {
  category_id: string;
  supplier_id: string;
  is_preferred?: boolean;
}

export interface WorkshopMRLineCreate {
  item_id: string;
  quantity_requested: number;
  preferred_supplier_id?: string;
  remarks?: string;
}

export interface WorkshopMRCreate {
  site_id: string;
  vehicle_id: string;
  reason: string;
  priority?: MRPriority;
  needed_by_date?: string | null;
  notes?: string | null;
  lines: WorkshopMRLineCreate[];
}

export const workshopApi = {
  listCategories: async (): Promise<WorkshopCategory[]> => {
    const res = await client.get<{ data: WorkshopCategory[] }>("/workshop/categories/");
    return res.data.data;
  },

  listItems: async (categoryId?: string): Promise<WorkshopItem[]> => {
    const params: Record<string, string> = { active_only: "true" };
    if (categoryId) params.category_id = categoryId;
    const res = await client.get<{ data: WorkshopItem[] }>("/workshop/items/", { params });
    return res.data.data;
  },

  listMRs: async (opts?: {
    site_id?: string;
    vehicle_id?: string;
    status?: WorkshopMRStatus;
  }): Promise<WorkshopMR[]> => {
    const params: Record<string, string> = {};
    if (opts?.site_id)    params.site_id    = opts.site_id;
    if (opts?.vehicle_id) params.vehicle_id = opts.vehicle_id;
    if (opts?.status)     params.status     = opts.status;
    const res = await client.get<{ data: WorkshopMR[] }>("/workshop/mrs/", { params });
    return res.data.data;
  },

  getMR: async (mrId: string): Promise<WorkshopMR> => {
    const res = await client.get<{ data: WorkshopMR }>(`/workshop/mrs/${mrId}`);
    return res.data.data;
  },

  createMR: async (body: WorkshopMRCreate): Promise<WorkshopMR> => {
    const res = await client.post<{ data: WorkshopMR }>("/workshop/mrs/", body);
    return res.data.data;
  },

  submitMR: async (mrId: string): Promise<WorkshopMR> => {
    const res = await client.post<{ data: WorkshopMR }>(`/workshop/mrs/${mrId}/submit`);
    return res.data.data;
  },

  approveMR: async (mrId: string): Promise<WorkshopMR> => {
    const res = await client.post<{ data: WorkshopMR }>(`/workshop/mrs/${mrId}/approve`);
    return res.data.data;
  },

  rejectMR: async (mrId: string, reason?: string): Promise<WorkshopMR> => {
    const res = await client.post<{ data: WorkshopMR }>(`/workshop/mrs/${mrId}/reject`, {
      reason: reason ?? null,
    });
    return res.data.data;
  },

  castVote: async (mrId: string, notes?: string): Promise<WorkshopMR> => {
    const res = await client.post<{ data: WorkshopMR }>(`/workshop/mrs/${mrId}/vote`, {
      notes: notes ?? null,
    });
    return res.data.data;
  },

  sendToSuppliers: async (mrId: string, forceResend = false): Promise<WorkshopMREmailLog[]> => {
    const res = await client.post<{ data: WorkshopMREmailLog[] }>(
      `/workshop/mrs/${mrId}/send-to-suppliers`,
      { force_resend: forceResend },
    );
    return res.data.data;
  },

  // ── Quotes ────────────────────────────────────────────────────────────────

  listQuotes: async (mrId: string): Promise<WorkshopQuote[]> => {
    const res = await client.get<{ data: WorkshopQuote[] }>("/workshop/quotes/", {
      params: { mr_id: mrId },
    });
    return res.data.data;
  },

  createQuote: async (body: {
    workshop_mr_id: string;
    supplier_id?: string | null;
    supplier_name?: string | null;
    total_amount?: number | null;
    currency?: string;
    notes?: string | null;
  }): Promise<WorkshopQuote> => {
    const res = await client.post<{ data: WorkshopQuote }>("/workshop/quotes/", body);
    return res.data.data;
  },

  uploadQuoteFile: async (quoteId: string, file: File): Promise<WorkshopQuote> => {
    const form = new FormData();
    form.append("file", file);
    const res = await client.post<{ data: WorkshopQuote }>(
      `/workshop/quotes/${quoteId}/upload-file`,
      form,
      { headers: { "Content-Type": "multipart/form-data" } },
    );
    return res.data.data;
  },

  castQuoteVote: async (quoteId: string, notes?: string): Promise<WorkshopQuote> => {
    const res = await client.post<{ data: WorkshopQuote }>(`/workshop/quotes/${quoteId}/vote`, {
      notes: notes ?? null,
    });
    return res.data.data;
  },

  approveQuote: async (quoteId: string): Promise<WorkshopQuote> => {
    const res = await client.post<{ data: WorkshopQuote }>(`/workshop/quotes/${quoteId}/approve`);
    return res.data.data;
  },

  rejectQuote: async (quoteId: string, reason?: string): Promise<WorkshopQuote> => {
    const res = await client.post<{ data: WorkshopQuote }>(`/workshop/quotes/${quoteId}/reject`, {
      reason: reason ?? null,
    });
    return res.data.data;
  },

  // ── Purchase Orders ───────────────────────────────────────────────────────

  listPOs: async (mrId: string): Promise<WorkshopPurchaseOrder[]> => {
    const res = await client.get<{ data: WorkshopPurchaseOrder[] }>("/workshop/pos/", {
      params: { mr_id: mrId },
    });
    return res.data.data;
  },

  generatePO: async (body: {
    workshop_mr_id: string;
    quote_id?: string | null;
    supplier_id?: string | null;
    supplier_name?: string | null;
    total_amount?: number | null;
    currency?: string;
    notes?: string | null;
  }): Promise<WorkshopPurchaseOrder> => {
    const res = await client.post<{ data: WorkshopPurchaseOrder }>("/workshop/pos/", body);
    return res.data.data;
  },

  uploadPOFile: async (poId: string, file: File): Promise<WorkshopPurchaseOrder> => {
    const form = new FormData();
    form.append("file", file);
    const res = await client.post<{ data: WorkshopPurchaseOrder }>(
      `/workshop/pos/${poId}/upload-file`,
      form,
      { headers: { "Content-Type": "multipart/form-data" } },
    );
    return res.data.data;
  },

  sendPO: async (poId: string): Promise<WorkshopPurchaseOrder> => {
    const res = await client.post<{ data: WorkshopPurchaseOrder }>(`/workshop/pos/${poId}/send`);
    return res.data.data;
  },

  // ── Invoices ──────────────────────────────────────────────────────────────

  listInvoices: async (mrId: string): Promise<WorkshopInvoice[]> => {
    const res = await client.get<{ data: WorkshopInvoice[] }>("/workshop/invoices/", {
      params: { mr_id: mrId },
    });
    return res.data.data;
  },

  createInvoice: async (body: {
    workshop_mr_id: string;
    po_id?: string | null;
    invoice_number?: string | null;
    supplier_id?: string | null;
    supplier_name?: string | null;
    total_amount?: number | null;
    currency?: string;
    invoice_date?: string | null;
    notes?: string | null;
  }): Promise<WorkshopInvoice> => {
    const res = await client.post<{ data: WorkshopInvoice }>("/workshop/invoices/", body);
    return res.data.data;
  },

  uploadInvoiceFile: async (invoiceId: string, file: File): Promise<WorkshopInvoice> => {
    const form = new FormData();
    form.append("file", file);
    const res = await client.post<{ data: WorkshopInvoice }>(
      `/workshop/invoices/${invoiceId}/upload-file`,
      form,
      { headers: { "Content-Type": "multipart/form-data" } },
    );
    return res.data.data;
  },

  // ── Delivery Notes ────────────────────────────────────────────────────────

  listDeliveryNotes: async (mrId: string): Promise<WorkshopDeliveryNote[]> => {
    const res = await client.get<{ data: WorkshopDeliveryNote[] }>("/workshop/delivery-notes/", {
      params: { mr_id: mrId },
    });
    return res.data.data;
  },

  createDeliveryNote: async (body: {
    workshop_mr_id: string;
    po_id?: string | null;
    delivery_number?: string | null;
    delivery_date?: string | null;
    received_by_name?: string | null;
    notes?: string | null;
  }): Promise<WorkshopDeliveryNote> => {
    const res = await client.post<{ data: WorkshopDeliveryNote }>("/workshop/delivery-notes/", body);
    return res.data.data;
  },

  uploadDeliveryFile: async (noteId: string, file: File): Promise<WorkshopDeliveryNote> => {
    const form = new FormData();
    form.append("file", file);
    const res = await client.post<{ data: WorkshopDeliveryNote }>(
      `/workshop/delivery-notes/${noteId}/upload-file`,
      form,
      { headers: { "Content-Type": "multipart/form-data" } },
    );
    return res.data.data;
  },

  // ── Categories ────────────────────────────────────────────────────────────

  createCategory: async (body: WorkshopCategoryCreate): Promise<WorkshopCategory> => {
    const res = await client.post<{ data: WorkshopCategory }>("/workshop/categories/", body);
    return res.data.data;
  },

  updateCategory: async (categoryId: string, body: WorkshopCategoryCreate): Promise<WorkshopCategory> => {
    const res = await client.patch<{ data: WorkshopCategory }>(`/workshop/categories/${categoryId}`, body);
    return res.data.data;
  },

  // ── Items ─────────────────────────────────────────────────────────────────

  createItem: async (body: WorkshopItemCreate): Promise<WorkshopItem> => {
    const res = await client.post<{ data: WorkshopItem }>("/workshop/items/", body);
    return res.data.data;
  },

  updateItem: async (itemId: string, body: WorkshopItemUpdate): Promise<WorkshopItem> => {
    const res = await client.patch<{ data: WorkshopItem }>(`/workshop/items/${itemId}`, body);
    return res.data.data;
  },

  adjustStock: async (itemId: string, quantityDelta: number): Promise<{ quantity_on_hand: number }> => {
    const res = await client.post<{ data: { quantity_on_hand: number } }>(
      `/workshop/items/${itemId}/adjust-stock`,
      { quantity_delta: quantityDelta },
    );
    return res.data.data;
  },

  // ── Supplier links ────────────────────────────────────────────────────────

  listSupplierLinks: async (categoryId?: string): Promise<WorkshopSupplierLink[]> => {
    const params: Record<string, string> = {};
    if (categoryId) params.category_id = categoryId;
    const res = await client.get<{ data: WorkshopSupplierLink[] }>("/workshop/supplier-links/", { params });
    return res.data.data;
  },

  createSupplierLink: async (body: WorkshopSupplierLinkCreate): Promise<WorkshopSupplierLink> => {
    const res = await client.post<{ data: WorkshopSupplierLink }>("/workshop/supplier-links/", body);
    return res.data.data;
  },

  deleteSupplierLink: async (linkId: string): Promise<void> => {
    await client.delete(`/workshop/supplier-links/${linkId}`);
  },

  // ── Issuances ─────────────────────────────────────────────────────────────

  listIssuances: async (opts?: { vehicle_id?: string; item_id?: string }): Promise<WorkshopIssuance[]> => {
    const params: Record<string, string> = {};
    if (opts?.vehicle_id) params.vehicle_id = opts.vehicle_id;
    if (opts?.item_id)    params.item_id    = opts.item_id;
    const res = await client.get<{ data: WorkshopIssuance[] }>("/workshop/issuances/", { params });
    return res.data.data;
  },

  issueParts: async (body: WorkshopIssuanceCreate): Promise<WorkshopIssuance> => {
    const res = await client.post<{ data: WorkshopIssuance }>("/workshop/issuances/", body);
    return res.data.data;
  },
};
