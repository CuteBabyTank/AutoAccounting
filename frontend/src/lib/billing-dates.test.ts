import { describe, expect, it } from "vitest";
import { centavosText, datesLine, editedOffset, nextDates, nextFifth, occurrence, periodLabel, rebase, ruleProblem, toCentavos, type Rule } from "./billing-dates";

const r = (frequency: Rule["frequency"], anchor: string, over: Partial<Rule> = {}): Rule => ({
  frequency, anchor, endKind: "never", endDate: null, endCount: null, ...over,
});

// Mirrors backend/tests/test_aa_billing_schedule.py.
describe("billing dates", () => {
  it("clamps a month-end anchor from the anchor, not the previous date", () => {
    const rule = r("monthly", "2027-01-31");
    expect([0, 1, 2].map((i) => occurrence(rule, i))).toEqual(["2027-01-31", "2027-02-28", "2027-03-31"]);
    expect(occurrence(r("monthly", "2028-01-31"), 1)).toBe("2028-02-29");
  });

  it("steps biweekly and quarterly", () => {
    expect(occurrence(r("biweekly", "2027-01-05"), 2)).toBe("2027-02-02");
    expect(occurrence(r("quarterly", "2026-11-30"), 1)).toBe("2027-02-28");
    expect(occurrence(r("weekly", "2026-12-29"), 1)).toBe("2027-01-05");
  });

  it("clamps a Feb 29 yearly anchor in non-leap years", () => {
    const rule = r("yearly", "2028-02-29");
    expect([0, 1, 2, 3, 4].map((i) => occurrence(rule, i))).toEqual([
      "2028-02-29", "2029-02-28", "2030-02-28", "2031-02-28", "2032-02-29",
    ]);
  });

  it("ends on a date (inclusive) or after N statements", () => {
    const byDate = r("monthly", "2027-01-05", { endKind: "date", endDate: "2027-03-05" });
    expect(nextDates(byDate, 0, 10)).toEqual(["2027-01-05", "2027-02-05", "2027-03-05"]);
    const byCount = r("monthly", "2027-01-05", { endKind: "count", endCount: 4 });
    expect(nextDates(byCount, 2)).toEqual(["2027-03-05", "2027-04-05"]);
    expect(nextDates(byCount, 4)).toEqual([]);
  });

  it("skips statements already created", () => {
    expect(nextDates(r("monthly", "2027-01-05"), 3)).toEqual(["2027-04-05", "2027-05-05", "2027-06-05"]);
  });

  it("checks the end rule like the server", () => {
    expect(ruleProblem(r("monthly", "2027-01-05"))).toBeNull();
    expect(ruleProblem(r("monthly", "2027-01-05", { endKind: "date" }))).toBe("The end date must be on or after the first statement.");
    expect(ruleProblem(r("monthly", "2027-01-05", { endKind: "date", endDate: "2027-01-04" }))).toBe("The end date must be on or after the first statement.");
    expect(ruleProblem(r("monthly", "2027-01-05", { endKind: "date", endDate: "2027-01-05" }))).toBeNull();
    for (const bad of [null, 0, 601]) {
      expect(ruleProblem(r("monthly", "2027-01-05", { endKind: "count", endCount: bad }))).toBe("Number of statements must be between 1 and 600.");
    }
    expect(ruleProblem(r("monthly", "2027-01-05", { endKind: "count", endCount: 600 }))).toBeNull();
  });

  it("words {period} per frequency", () => {
    expect(periodLabel("monthly", "2027-01-05")).toBe("January 2027");
    expect(periodLabel("quarterly", "2027-05-01")).toBe("Q2 2027");
    expect(periodLabel("yearly", "2027-05-01")).toBe("2027");
    expect(periodLabel("weekly", "2027-01-05")).toBe("Jan 5 to Jan 11, 2027");
    expect(periodLabel("biweekly", "2027-01-05")).toBe("Jan 5 to Jan 18, 2027");
    expect(periodLabel("weekly", "2026-12-29")).toBe("Dec 29, 2026 to Jan 4, 2027");
  });

  it("picks the next 5th and words the preview", () => {
    expect(nextFifth("2026-12-05")).toBe("2026-12-05");
    expect(nextFifth("2026-12-06")).toBe("2027-01-05");
    expect(nextFifth("2027-01-03")).toBe("2027-01-05");
    expect(datesLine(["2027-01-05", "2027-02-05", "2027-03-05"])).toBe("Jan 5 · Feb 5 · Mar 5, 2027");
    expect(datesLine(["2026-12-05", "2027-01-05"])).toBe("Dec 5, 2026 · Jan 5, 2027");
  });

  it("works in whole centavos", () => {
    expect(toCentavos("8,000")).toBe(800000);
    expect(toCentavos("0.5")).toBe(50);
    expect(toCentavos("1.234")).toBeNull();
    expect(toCentavos("")).toBeNull();
    expect(centavosText(800050)).toBe("8000.50");
    expect(centavosText(5)).toBe("0.05");
  });
});

