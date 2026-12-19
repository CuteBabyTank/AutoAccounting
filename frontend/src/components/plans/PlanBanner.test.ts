import { describe, expect, it } from "vitest";
import { bannerFor, LAPSED_BANNER } from "@/components/plans/PlanBanner";
import type { BillingStatus } from "@/types/plans";

const NOW = Date.parse("2026-12-19T03:00:00Z");
const base: BillingStatus = {
  plan_key: "trial", plan_name: "Trial", state: "trial", status: "trial", seats: { pro: 1 }, interval: null,
  period_end: null, trial_ends_at: "2027-01-01T03:00:00Z", cancel_at_period_end: false, pending_change: null,
  billing_configured: true, is_owner: true,
};

describe("bannerFor", () => {
  it("counts trial days for the owner only", () => {
    expect(bannerFor(base, true, NOW)).toEqual({ text: "Trial: 13 days left", tone: "info", link: { sep: " · ", label: "Choose a plan" } });
    expect(bannerFor(base, false, NOW)).toBeNull();
  });
  it("tells everyone a lapsed plan, with the link for the owner", () => {
    const lapsed = { ...base, state: "lapsed" as const };
    expect(bannerFor(lapsed, false, NOW)).toEqual({ text: LAPSED_BANNER, tone: "error" });
    expect(bannerFor(lapsed, true, NOW)?.link?.label).toBe("Choose a plan");
  });
  it("names the day a plan changes", () => {
    const moving = { ...base, state: "custom" as const, status: "custom", pending_change: { to: "pro", at: "2027-01-18T03:00:00Z" } };
    expect(bannerFor(moving, true, NOW)).toEqual({ text: "Your plan changes on Jan 18, 2027", tone: "info", link: { sep: ": ", label: "choose a plan" } });
  });
  it("drops the change notice once a paid plan is active or the date has passed", () => {
    const paid = { ...base, state: "active" as const, status: "active", pending_change: { to: "pro", at: "2027-01-18T03:00:00Z" } };
    expect(bannerFor(paid, true, NOW)).toBeNull();
    const past = { ...base, state: "custom" as const, status: "custom", pending_change: { to: "pro", at: "2026-12-01T03:00:00Z" } };
    expect(bannerFor(past, true, NOW)).toBeNull();
  });
});
