import { afterEach, describe, expect, it, vi } from "vitest";
import { followBillingUrl, pendingChangeAt } from "@/lib/plans-api";
import type { BillingStatus } from "@/types/plans";

function stubWindow() {
  const assign = vi.fn();
  vi.stubGlobal("window", { location: { origin: "http://localhost:3001", assign } });
  return assign;
}

describe("followBillingUrl", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("follows https and this site", () => {
    const assign = stubWindow();
    expect(followBillingUrl("https://sandbox.polar.sh/checkout/abc")).toBe(true);
    expect(followBillingUrl("/accounting/plans?checkout=1")).toBe(true);
    expect(assign.mock.calls).toEqual([["https://sandbox.polar.sh/checkout/abc"], ["http://localhost:3001/accounting/plans?checkout=1"]]);
  });

  it("follows only Polar's hosts off this site", () => {
    const assign = stubWindow();
    expect(followBillingUrl("https://polar.sh/acme/portal")).toBe(true);
    expect(followBillingUrl("https://buy.polar.sh/polar_cl_1")).toBe(true);
    for (const url of ["https://evil.example/pay", "https://polar.sh.evil.example/x", "https://evilpolar.sh/x", "http://polar.sh/x"]) {
      expect(followBillingUrl(url)).toBe(false);
    }
    expect(assign).toHaveBeenCalledTimes(2);
  });

  it("refuses script, data, plain http elsewhere and non-strings", () => {
    const assign = stubWindow();
    for (const url of ["javascript:alert(1)", "data:text/html,hi", "http://evil.example/pay", undefined, 42]) {
      expect(followBillingUrl(url)).toBe(false);
    }
    expect(assign).not.toHaveBeenCalled();
  });
});

describe("pendingChangeAt", () => {
  const NOW = Date.parse("2026-12-19T03:00:00Z");
  const base = { status: "custom", pending_change: { to: "pro", at: "2027-01-18T03:00:00Z" } } as unknown as BillingStatus;
  it("is the notice date while still on Custom and in the future", () => {
    expect(pendingChangeAt(base, NOW)).toBe("2027-01-18T03:00:00Z");
  });
  it("is gone once paid, past, or unreadable", () => {
    expect(pendingChangeAt({ ...base, status: "active" }, NOW)).toBeNull();
    expect(pendingChangeAt({ ...base, pending_change: { at: "2026-12-01T00:00:00Z" } }, NOW)).toBeNull();
    expect(pendingChangeAt({ ...base, pending_change: { at: "garbage" } }, NOW)).toBeNull();
    expect(pendingChangeAt({ ...base, pending_change: null }, NOW)).toBeNull();
  });
});
