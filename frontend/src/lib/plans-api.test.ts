import { afterEach, describe, expect, it, vi } from "vitest";
import { followBillingUrl } from "@/lib/plans-api";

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

  it("refuses script, data, plain http elsewhere and non-strings", () => {
    const assign = stubWindow();
    for (const url of ["javascript:alert(1)", "data:text/html,hi", "http://evil.example/pay", undefined, 42]) {
      expect(followBillingUrl(url)).toBe(false);
    }
    expect(assign).not.toHaveBeenCalled();
  });
});
