import api from "@/lib/api";
import type { BillingStatus, CheckoutAnswer, Interval, SeatLevel, UsageReport } from "@/types/plans";
import type { User } from "@/types";

/** The firm's own plan with AutoAccounting (routes under /api/billing). */
export const plansApi = {
  status: () => api.get<BillingStatus>("/billing/status").then((r) => r.data),
  usage: () => api.get<UsageReport>("/billing/usage").then((r) => r.data),
  checkout: (plan: "pro" | "max" | "company", interval: Interval, seats?: { pro: number; max: number }) =>
    api.post<CheckoutAnswer>("/billing/checkout", { plan, interval, ...(seats ? { seats } : {}) }).then((r) => r.data),
  addSeats: (level: SeatLevel, add: number) =>
    api.post<{ url?: string; level?: SeatLevel; seats?: number }>("/billing/seats", { level, add }).then((r) => r.data),
  removeSeats: (level: SeatLevel, remove: number) =>
    api.post<{ level: SeatLevel; seats: number }>("/billing/seats", { level, remove }).then((r) => r.data),
  change: (plan: "pro" | "max" | "company", interval: Interval) =>
    api.post<{ ok?: boolean; portal?: string }>("/billing/change", { plan, interval }).then((r) => r.data),
  portal: () => api.get<{ url: string }>("/billing/portal").then((r) => r.data.url),
  pack: () => api.post<{ url: string }>("/billing/pack").then((r) => r.data.url),
  trial: () => api.post<{ token: string; user: User }>("/billing/trial").then((r) => r.data),
};

export const PLANS_PATH = "/accounting/plans";
export const OLD_PLAN_NOTICE = "Your old plan is still billed by Polar until you cancel it. Manage billing → cancel it.";
const MANILA = "Asia/Manila";

/** The space has a Polar plan still running (active, past due, or cancelled until its period end). */
export function livePolarPlan(s: BillingStatus, now: number = Date.now()): boolean {
  if (!s.plan_key || !["pro", "max", "company"].includes(s.plan_key)) return false;
  if (s.status === "active" || s.status === "past_due") return true;
  return s.status === "canceled" && !!s.period_end && new Date(s.period_end).getTime() > now;
}


/** Whether the signed-in person owns the space they are working in (the effective role is per space). */
export function ownsSpace(user: User | null | undefined): boolean {
  return user?.role === "enterprise";
}

/** Follow a billing URL our API returned (Polar checkout / portal): https only, or this site. */
export function followBillingUrl(url: unknown): boolean {
  if (typeof url !== "string") return false;
  try {
    const target = new URL(url, window.location.origin);
    if (target.protocol !== "https:" && target.origin !== window.location.origin) return false;
    window.location.assign(target.toString());
    return true;
  } catch {
    return false;
  }
}

/** USD cents as "$22", "$22.50"; with a period "$22/mo" or "$220/yr". */
export function usd(cents: number | null | undefined, per?: Interval): string {
  const value = Math.max(0, cents ?? 0) / 100;
  const text = `$${Number.isInteger(value) ? value.toLocaleString("en-US") : value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  return per === "month" ? `${text}/mo` : per === "year" ? `${text}/yr` : text;
}

/** "Jan 4": the day a page cycle resets, in Manila. */
export function manilaDay(iso: string): string {
  return new Intl.DateTimeFormat("en-US", { timeZone: MANILA, month: "short", day: "numeric" }).format(new Date(iso));
}

/** "Jan 4, 2027". */
export function manilaDate(iso: string): string {
  return new Intl.DateTimeFormat("en-US", { timeZone: MANILA, month: "short", day: "numeric", year: "numeric" }).format(new Date(iso));
}

/** "12:00 AM": a time of day in Manila (plain spaces; newer ICU puts a narrow no-break space before AM / PM). */
export function manilaTime(iso: string): string {
  return new Intl.DateTimeFormat("en-US", { timeZone: MANILA, hour: "numeric", minute: "2-digit", hour12: true })
    .format(new Date(iso))
    .replace(/[  ]/g, " ");
}

/** Whole days left until `iso` (at least 0), counting a part day as a day. */
export function daysLeft(iso: string, now: number = Date.now()): number {
  return Math.max(0, Math.ceil((new Date(iso).getTime() - now) / 86_400_000));
}
