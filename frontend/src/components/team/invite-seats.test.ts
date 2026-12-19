import { describe, expect, it, vi } from "vitest";
import { buySeatThenInvite, seatOffer, seatProblem } from "@/components/team/invite-seats";

const refusal = (detail: object, status = 409) => Object.assign(new Error("refused"), { response: { status, data: { detail } } });
const NO_SEAT = { code: "no_seat", message: "No free Pro seat. Add a seat to invite someone.", level: "pro", price_month_cents: 2200 };
const UPGRADE = { code: "upgrade", message: "Upgrade to Company to add people" };

describe("seatProblem / seatOffer", () => {
  it("reads only 409 upgrade / no_seat refusals", () => {
    expect(seatProblem(refusal(UPGRADE))?.code).toBe("upgrade");
    expect(seatProblem(refusal(NO_SEAT))?.price_month_cents).toBe(2200);
    expect(seatProblem(refusal(NO_SEAT, 400))).toBeNull();
    expect(seatProblem(refusal({ code: "other", message: "x" }))).toBeNull();
  });
  it("offers the Plans link on upgrade, to everyone", () => {
    expect(seatOffer(seatProblem(refusal(UPGRADE)), false, false, false)).toBe("plans");
    expect(seatOffer(seatProblem(refusal(UPGRADE)), true, false, false)).toBe("plans");
  });
  it("offers Add a seat to the owner only, and never after one was bought", () => {
    const p = seatProblem(refusal(NO_SEAT));
    expect(seatOffer(p, true, false, true)).toBe("add_seat");
    expect(seatOffer(p, false, false, true)).toBeNull();
    expect(seatOffer(p, true, true, true)).toBeNull();
  });
  it("never offers Add a seat on Custom or off the Company plan", () => {
    const custom = seatProblem(refusal({ code: "no_seat", message: "No free seat. Ask AutoAccounting to add a seat.", level: "pro", custom: true }));
    expect(custom?.custom).toBe(true);
    expect(seatOffer(custom, true, false, true)).toBeNull();
    expect(seatOffer(seatProblem(refusal(NO_SEAT)), true, false, false)).toBeNull();
  });
});

describe("buySeatThenInvite", () => {
  it("buys one seat and sends the invite once", async () => {
    const buy = vi.fn().mockResolvedValue({ level: "pro", seats: 4 });
    const invite = vi.fn().mockResolvedValue(undefined);
    expect(await buySeatThenInvite("pro", buy, invite)).toEqual({ bought: true, outcome: { kind: "sent" } });
    expect(buy).toHaveBeenCalledTimes(1);
    expect(invite).toHaveBeenCalledTimes(1);
  });
  it("a retry still refused no_seat is pending, never another purchase", async () => {
    const buy = vi.fn().mockResolvedValue({ level: "pro", seats: 4 });
    const invite = vi.fn().mockRejectedValue(refusal(NO_SEAT));
    const out = await buySeatThenInvite("pro", buy, invite);
    expect(out).toEqual({ bought: true, outcome: { kind: "pending" } });
    expect(buy).toHaveBeenCalledTimes(1);
    expect(invite).toHaveBeenCalledTimes(1);
    expect(seatOffer(seatProblem(refusal(NO_SEAT)), true, out.bought, true)).toBeNull();
  });
  it("a level with no subscription goes to checkout without retrying", async () => {
    const invite = vi.fn();
    const out = await buySeatThenInvite("max", vi.fn().mockResolvedValue({ url: "https://polar.test/c" }), invite);
    expect(out).toEqual({ bought: false, outcome: { kind: "checkout", url: "https://polar.test/c" } });
    expect(invite).not.toHaveBeenCalled();
  });
  it("a failed seat call buys nothing", async () => {
    const out = await buySeatThenInvite("pro", vi.fn().mockRejectedValue(new Error("down")), vi.fn());
    expect(out.bought).toBe(false);
    expect(out.outcome.kind).toBe("error");
  });
});
