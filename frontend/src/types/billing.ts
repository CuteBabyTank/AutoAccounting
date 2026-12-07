// Billing statements, schedules and settings (routers/accounting_billing.py). Money arrives as "8000.00" strings.

export type Frequency = "weekly" | "biweekly" | "monthly" | "quarterly" | "yearly";
export type EndKind = "never" | "date" | "count";
export type StatementStatus = "draft" | "sent" | "proof_received" | "paid" | "void";

export interface BillingLine {
  description: string;
  amount: string;
}

export interface StatementRow {
  id: string;
  number: string;
  company_id: string;
  company_name: string;
  schedule_id: string | null;
  status: StatementStatus;
  issue_date: string;
  due_date: string;
  period_label: string;
  subtotal: string;
  vat: string;
  total: string;
  sent_at: string | null;
  paid_at: string | null;
  send_error: string;
  thread_id: string | null;
  has_proof: boolean;
  /** Download name of the proof of payment, with its extension (null when there is none). */
  proof_name: string | null;
  overdue: boolean;
  /** "sending": the email is with the provider right now; "unsure": it stopped mid-send and may have gone out. */
  sending: "sending" | "unsure" | null;
}

export interface StatementList {
  total: number;
  unpaid_total: string;
  overdue_total: string;
  /** Firm-wide drafts "Send all ready" would send (client live with an email, not mid-send), at most 100. */
  ready_count: number;
  statements: StatementRow[];
}

export interface StatementDetail extends StatementRow {
  lines: BillingLine[];
  paid_note: string;
  proof_at: string | null;
  voided_at: string | null;
  created_at: string;
  pay_url: string;
}

export interface StatementIn {
  company_id: string;
  lines: BillingLine[];
  add_vat: boolean;
  issue_date?: string | null;
  due_days?: number | null;
}

export interface ScheduleRow {
  id: string;
  company_id: string;
  company_name: string;
  lines: BillingLine[];
  add_vat: boolean;
  subtotal: string;
  vat: string;
  total: string;
  frequency: Frequency;
  anchor_date: string;
  end_kind: EndKind;
  end_date: string | null;
  end_count: number | null;
  due_days: number;
  auto_send: boolean;
  active: boolean;
  created_count: number;
  /** Statement k falls on anchor step k + this (moved by a resume or a rule change; see billing-dates `rebase`). */
  occurrence_offset: number;
  last_issue_date: string | null;
  next_run_on: string | null;
  last_error: string;
  next_dates: string[];
  /** Why it makes nothing right now ("Paused", "No client email", "Client archived"), or null. */
  blocked: string | null;
}

export interface ScheduleIn {
  company_id: string;
  lines: BillingLine[];
  add_vat: boolean;
  frequency: Frequency;
  anchor_date: string;
  end_kind: EndKind;
  end_date: string | null;
  end_count: number | null;
  due_days: number;
  auto_send: boolean;
}

export type SchedulePatch = Partial<Omit<ScheduleIn, "company_id">> & { active?: boolean };

export interface BillingSettingsOut {
  billing_name: string;
  billing_address: string;
  billing_tin: string;
  statement_prefix: string;
  next_statement_no: number;
  next_number: string;
  default_due_days: number;
  /** The firm's name as Billing would default it. */
  default_name: string;
}

export type BillingSettingsIn = Partial<
  Pick<BillingSettingsOut, "billing_name" | "billing_address" | "billing_tin" | "statement_prefix" | "default_due_days">
>;

export interface PaymentMethod {
  id: string;
  label: string;
  details: string;
  position: number;
  has_qr: boolean;
  created_at: string;
}
