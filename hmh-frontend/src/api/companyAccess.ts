import client from "./client";

/**
 * Company access — who may reach which company's projects.
 *
 * Migration 0086 introduced the boundary and narrowed every account whose
 * companies followed from its existing project assignments. It deliberately
 * guessed at nothing else: inventing a company for an account is what makes an
 * access-control migration dangerous. In production it narrowed **no** accounts
 * and left nine reaching every company, which is the list `review()` returns.
 *
 * **This module is read-only on purpose.** The backend also exposes
 * `PUT /users/{id}/company-access`, which replaces a user's grants in full. It
 * is not wired up here: narrowing an account is a decision about who may see
 * which client's figures, and it belongs to an explicit, authorised action
 * rather than something reachable by accident from a review screen.
 */

export interface CompanyGrant {
  company_id: string;
  company_name: string | null;
  can_edit: boolean;
}

export interface CompanyAccess {
  user_id: string;
  full_name: string;
  email: string;
  role: string;
  company_scope: "ALL_COMPANIES" | "LISTED_COMPANIES";
  reaches_all_companies: boolean;
  grants: CompanyGrant[];
}

export interface UnresolvedUser {
  user_id: string;
  full_name: string;
  role: string;
  is_active: boolean;
  /** Companies that *could* be inferred, where some projects do have one. */
  inferable_company_ids: string[];
  /** Assigned projects with no company recorded — usually the real blocker. */
  projects_without_company: string[];
  reason: string;
}

export interface CompanyAccessReview {
  total_users: number;
  scoped_users: number;
  unresolved_users: UnresolvedUser[];
  /**
   * Projects with no company recorded. Setting a project's company resolves
   * every account assigned to it at once, which is why this number matters
   * more than the account count: it is usually the cheaper end to fix.
   */
  projects_without_company: number;
  note: string;
}

export const companyAccessApi = {
  /** The migration review. Requires OFFICE_ADMIN or above. */
  review: () =>
    client
      .get<{ data: CompanyAccessReview }>("/company-access/review")
      .then((r) => r.data.data),

  /** One account's scope and grants. Read-only. */
  forUser: (userId: string) =>
    client
      .get<{ data: CompanyAccess }>(`/users/${userId}/company-access`)
      .then((r) => r.data.data),
};

export default companyAccessApi;
