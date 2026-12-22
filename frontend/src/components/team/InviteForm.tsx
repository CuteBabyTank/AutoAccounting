"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Copy, CheckCircle, PaperPlaneTilt } from "@phosphor-icons/react";
import { teamApi } from "@/lib/api";
import { apiErrorMessage } from "@/lib/accounting-format";
import { plansApi, PLANS_PATH, usd } from "@/lib/plans-api";
import type { Invite } from "@/types";
import type { BillingStatus, SeatLevel } from "@/types/plans";
import { buySeatThenInvite, SEAT_PENDING, seatOffer, seatProblem, type SeatProblem } from "@/components/team/invite-seats";

/** Team page: invite someone by email. Owners pick employee or manager; managers invite employees only. */
export default function InviteForm({ isOwner, onInvited }: { isOwner: boolean; onInvited: () => void }) {
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<"employee" | "manager">("employee");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [link, setLink] = useState("");
  const [copied, setCopied] = useState(false);
  const [plan, setPlan] = useState<BillingStatus | null>(null);
  const [seatLevel, setSeatLevel] = useState<SeatLevel>("pro");
  const [problem, setProblem] = useState<SeatProblem | null>(null);
  // A seat was bought here: never offer to buy another before a reload (the first may still be on its way).
  const [seatBought, setSeatBought] = useState(false);
  /** Today's charge for the seat, to confirm. */
  const [quote, setQuote] = useState<number | null>(null);

  useEffect(() => {
    plansApi.status().then(setPlan).catch(() => undefined);
  }, []);

  const company = plan?.plan_key === "company";
  const seatPrices = plan?.prices?.find((p) => p.key === "company")?.seat_levels ?? null;
  // Only the space's owner can buy a seat (the billing routes refuse anyone else).
  const buysSeats = !!plan?.is_owner;

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    const value = email.trim();
    if (!value) return;
    setError("");
    setNotice("");
    setLink("");
    setProblem(null);
    setQuote(null);
    setBusy(true);
    try {
      await send(value);
    } catch (err) {
      const found = seatProblem(err);
      if (found?.code === "no_seat" && seatBought) setNotice(SEAT_PENDING);
      else if (found) setProblem(found);
      else setError(apiErrorMessage(err, "Couldn't send that invite"));
    } finally {
      setBusy(false);
    }
  }

  async function send(value: string) {
    const made: Invite = await teamApi.invite(value, isOwner ? role : "employee", company ? seatLevel : undefined);
    setEmail("");
    setNotice(made.sent === false && !made.link ? "Invite saved, but the email didn't go out. Try Resend." : `Invite sent to ${made.email}.`);
    if (made.link) setLink(made.link);
    onInvited();
  }

  /** Owner, no free seat: confirm the charge, buy one, then send the invite once more. */
  async function addSeatAndRetry() {
    if (busy || seatOffer(problem, buysSeats, seatBought, company) !== "add_seat" || !problem) return;
    const value = email.trim();
    setError("");
    setNotice("");
    setBusy(true);
    try {
      const { bought, outcome } = await buySeatThenInvite(
        problem.level ?? seatLevel,
        (level) => plansApi.addSeats(level, 1, quote ?? undefined),
        () => (value ? send(value) : Promise.resolve()),
      );
      if (bought) setSeatBought(true);
      setQuote(outcome.kind === "confirm" ? outcome.charge_cents : null);
      if (outcome.kind === "confirm") return;
      if (outcome.kind === "sent") {
        setProblem(null);
      } else if (outcome.kind === "pending") {
        setProblem(null);
        setNotice(SEAT_PENDING);
      } else if (outcome.kind === "problem") {
        setProblem(outcome.problem);
      } else {
        setError(apiErrorMessage(outcome.error, "Couldn't add a seat"));
      }
    } finally {
      setBusy(false);
    }
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText(link);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      /* the link stays visible to copy by hand */
    }
  }

  return (
    <form onSubmit={submit} data-tour="add-member" className="mb-4 flex flex-wrap items-center gap-2">
      <input
        type="email"
        value={email}
        onChange={(e) => setEmail(e.target.value)}
        placeholder="colleague@firm.com"
        aria-label="Email to invite"
        className="w-72 rounded-lg border border-[var(--border)] bg-[var(--bg-secondary)] px-3 py-2 text-sm text-[var(--text-primary)] focus:outline-none focus:border-[var(--accent)]"
      />
      <select
        value={isOwner ? role : "employee"}
        onChange={(e) => setRole(e.target.value as "employee" | "manager")}
        disabled={!isOwner}
        aria-label="Role"
        title={isOwner ? "Role" : "Managers invite employees"}
        className="rounded-lg border border-[var(--border)] bg-[var(--bg-secondary)] px-3 py-2 text-sm text-[var(--text-primary)] focus:outline-none focus:border-[var(--accent)] disabled:opacity-60"
      >
        <option value="employee">Employee</option>
        {isOwner && <option value="manager">Manager</option>}
      </select>
      {company && (plan?.seats.pro ?? 0) > 0 && (plan?.seats.max ?? 0) > 0 && (
        <select
          value={seatLevel}
          onChange={(e) => setSeatLevel(e.target.value as SeatLevel)}
          aria-label="Seat"
          title="The plan seat they take"
          className="rounded-lg border border-[var(--border)] bg-[var(--bg-secondary)] px-3 py-2 text-sm text-[var(--text-primary)] focus:outline-none focus:border-[var(--accent)]"
        >
          {(["pro", "max"] as const).map((level) => {
            const cents = seatPrices?.[level]?.price_month_cents;
            const name = level === "pro" ? "Pro seat" : "Max seat";
            return (
              <option key={level} value={level}>
                {cents != null ? `${name} (${usd(cents, "month")})` : name}
              </option>
            );
          })}
        </select>
      )}
      <button
        type="submit"
        disabled={busy || !email.trim()}
        className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3 py-2 text-sm font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
      >
        <PaperPlaneTilt size={16} /> Invite someone
      </button>
      <p className="w-full text-xs text-[var(--text-secondary)]">
        We email them a link that works for 7 days. They sign in with the same email to join.
      </p>
      {error && <p className="w-full text-sm text-[var(--alert-error-text)]">{error}</p>}
      {problem && (
        <div className="flex w-full flex-wrap items-center gap-2 text-sm text-[var(--alert-error-text)]">
          <span>{problem.message}</span>
          {seatOffer(problem, buysSeats, seatBought, company) === "plans" && (
            <Link href={PLANS_PATH} className="font-medium underline underline-offset-2">{buysSeats ? "Choose a plan" : "See plans"}</Link>
          )}
          {seatOffer(problem, buysSeats, seatBought, company) === "add_seat" && (
            <button
              type="button"
              disabled={busy}
              onClick={addSeatAndRetry}
              className="rounded-lg border border-[var(--border)] px-2.5 py-1 text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] disabled:opacity-60"
            >
              {quote === null ? "Add a seat" : <>Pay <span className="aa-amount">{usd(quote)}</span> now and add a seat</>}
            </button>
          )}
        </div>
      )}
      {notice && <p className="w-full text-sm text-[var(--text-primary)]">{notice}</p>}
      {link && (
        <div className="w-full rounded-lg border border-[var(--border)] bg-[var(--bg-secondary)] p-3">
          <p className="mb-2 text-xs text-[var(--text-secondary)]">Email isn&apos;t set up here, so copy this link to the person.</p>
          <div className="flex items-center gap-2">
            <input readOnly value={link} aria-label="Invite link" onFocus={(e) => e.currentTarget.select()}
              className="min-w-0 flex-1 rounded-lg border border-[var(--border)] bg-[var(--bg-primary)] px-3 py-2 font-mono text-xs text-[var(--text-primary)]" />
            <button type="button" onClick={copy}
              className="inline-flex shrink-0 items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3 py-2 text-xs font-medium text-white hover:bg-[var(--accent-hover)]">
              {copied ? <><CheckCircle weight="fill" size={14} /> Copied</> : <><Copy size={14} /> Copy</>}
            </button>
          </div>
        </div>
      )}
    </form>
  );
}
