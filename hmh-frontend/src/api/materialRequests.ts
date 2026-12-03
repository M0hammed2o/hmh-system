import client from "./client";

// The four states this listed were a subset of what the API returns: an
// MR also sits at PENDING_APPROVAL and STAFF_APPROVED (two-stage vote
// approval) and ends at CONVERTED_TO_PO or CLOSED. The short union made
// the project warehouse dispatch queue filter on a state tsc said could
// not occur. Mirrors RecordStatus in app/models/enums.py.
export type MRStatus =
  | "DRAFT" | "SUBMITTED" | "PENDING_APPROVAL" | "STAFF_APPROVED"
  | "APPROVED" | "REJECTED"
  | "CONVERTED_TO_PO" | "ORDERED" | "PARTIALLY_RECEIVED" | "RECEIVED"
  | "INVOICED" | "CLOSED" | "CANCELLED";
export type ProcurementCategory = "MATERIAL" | "FUEL";

export interface MRItem {
  id: string;
  material_request_id: string;
  item_id: string | null;
  boq_item_id: string | null;
  description: string;
  requested_quantity: number;
  quantity_requested: number;   // alias — backend serialises as requested_quantity
  unit: string | null;
  remarks: string | null;
  notes: string | null;
  created_at: string;
}

export interface MaterialRequest {
  id: string;
  request_number: string;
  project_id: string;
  site_id: string | null;
  lot_id: string | null;
  requested_by: string;
  requested_by_user_id: string;
  preferred_supplier_id: string | null;
  procurement_category: ProcurementCategory;
  priority: string;
  delivery_destination: string;
  status: MRStatus;
  requested_date: string;
  needed_by_date: string | null;
  notes: string | null;
  approved_by: string | null;
  approved_at: string | null;
  rejection_reason: string | null;
  created_at: string;
  updated_at: string;
  items: MRItem[];
  email_log: MREmailLog | null;
}

export interface MRItemCreate {
  description: string;
  // `requested_quantity` is canonical. app/schemas/material_request.py
  // accepts either spelling via AliasChoices and normalises to this one;
  // `quantity_requested` is kept only for callers written against the
  // older name.
  requested_quantity: number;
  /** @deprecated legacy alias -- send `requested_quantity`. */
  quantity_requested?: number;
  unit?: string | null;
  item_id?: string | null;
  boq_item_id?: string | null;
  preferred_supplier_id?: string | null;
  notes?: string | null;
}

export interface MREmailLog {
  id: string;
  status: "SENT" | "MOCK_SENT" | "FAILED";
  sent_to_email: string;
  sent_at: string | null;
  error_message: string | null;
  created_at: string;
}

export interface MaterialRequestCreate {
  site_id?: string | null;
  lot_id?: string | null;
  preferred_supplier_id?: string | null;
  procurement_category?: ProcurementCategory;
  delivery_destination?: "SITE_STORE" | "MAIN_WAREHOUSE" | null;
  needed_by_date?: string | null;
  notes?: string | null;
  items: MRItemCreate[];
}

export interface MaterialRequestUpdate {
  status?: MRStatus;
  needed_by_date?: string | null;
  notes?: string | null;
  rejection_reason?: string | null;
}

export const materialRequestsApi = {
  list: async (
    projectId: string,
    params?: { site_id?: string; status?: MRStatus }
  ): Promise<MaterialRequest[]> => {
    const res = await client.get<{ data: MaterialRequest[] }>(
      `/projects/${projectId}/material-requests/`,
      { params }
    );
    return res.data.data;
  },

  get: async (mrId: string): Promise<MaterialRequest> => {
    const res = await client.get<{ data: MaterialRequest }>(`/material-requests/${mrId}`);
    return res.data.data;
  },

  create: async (projectId: string, body: MaterialRequestCreate): Promise<MaterialRequest> => {
    const res = await client.post<{ data: MaterialRequest }>(
      `/projects/${projectId}/material-requests/`,
      body
    );
    return res.data.data;
  },

  update: async (mrId: string, body: MaterialRequestUpdate): Promise<MaterialRequest> => {
    const res = await client.patch<{ data: MaterialRequest }>(`/material-requests/${mrId}`, body);
    return res.data.data;
  },

  submit: async (mrId: string): Promise<MaterialRequest> => {
    const res = await client.post<{ data: MaterialRequest }>(`/material-requests/${mrId}/submit`);
    return res.data.data;
  },

  sendEmail: async (mrId: string): Promise<{ status: string; sent_to_email: string; sent_at: string | null; error: string | null }> => {
    const res = await client.post<{ data: { status: string; sent_to_email: string; sent_at: string | null; error: string | null } }>(
      `/material-requests/${mrId}/send-email`,
    );
    return res.data.data;
  },

  /**
   * Record that the supplier enquiry will not be emailed.
   *
   * Writes a SKIPPED log row, never a SENT one, so the pipeline and the screen
   * can still tell "deliberately not emailed" from "sent". Sending it later
   * still works and takes precedence. Refused once the supplier has already
   * been contacted, since then there is nothing to skip.
   */
  skipEmail: async (
    mrId: string,
    reason?: string,
  ): Promise<{ status: string; reason: string | null; skipped_at: string | null }> => {
    try {
      const res = await client.post<{
        data: { status: string; reason: string | null; skipped_at: string | null };
      }>(`/material-requests/${mrId}/skip-email`, { reason: reason ?? null });
      return res.data.data;
    } catch (err: unknown) {
      // Merging this release deploys the frontend via Vercel immediately and
      // the backend via Render not at all, so for the length of one backend
      // deploy this button exists in the browser while the route behind it
      // does not. FastAPI answers an unknown path with 404 and a known path
      // with the wrong method with 405, and the raw body for either is
      // "Not Found" / "Method Not Allowed" -- which, shown in the red strip on
      // a procurement screen, reads like the request is broken.
      //
      // So say what is actually true. The button is safely unavailable rather
      // than mysteriously failing, and nothing is written either way.
      const status = (err as { response?: { status?: number } })?.response?.status;
      if (status === 404 || status === 405) {
        throw {
          response: {
            data: {
              message:
                "Skipping the supplier email is not available on the server "
                + "yet — it arrives with the next backend deployment. Nothing "
                + "has been changed. Until then, use Resend Email, or record "
                + "the quote from the request itself.",
            },
          },
        };
      }
      throw err;
    }
  },

  getEmailLog: async (mrId: string): Promise<MREmailLog[]> => {
    const res = await client.get<{ data: MREmailLog[] }>(`/material-requests/${mrId}/email-log`);
    return res.data.data;
  },
};
