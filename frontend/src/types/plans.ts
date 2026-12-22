/** The firm's own AutoAccounting plan (GET /api/billing/status, /usage). Prices are USD cents. */

export type PlanState = "active" | "trial" | "custom" | "lapsed";
export type SeatLevel = "pro" | "max";
export type Interval = "month" | "year";

export interface PlanPrice {
  key: string;
  name: string;
  kind: "personal" | "seats" | "pack" | "custom";
  price_month_cents: number | null;
  price_year_cents: number | null;
  pages: number | null;
  casper_tokens: number | null;
  seat_levels: Record<string, { pages?: number; casper_tokens?: number; price_month_cents?: number; price_year_cents?: number }> | null;
  min_seats: number | null;
  currency: "usd";
}

export interface BillingStatus {
  plan_key: string | null;
  plan_name: string | null;
  state: PlanState;
  status: string | null;
  seats: Record<string, number>;
  interval: Interval | null;
  period_end: string | null;
  trial_ends_at: string | null;
  cancel_at_period_end: boolean;
  pending_change: { to?: string; at?: string } | null;
  billing_configured: boolean;
  is_owner: boolean;
  /** Owner only: old Polar subscriptions still billing that we couldn't cancel. */
  orphans?: number;
  /** A seats plan below its minimum: no seat limits until a seat is added. */
  below_min_seats?: boolean;
  min_seats?: number | null;
  /** Owner only: a downgrade waiting for the next billing date. */
  scheduled?: { plan_key: string; plan_name: string; interval: Interval; at: string | null; level?: SeatLevel | null } | null;
  /** Owner only. */
  prices?: PlanPrice[];
}

export interface PageMeter {
  used: number;
  limit: number;
  pending?: number;
  used_pct: number;
  resets_at?: string;
}

export interface CasperMeter {
  used_pct: number;
  resets_at?: string;
}

export interface SeatUsage {
  user_id: string;
  name: string;
  level: SeatLevel;
  pages: PageMeter;
  casper: CasperMeter;
}

export interface UsageReport {
  /** null in a platform-admin space (never metered). */
  me: { pages: PageMeter; casper: CasperMeter } | null;
  pool?: number;
  /** Owners and managers only. */
  seats?: SeatUsage[];
}

/** POST /billing/checkout: Polar's URL. */
export interface CheckoutAnswer {
  url: string;
}

/** An upgrade's charge today, for the owner to confirm. */
export interface UpgradeQuote {
  charge_cents: number;
  credit_cents: number;
}

export interface ChangeAnswer {
  ok?: boolean;
  confirm?: UpgradeQuote;
  /** Company started, but the charge for the seats after the first failed. */
  seats_unpaid?: boolean;
  /** Credit left over when that happened: we settle it by hand. Null = Polar never confirmed the charge. */
  unused_credit_cents?: number | null;
}
