export type UserRole = "admin" | "enterprise" | "manager" | "employee" | "unverified";

export interface User {
  id: string;
  email: string;
  nickname?: string | null;
  /** Profile picture as a data: URI (small WebP). */
  avatar?: string | null;
  role: UserRole;
  organization_name?: string | null;
  is_active: boolean;
  enterprise_id?: string | null;
  /** The space (firm id) this sign-in is acting in. */
  space_id?: string | null;
  pages_used?: number | null;
  budget?: number | null;
  created_at: string;
}

/** A member of the caller's firm (Team page). */
export interface Member {
  id: string;
  email: string;
  nickname?: string | null;
  role: UserRole;
  is_active: boolean;
  created_at: string;
  /** What this person can use (Team page); empty = full access, no level = the firm's Casper default. */
  access?: MemberAccess;
  access_summary?: string;
  can_edit_access?: boolean;
  /** The Company seat they hold. */
  seat_level?: "pro" | "max";
}

export type AssistantLevel = "off" | "read" | "write";

export interface MemberAccess {
  off: string[];
  assistant?: AssistantLevel | null;
}

/** One area a firm owner can turn on or off for a person. */
export interface AccessArea {
  key: string;
  label: string;
  group: string;
  description: string;
}

export interface FirmUsage {
  organization_name?: string | null;
  pages_used: number;
  year: number;
  month: number;
  budget: number;
  billing_enabled: boolean;
}

/** One row of the platform-admin account list. */
export interface Account {
  id: string;
  email: string;
  nickname?: string | null;
  role: UserRole;
  is_active: boolean;
  organization_name?: string | null;
  enterprise_id?: string | null;
  enterprise_email?: string | null;
  pages_used: number;
  budget: number;
  created_at: string;
}

export type BudgetOperation = "add" | "subtract" | "set";

/** Platform admin's maintenance switches: global state per feature, and each firm's overrides. */
export interface AdminFeatures {
  features: { key: string; label: string; group: string; description: string; enabled: boolean }[];
  overrides: Record<string, Record<string, boolean>>;
}

/** One firm's Extract format as the platform admin sees it (read only). */
export interface AdminExtractFormat {
  id: string;
  firm: string;
  name: string;
  base_key: string | null;
  version: number;
  deleted: boolean;
  updated_at: string | null;
  updated_by: string;
  fields: { key: string; label: string; type: string; scope: "header" | "row"; required: boolean; description: string }[];
  checks: { id: string; kind: string; level: "red" | "yellow"; sentence: string }[];
  prompt: string;
}

/** A space a person can work in: their own, or a firm they joined. */
export interface Space {
  firm_id: string;
  name: string;
  kind: "own" | "member";
  role: UserRole;
  current: boolean;
  members: number;
}

/** A pending invite on the Team page. */
export interface Invite {
  id: string;
  email: string;
  role: UserRole;
  invited_by_name?: string;
  expires_at: string;
  /** Whether the email went out (create / resend answers only). */
  sent?: boolean;
  /** Development only, when email isn't set up. */
  link?: string;
}

/** An invite waiting for the signed-in person (the Pending page). */
export interface MyInvite {
  id: string;
  firm_name: string;
  role: UserRole;
  expires_at: string;
}

/** What the public invite page shows. */
export interface InviteInfo {
  firm_name: string;
  inviter_name: string;
  role: UserRole;
  email_masked: string;
  expires_at: string;
  problem: string | null;
}

/** One plan row as the platform admin edits it. Prices are USD cents. */
export interface SeatLevel {
  pages: number;
  casper_tokens: number;
  price_month_cents: number;
  price_year_cents: number;
}

export interface AdminPlan {
  key: string;
  name: string;
  kind: "personal" | "seats" | "pack" | "custom";
  price_month_cents: number;
  price_year_cents: number;
  pages: number;
  casper_tokens: number;
  seat_levels: Record<string, SeatLevel> | null;
  min_seats: number;
  max_seats: number | null;
  public: boolean;
  sort: number;
  archived_at: string | null;
  polar_ready: boolean;
}

export interface AdminPlanEdit {
  name?: string;
  price_month_cents?: number;
  price_year_cents?: number;
  pages?: number;
  casper_tokens?: number;
  seat_levels?: Record<string, SeatLevel>;
  public?: boolean;
  archived?: boolean;
}

export interface CustomLimits {
  seats: number;
  pages: number;
  casper_tokens: number;
  ends_at?: string | null;
}

/** One firm's plan, state and this cycle's pages as the platform admin sees it. */
/** A Polar webhook event that carries an error (Platform admin → Plans). */
export interface AdminPolarEvent {
  id: string;
  type: string;
  error: string;
  received_at: string | null;
  processed_at: string | null;
  attempts: number;
}

export interface AdminFirmPlan {
  firm_id: string;
  name: string;
  email: string;
  members: number;
  pool_pages: number;
  plan_key: string | null;
  state: "active" | "trial" | "custom" | "lapsed";
  seats: Record<string, number> | null;
  pages_used: number;
  pages_limit: number;
  trial_ends_at: string | null;
  pending_change: { plan_key: string; at: string } | null;
  custom_limits: CustomLimits | null;
  resets_at: string | null;
}

export type AdminFirmPlanAction =
  | { custom: { seats: number; pages: number; casper_tokens: number; ends_at?: string | null } }
  | { extend_trial_days: number }
  | { grant_trial: true }
  | { move_to: string };
