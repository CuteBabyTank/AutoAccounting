"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import type { AxiosError } from "axios";
import { Copy, CheckCircle, PaperPlaneTilt } from "@phosphor-icons/react";
import { teamApi } from "@/lib/api";
import { apiErrorMessage } from "@/lib/accounting-format";
import { followBillingUrl, plansApi, PLANS_PATH, usd } from "@/lib/plans-api";
import type { Invite } from "@/types";
import type { BillingStatus, SeatLevel } from "@/types/plans";

type SeatProblem = { code: "upgrade" | "no_seat"; message: string; level?: SeatLevel; price_month_cents?: number };

/** A 409 `upgrade` / `no_seat` refusal from the invite route, or null. */
function seatProblem(e: unknown): SeatProblem | null {
  const res = (e as AxiosError<{ detail?: unknown }>)?.response;
  const detail = res?.status === 409 ? (res.data?.detail as SeatProblem | undefined) : undefined;
  return detail && (detail.code === "upgrade" || detail.code === "no_seat") && typeof detail.message === "string" ? detail : null;
}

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
    setBusy(true);
    try {
      await send(value);
    } catch (err) {
      const found = seatProblem(err);
      if (found) setProblem(found);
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

  /** Owner, no free seat: buy one (prorated), then send the invite once more. A new level opens a Polar checkout. */
  async function addSeatAndRetry() {
    if (!problem || problem.code !== "no_seat") return;
    const level = problem.level ?? seatLevel;
    const value = email.trim();
    setError("");
    setBusy(true);
    try {
      const answer = await plansApi.addSeats(level, 1);
      if (answer.url) {
        if (!followBillingUrl(answer.url)) setError("Billing is unavailable right now");
        return;
      }
      setProblem(null);
      if (value) await send(value);
    } catch (err) {
      const again = seatProblem(err);
      if (again) setProblem(again);
      else setError(apiErrorMessage(err, "Couldn't add a seat"));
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
      {company && (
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
          {problem.code === "upgrade" && (
            <Link href={PLANS_PATH} className="font-medium underline underline-offset-2">{buysSeats ? "Choose a plan" : "See plans"}</Link>
          )}
          {problem.code === "no_seat" && buysSeats && (
            <button
              type="button"
              disabled={busy}
              onClick={addSeatAndRetry}
              className="rounded-lg border border-[var(--border)] px-2.5 py-1 text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] disabled:opacity-60"
            >
              Add a seat{problem.price_month_cents != null ? <> (<span className="aa-amount">{usd(problem.price_month_cents, "month")}</span>, prorated)</> : " (prorated)"}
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
