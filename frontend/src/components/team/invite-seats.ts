import type { AxiosError } from "axios";
import type { SeatLevel } from "@/types/plans";

/** A 409 refusal from the invite route: `upgrade` (a personal plan) or `no_seat` (Company, no free seat). */
export type SeatProblem = {
  code: "upgrade" | "no_seat";
  message: string;
  level?: SeatLevel;
  price_month_cents?: number;
  /** Custom plan: seats are set by AutoAccounting, nothing to buy. */
  custom?: boolean;
};

export const SEAT_PENDING = "Seat added, it will be ready in a moment. Try again shortly.";

export function seatProblem(e: unknown): SeatProblem | null {
  const res = (e as AxiosError<{ detail?: unknown }>)?.response;
  const detail = res?.status === 409 ? (res.data?.detail as SeatProblem | undefined) : undefined;
  return detail && (detail.code === "upgrade" || detail.code === "no_seat") && typeof detail.message === "string" ? detail : null;
}

/** What to offer next to a refusal: the Plans link for `upgrade`; "Add a seat" for `no_seat`, to the space's owner
 * on the Company plan only (never on Custom, whose seats AutoAccounting sets) and only until a seat was bought here
 * (never twice before a reload: each click would buy another seat). */
export function seatOffer(problem: SeatProblem | null, owner: boolean, seatBought: boolean, company: boolean): "plans" | "add_seat" | null {
  if (!problem) return null;
  if (problem.code === "upgrade") return "plans";
  return owner && company && !problem.custom && !seatBought ? "add_seat" : null;
}

export type SeatOutcome =
  | { kind: "sent" }
  | { kind: "confirm"; charge_cents: number }
  | { kind: "pending" }
  | { kind: "problem"; problem: SeatProblem }
  | { kind: "error"; error: unknown };

/** Buy one seat at `level`, then send the invite once more. The first call only answers today's charge to
 * confirm (nothing bought yet). The seat is bought once the seat call succeeds, whatever the retry says; a retry still
 * refused `no_seat` means the seat isn't visible yet (`pending`). */
export async function buySeatThenInvite(
  level: SeatLevel,
  buySeat: (level: SeatLevel) => Promise<{ confirm?: { charge_cents: number } }>,
  invite: () => Promise<void>,
): Promise<{ bought: boolean; outcome: SeatOutcome }> {
  let answer: { confirm?: { charge_cents: number } };
  try {
    answer = await buySeat(level);
  } catch (error) {
    const problem = seatProblem(error);
    return { bought: false, outcome: problem ? { kind: "problem", problem } : { kind: "error", error } };
  }
  if (answer.confirm) return { bought: false, outcome: { kind: "confirm", charge_cents: answer.confirm.charge_cents } };
  try {
    await invite();
    return { bought: true, outcome: { kind: "sent" } };
  } catch (error) {
    const problem = seatProblem(error);
    if (problem?.code === "no_seat") return { bought: true, outcome: { kind: "pending" } };
    return { bought: true, outcome: problem ? { kind: "problem", problem } : { kind: "error", error } };
  }
}
