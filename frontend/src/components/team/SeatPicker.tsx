"use client";

import { useState } from "react";
import { teamApi } from "@/lib/api";
import { apiErrorMessage } from "@/lib/accounting-format";
import { plansApi, usd } from "@/lib/plans-api";
import type { SeatLevel } from "@/types/plans";
import { buySeatThenInvite, SEAT_PENDING, seatOffer, seatProblem, type SeatProblem } from "@/components/team/invite-seats";

/** Team page, owner on a Company plan: the Pro / Max seat one person holds. A full level answers `no_seat`, and
 * the owner can add a seat there (charged now, after they confirm the amount) and move the person in one go, as on the invite form. */
export default function SeatPicker({ userId, level, label, onChanged }: {
  userId: string;
  level: SeatLevel;
  label: string;
  onChanged: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<SeatProblem | null>(null);
  const [wanted, setWanted] = useState<SeatLevel | null>(null);
  const [note, setNote] = useState("");
  const [seatBought, setSeatBought] = useState(false);
  /** Today's charge for the seat, to confirm. */
  const [quote, setQuote] = useState<number | null>(null);

  async function move(to: SeatLevel) {
    if (busy) return;
    if (to === level) {
      setWanted(null);
      setProblem(null);
      return;
    }
    setBusy(true);
    setQuote(null);
    setProblem(null);
    setNote("");
    setWanted(to);
    try {
      await teamApi.setSeat(userId, to);
      setWanted(null);
      onChanged();
    } catch (e) {
      const found = seatProblem(e);
      if (found?.code === "no_seat" && seatBought) setNote(SEAT_PENDING);
      else if (found) setProblem(found);
      else setNote(apiErrorMessage(e, "Couldn't change the seat"));
    } finally {
      setBusy(false);
    }
  }

  async function addSeatAndMove() {
    if (busy || !wanted || seatOffer(problem, true, seatBought, true) !== "add_seat") return;
    setBusy(true);
    setNote("");
    try {
      const target = wanted;
      const { bought, outcome } = await buySeatThenInvite(
        target,
        (lvl) => plansApi.addSeats(lvl, 1, quote ?? undefined),
        async () => {
          await teamApi.setSeat(userId, target);
        },
      );
      if (bought) setSeatBought(true);
      setQuote(outcome.kind === "confirm" ? outcome.charge_cents : null);
      if (outcome.kind === "confirm") return;
      if (outcome.kind === "sent") {
        setProblem(null);
        setWanted(null);
        onChanged();
      } else if (outcome.kind === "pending") {
        setProblem(null);
        setNote(SEAT_PENDING);
      } else if (outcome.kind === "problem") {
        setProblem(outcome.problem);
      } else {
        setNote(apiErrorMessage(outcome.error, "Couldn't add a seat"));
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-col gap-1">
      <select
        value={wanted ?? level}
        disabled={busy}
        onChange={(e) => move(e.target.value as SeatLevel)}
        aria-label={`Seat for ${label}`}
        className="w-fit rounded-lg border border-[var(--border)] bg-[var(--bg-secondary)] px-2 py-1 text-xs text-[var(--text-primary)] focus:outline-none focus:border-[var(--accent)] disabled:opacity-60"
      >
        <option value="pro">Pro seat</option>
        <option value="max">Max seat</option>
      </select>
      {problem && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--alert-error-text)]">
          <span>{problem.message}</span>
          {seatOffer(problem, true, seatBought, true) === "add_seat" && (
            <button
              type="button"
              disabled={busy}
              onClick={addSeatAndMove}
              className="rounded-lg border border-[var(--border)] px-2 py-0.5 font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] disabled:opacity-60"
            >
              {quote === null ? "Add a seat" : <>Pay <span className="aa-amount">{usd(quote)}</span> now and add a seat</>}
            </button>
          )}
        </div>
      )}
      {note && <p className="text-xs text-[var(--text-secondary)]">{note}</p>}
    </div>
  );
}
