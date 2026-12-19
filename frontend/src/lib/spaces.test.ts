import { describe, expect, it } from "vitest";
import { pickFallback, spaceLabel } from "./spaces";
import type { Space } from "@/types";

const s = (over: Partial<Space>): Space => ({
  firm_id: "f1", name: "Firm", kind: "member", role: "employee", current: false, members: 3, ...over,
});

describe("spaceLabel", () => {
  it("calls a joined space Company", () => {
    expect(spaceLabel(s({ kind: "member" }))).toBe("Company");
  });
  it("calls an own space used alone Personal", () => {
    expect(spaceLabel(s({ kind: "own", members: 1 }))).toBe("Personal");
  });
  it("calls an own space with other members Company", () => {
    expect(spaceLabel(s({ kind: "own", members: 4 }))).toBe("Company");
  });
});

describe("pickFallback", () => {
  it("prefers a member space", () => {
    const own = s({ firm_id: "own", kind: "own" });
    const joined = s({ firm_id: "joined", kind: "member" });
    expect(pickFallback([own, joined])?.firm_id).toBe("joined");
  });
  it("falls back to the own space", () => {
    expect(pickFallback([s({ firm_id: "own", kind: "own" })])?.firm_id).toBe("own");
  });
  it("is null with no spaces", () => {
    expect(pickFallback([])).toBeNull();
  });
});
