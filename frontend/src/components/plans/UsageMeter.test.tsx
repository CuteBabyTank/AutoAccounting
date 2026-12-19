import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import UsageMeter, { casperResting } from "@/components/plans/UsageMeter";
import { usd } from "@/lib/plans-api";

/** The text of each element, in order, from static markup (the bar itself has no text). */
function texts(html: string): string[] {
  return [...html.matchAll(/>([^<>]+)</g)].map((m) => m[1].replace(/&#x27;/g, "'"));
}

describe("UsageMeter", () => {
  const pages = { used: 1220, limit: 2000, used_pct: 61, resets_at: "2027-01-04T08:00:00+08:00" };
  const casper = { used_pct: 34, resets_at: "2026-12-20T00:00:00+08:00" };

  it("reads pages and Casper with their reset times in Manila", () => {
    const html = renderToStaticMarkup(<UsageMeter pages={pages} casper={casper} />);
    expect(texts(html)).toEqual(["Pages this cycle", "61% · Resets Jan 4", "Casper today", "34% · Resets at 12:00 AM"]);
    expect(html).toContain('aria-valuenow="61"');
    expect(html).toContain('aria-valuenow="34"');
  });

  it("shows the page pack only when it has pages", () => {
    expect(texts(renderToStaticMarkup(<UsageMeter pages={pages} pool={320} />))).toContain("Page pack: 320 pages left");
    expect(renderToStaticMarkup(<UsageMeter pages={pages} pool={0} />)).not.toContain("Page pack");
  });

  it("says when a resting Casper is back", () => {
    expect(casperResting("2026-12-20T00:00:00+08:00")).toBe("Casper is resting until 12:00 AM");
  });

  it("formats prices in dollars", () => {
    expect(usd(2200, "month")).toBe("$22/mo");
    expect(usd(100000, "year")).toBe("$1,000/yr");
    expect(usd(500)).toBe("$5");
  });
});