// Mirrors the rebase tests in backend/tests/test_aa_billing_schedule.py (Controller Ruling S).
describe("billing date rebase", () => {
  it("resumes after a pause with nothing back-dated", () => {
    const rule = r("monthly", "2027-01-05");
    const offset = rebase(rule, 2, "2027-05-20", occurrence(rule, 1));
    expect(nextDates({ ...rule, offset }, 2, 2)).toEqual(["2027-06-05", "2027-07-05"]);
  });

  it("re-counts a changed frequency from today, never repeating the last date", () => {
    const old = r("monthly", "2027-01-05");
    const weekly = r("weekly", "2027-02-26");
    const offset = editedOffset(old, weekly, 3, "2027-03-05", "2027-03-05");
    expect(nextDates({ ...weekly, offset }, 3, 1)).toEqual(["2027-03-12"]);
  });

  it("keeps the offset when nothing changed and starts at the anchor before any statement", () => {
    const saved = { ...r("monthly", "2027-01-05"), offset: 3 };
    expect(editedOffset(saved, r("monthly", "2027-01-05"), 2, "2027-06-01", "2027-02-05")).toBe(3);
    expect(editedOffset(saved, r("monthly", "2027-06-10"), 0, "2027-06-01", null)).toBe(0);
  });

  it("still ends after N statements made", () => {
    const rule = r("monthly", "2027-01-05", { endKind: "count", endCount: 4 });
    const offset = rebase(rule, 2, "2027-06-01", occurrence(rule, 1));
    expect(nextDates({ ...rule, offset }, 2, 10)).toEqual(["2027-06-05", "2027-07-05"]);
  });

  describe("after the anchor moved ahead (negative offset)", () => {
    const today = "2027-03-01";
    const lastIssued = "2027-02-05";
    const old = r("monthly", "2027-01-05");
    const moved = r("monthly", "2027-06-05");
    const offset = editedOffset(old, moved, 2, today, lastIssued);
    const saved = { ...moved, offset };

    it("goes negative and previews without throwing", () => {
      expect(offset).toBeLessThan(0);
      expect(() => nextDates(saved, 2, 3)).not.toThrow();
    });

    it("a frequency change and a resume stay on or after today and after the last statement", () => {
      const weekly = r("weekly", "2027-06-05");
      const w = editedOffset(saved, weekly, 2, today, lastIssued);
      const first = nextDates({ ...weekly, offset: w }, 2, 1)[0];
      expect(first >= today && first > lastIssued).toBe(true);
      const same = editedOffset(saved, saved, 2, today, lastIssued);
      expect(nextDates({ ...moved, offset: same }, 2, 1)[0] > lastIssued).toBe(true);
    });

    it("nextDates skips indexes before the anchor instead of throwing", () => {
      expect(nextDates({ ...moved, offset: -5 }, 2, 2)).toEqual(["2027-06-05", "2027-07-05"]);
    });

    it("a statement made today pushes the next date past today", () => {
      const weekly = r("weekly", "2027-01-01");
      const w = editedOffset(r("monthly", "2027-01-05"), weekly, 3, "2027-03-05", "2027-03-05");
      expect(nextDates({ ...weekly, offset: w }, 3, 1)[0] > "2027-03-05").toBe(true);
    });
  });
});
