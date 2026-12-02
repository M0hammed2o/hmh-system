import client from "./client";

export type MovementType =
  | "OPENING_BALANCE" | "DELIVERY_RECEIVED" | "USAGE"
  | "ADJUSTMENT_ADD" | "ADJUSTMENT_SUBTRACT"
  | "RETURN_TO_STORE" | "TRANSFER_IN" | "TRANSFER_OUT";

export interface StockLedgerEntry {
  id: string;
  project_id: string;
  site_id: string;
  lot_id: string | null;
  item_id: string;
  boq_item_id: string | null;
  movement_type: MovementType;
  reference_type: string;
  reference_id: string | null;
  quantity_in: number;
  quantity_out: number;
  unit: string | null;
  unit_cost: number | null;
  movement_date: string;
  entered_by: string | null;
  notes: string | null;
  created_at: string;
}

export interface StockBalance {
  project_id: string;
  site_id: string;
  lot_id: string | null;
  item_id: string;
  balance: number;
  last_movement_date: string | null;
  item_name: string | null;
  item_unit: string | null;
}

export interface UsageLog {
  id: string;
  project_id: string;
  site_id: string;
  lot_id: string | null;
  stage_id: string | null;
  item_id: string;
  boq_item_id: string | null;
  quantity_used: number;
  used_by_person_name: string | null;
  used_by_team_name: string | null;
  recorded_by_user_id: string;
  usage_date: string;
  comments: string | null;
  created_at: string;
}

export interface UsageLogCreate {
  site_id: string;
  item_id: string;
  quantity_used: number;
  lot_id?: string | null;
  stage_id?: string | null;
  boq_item_id?: string | null;
  used_by_person_name?: string | null;
  used_by_team_name?: string | null;
  usage_date?: string | null;
  comments?: string | null;
  /**
   * Justification for using more than the BOQ allocated.
   *
   * Belongs in the body: app/schemas/stock.py puts it on UsageLogCreate and
   * app/api/v1/stock.py passes body.overrun_reason into the service. It used
   * to be a third argument to recordUsage() that was never sent, so the
   * reason a site gave for an overrun was silently lost on the JSON path
   * while the multipart path recorded it.
   */
  overrun_reason?: string | null;
}

export const stockApi = {
  getBalances: async (projectId: string, siteId?: string): Promise<StockBalance[]> => {
    const res = await client.get<{ data: StockBalance[] }>("/stock/balances", {
      params: { project_id: projectId, ...(siteId ? { site_id: siteId } : {}) },
    });
    return res.data.data;
  },

  getLedger: async (
    projectId: string,
    params?: { site_id?: string; item_id?: string; limit?: number }
  ): Promise<StockLedgerEntry[]> => {
    const res = await client.get<{ data: StockLedgerEntry[] }>("/stock/ledger", {
      params: { project_id: projectId, ...params },
    });
    return res.data.data;
  },

  // `overrun_reason` travels inside `body`. It was previously a third
  // positional argument that this function never read, so it never
  // reached the server.
  recordUsage: async (projectId: string, body: UsageLogCreate): Promise<UsageLog> => {
    const res = await client.post<{ data: UsageLog }>("/stock/usage", body, {
      params: { project_id: projectId },
    });
    return res.data.data;
  },

  recordUsageWithEvidence: async (projectId: string, formData: FormData): Promise<UsageLog> => {
    const res = await client.post<{ data: UsageLog }>(
      `/stock/usage-with-evidence?project_id=${projectId}`,
      formData,
      { headers: { "Content-Type": "multipart/form-data" } },
    );
    return res.data.data;
  },

  issueToLot: async (body: {
    project_id: string;
    from_site_id: string;
    lot_id: string;
    item_id: string;
    quantity: number;
    notes?: string;
    overrun_reason?: string;
    unit_cost?: number;
  }): Promise<{ ledger_id: string; lot_id: string; quantity: number }> => {
    const res = await client.post<{ data: { ledger_id: string; lot_id: string; quantity: number } }>(
      "/stock/issue-to-lot", body
    );
    return res.data.data;
  },

  siteTransfer: async (body: {
    project_id: string;
    from_site_id: string;
    to_site_id: string;
    item_id: string;
    quantity: number;
    notes?: string;
    unit_cost?: number;
  }): Promise<{ out_ledger_id: string; in_ledger_id: string }> => {
    const res = await client.post<{ data: { out_ledger_id: string; in_ledger_id: string } }>(
      "/stock/site-transfer", body
    );
    return res.data.data;
  },
};
