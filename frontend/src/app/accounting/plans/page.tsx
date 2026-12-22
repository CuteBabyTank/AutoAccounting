"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { BTN, BTN_PRIMARY, INPUT } from "@/components/work/ui";
import { useAuth } from "@/lib/auth";
import { apiErrorMessage } from "@/lib/accounting-format";
import { followBillingUrl, livePolarPlan, manilaDate, OLD_PLAN_NOTICE, ownsSpace, pendingChangeAt, PLAN_STATUS_EVENT, plansApi, usd } from "@/lib/plans-api";
import type { BillingStatus, Interval, PlanPrice, SeatLevel, UpgradeQuote } from "@/types/plans";

const NOT_SET_UP = "Billing isn't set up yet";
const STATE_LABEL: Record<BillingStatus["state"], string> = { active: "Active", trial: "Trial", custom: "Custom", lapsed: "Ended" };
// The plan and extra pages as they were before going to Polar: the webhook may land before the person is back.
const BEFORE_KEY = "aa:plans:before";
const POLL_MS = 2000;
const POLL_FOR_MS = 30_000;

const KIND: Record<SeatLevel, string> = { pro: "Pro", max: "Max" };

type PaidPlan = "pro" | "max" | "company";
/** An upgrade as it was asked for, with the charge to confirm. */
type Upgrade = { plan: PaidPlan; interval: Interval; level?: SeatLevel; seats?: { pro: number; max: number }; quote?: UpgradeQuote };

function snapshot(s: BillingStatus, pool: number): string {
  return JSON.stringify([s.plan_key, s.status, s.seats, s.interval, s.period_end, s.cancel_at_period_end, s.scheduled ?? null, pool]);
}

function readSession(key: string): string | null {
  try {
    return sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeSession(key: string, value: string | null) {
  try {
    if (value === null) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, value);
  } catch {
    /* storage blocked */
  }
}

export default function PlansPage() {
  const { user } = useAuth();
  const owner = ownsSpace(user);
  const [status, setStatus] = useState<BillingStatus | null>(null);
  const [upgrade, setUpgrade] = useState<Upgrade | null>(null);
  /** A seat to add, with its charge to confirm. */
  const [seatQuote, setSeatQuote] = useState<{ level: SeatLevel; charge_cents: number } | null>(null);
  /** The kind of seat picked on the Company card by a firm already on Company (none = the one it has). */
  const [kind, setKind] = useState<SeatLevel | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [updating, setUpdating] = useState<"polling" | "slow" | null>(null);
  const [period, setPeriod] = useState<Interval>("month");
  const [seats, setSeats] = useState({ pro: 2, max: 0 });
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const poll = useRef(0); // the running poll's number: a newer poll or leaving the page stops older ones

  const show = useCallback((s: BillingStatus) => {
    setStatus(s);
    window.dispatchEvent(new CustomEvent(PLAN_STATUS_EVENT, { detail: s }));
  }, []);

  const load = useCallback(async () => {
    const s = await plansApi.status();
    show(s);
    if (s.interval) setPeriod(s.interval);
  }, [show]);

  const stopPolling = useCallback(() => {
    poll.current += 1;
    if (timer.current) clearTimeout(timer.current);
  }, []);

  /** The plan and extra pages now, to compare with after a payment or change. */
  const current = useCallback(async () => {
    const [s, usage] = await Promise.all([plansApi.status(), plansApi.usage()]);
    return { status: s, seen: snapshot(s, usage.pool ?? 0) };
  }, []);

  /** Polar's webhook updates the plan within seconds of a payment or change: read until it differs, 30 s at most. */
  const pollUntilChanged = useCallback((before: string) => {
    stopPolling();
    const mine = poll.current;
    setUpdating("polling");
    const started = Date.now();
    const tick = async () => {
      try {
        const next = await current();
        if (poll.current !== mine) return;
        show(next.status);
        if (next.seen !== before) {
          setUpdating(null);
          return;
        }
      } catch {
        /* try again on the next tick */
      }
      if (poll.current !== mine) return;
      if (Date.now() - started >= POLL_FOR_MS) setUpdating("slow");
      else timer.current = setTimeout(tick, POLL_MS);
    };
    void tick();
  }, [current, show, stopPolling]);

  useEffect(() => {
    let stopped = false;
    const back = new URLSearchParams(window.location.search).has("checkout");
    load()
      .then(() => {
        if (!back || stopped) return;
        window.history.replaceState(null, "", window.location.pathname);
        const before = readSession(BEFORE_KEY);
        writeSession(BEFORE_KEY, null);
        if (before) pollUntilChanged(before);
      })
      .catch((e) => setError(apiErrorMessage(e, "Couldn't load your plan")));
    return () => {
      stopped = true;
      stopPolling();
    };
  }, [load, pollUntilChanged, stopPolling]);

  async function run(action: () => Promise<void>, fallback: string) {
    setError("");
    setBusy(true);
    try {
      await action();
    } catch (e) {
      setError(apiErrorMessage(e, fallback));
    } finally {
      setBusy(false);
    }
  }

  const go = (url: unknown) => {
    if (!followBillingUrl(url)) throw new Error("Billing is unavailable right now");
  };

  /** Go to a checkout, remembering what it should change. */
  const goPay = async (url: unknown) => {
    writeSession(BEFORE_KEY, (await current()).seen);
    go(url);
  };

  const checkout = (plan: PaidPlan) =>
    run(async () => {
      const answer = await plansApi.checkout(plan, period, plan === "company" ? seats : undefined);
      await goPay(answer.url);
    }, "Couldn't start the checkout");

  /** Change the plan. An upgrade first comes back with today's charge, shown for the owner to confirm. */
  const change = (plan: PaidPlan, asked?: Upgrade, interval: Interval = period, level?: SeatLevel) =>
    run(async () => {
      const wanted: Upgrade = asked ?? { plan, interval, level, seats: plan === "company" && status?.plan_key !== "company" ? seats : undefined };
      const before = (await current()).seen;
      setUpgrade(null);
      setSeatQuote(null);
      const answer = await plansApi.change(wanted.plan, wanted.interval, wanted.seats, asked?.quote?.charge_cents, wanted.level);
      if (answer.confirm) {
        setUpgrade({ ...wanted, quote: answer.confirm });
        return;
      }
      if (answer.seats_unpaid) {
        const left = answer.unused_credit_cents;
        setError(
          left === null
            ? "Company started, but we couldn't confirm the charge for your other seats. Contact AutoAccounting before adding seats or paying again."
            : "Company started with 1 seat, but the charge for the other seats failed. In Manage billing, add a new card and delete the old one." +
                (left ? ` You still have ${usd(left)} of credit: contact AutoAccounting before adding seats.` : " Then add the seats here."),
        );
      }
      pollUntilChanged(before);
    }, "Couldn't change the plan");

  /** Add a seat: first asks for today's charge, then takes the confirmed one. */
  const addSeat = (level: SeatLevel, charge?: number) =>
    run(async () => {
      setUpgrade(null);
      setSeatQuote(null);
      const answer = await plansApi.addSeats(level, 1, charge);
      if (answer.confirm) setSeatQuote({ level, charge_cents: answer.confirm.charge_cents });
      else await load();
    }, "Couldn't add a seat");

  const pack = () => run(async () => goPay(await plansApi.pack()), "Couldn't start the checkout");

  const manage = () =>
    run(async () => {
      go(await plansApi.portal());
    }, "Couldn't open billing");

  const price = (key: string) => status?.prices?.find((p) => p.key === key);
  /** What one more seat costs on the current plan's billing period. */
  const seatPrice = (level: SeatLevel) => {
    const row = price("company")?.seat_levels?.[level];
    return status?.interval === "year" ? usd(row?.price_year_cents, "year") : usd(row?.price_month_cents, "month");
  };
  const live = status ? livePolarPlan(status) : false;
  const configured = !!status?.billing_configured;
  const oldPlan = (status?.orphans ?? 0) > 0;
  const scheduled = live ? status?.scheduled : null;
  /** The kind of seat a Company firm has. */
  const seatLevel: SeatLevel | null = live && status?.plan_key === "company" ? ((status.seats.max ?? 0) > 0 ? "max" : "pro") : null;
  /** What a change leads to, in words. */
  const target = (plan: PaidPlan, interval: Interval, level?: SeatLevel) =>
    !level ? price(plan)?.name : level !== seatLevel ? `${KIND[level]} seats` : `${interval === "year" ? "yearly" : "monthly"} billing`;
  const changesAt = status ? pendingChangeAt(status) : null;

  return (
    <div className="lp relative min-h-screen">
      <div className="max-w-4xl p-4 sm:p-8 page-enter">
        <h1 className="mb-6 text-2xl font-bold text-[var(--text-primary)]">Plans</h1>

        {error && (
          <div role="alert" className="mb-4 rounded-lg border border-[var(--alert-error-border)] bg-[var(--alert-error-bg)] px-3 py-2 text-sm text-[var(--alert-error-text)]">
            {error}
          </div>
        )}
        {updating === "polling" && (
          <div role="status" className="mb-4 rounded-lg border border-[var(--border)] bg-[var(--accent-subtle)] px-3 py-2 text-sm text-[var(--text-primary)]">
            Thanks, your plan is updating…
          </div>
        )}
        {updating === "slow" && (
          <div role="status" className="mb-4 rounded-lg border border-[var(--border)] bg-[var(--bg-secondary)] px-3 py-2 text-sm text-[var(--text-primary)]">
            Your payment is still being confirmed. Refresh this page in a minute.
          </div>
        )}
        {status?.below_min_seats && (
          <div role="status" className="mb-4 rounded-lg border border-[var(--alert-warning-text)] bg-[var(--alert-warning-bg)] px-3 py-2 text-sm text-[var(--alert-warning-text)]">
            {owner
              ? `Company needs at least ${status.min_seats ?? 2} seats. Add a seat to start reading pages again.`
              : "Your firm's plan needs more seats. Ask your firm owner."}
          </div>
        )}
        {owner && oldPlan && (
          <div role="status" className="mb-4 flex flex-wrap items-center gap-3 rounded-lg border border-[var(--alert-warning-text)] bg-[var(--alert-warning-bg)] px-3 py-2 text-sm text-[var(--alert-warning-text)]">
            <span className="mr-auto">{OLD_PLAN_NOTICE}</span>
            <button type="button" className={BTN} disabled={busy} onClick={manage}>Manage billing</button>
          </div>
        )}

        {status && (
          <section className="mb-6 rounded-xl border border-[var(--border)] bg-[var(--bg-secondary)] p-5">
            <div className="flex flex-wrap items-baseline gap-2">
              <h2 className="text-lg font-semibold text-[var(--text-primary)]">{status.plan_name ?? "No plan"}</h2>
              <span className="text-sm text-[var(--text-secondary)]">{STATE_LABEL[status.state]}</span>
            </div>
            {owner && (
              <div className="mt-2 space-y-1 text-sm text-[var(--text-secondary)]">
                {status.plan_key === "company" && (
                  <p>
                    Seats:{" "}
                    {(["pro", "max"] as const)
                      .filter((level) => (status.seats[level] ?? 0) > 0)
                      .map((level) => `${status.seats[level]} ${level === "max" ? "Max" : "Pro"}`)
                      .join(" · ")}
                  </p>
                )}
                {status.state === "trial" && status.trial_ends_at && <p>Trial ends {manilaDate(status.trial_ends_at)}</p>}
                {scheduled && (
                  <p>
                    Changes to {scheduled.level ? `${KIND[scheduled.level]} seats` : scheduled.plan_name}
                    {scheduled.at ? ` on ${manilaDate(scheduled.at)}` : " on your next billing date"} · billed {scheduled.interval === "year" ? "yearly" : "monthly"} from then
                  </p>
                )}
                {!scheduled && status.state !== "trial" && status.state !== "lapsed" && status.period_end && (
                  <p>
                    {status.cancel_at_period_end ? "Ends" : live ? "Renews automatically on" : "Renews"} {manilaDate(status.period_end)}
                    {status.interval ? ` · billed ${status.interval === "year" ? "yearly" : "monthly"}` : ""}
                    {live && !status.cancel_at_period_end ? " · cancel any time in Manage billing" : ""}
                  </p>
                )}
                {changesAt && <p>Your plan changes on {manilaDate(changesAt)}: choose a plan.</p>}
              </div>
            )}
            {owner && configured && (
              <div className="mt-4 flex flex-wrap gap-2">
                {scheduled && (
                  <button type="button" className={BTN_PRIMARY} disabled={busy} onClick={() => change(status.plan_key as PaidPlan, undefined, status.interval ?? "month")}>
                    Keep {status.plan_key === "company" && seatLevel ? `${KIND[seatLevel]} seats${scheduled.level === seatLevel ? `, billed ${status.interval === "year" ? "yearly" : "monthly"}` : ""}` : status.plan_name}
                  </button>
                )}
                {live &&
                  status.plan_key === "company" &&
                  (["pro", "max"] as const)
                    .filter((level) => (status.seats[level] ?? 0) > 0)
                    .map((level) => (
                      <button key={level} type="button" className={BTN} disabled={busy} onClick={() => addSeat(level)}>
                        Add a {level === "max" ? "Max" : "Pro"} seat (<span className="aa-amount">{seatPrice(level)}</span>)
                      </button>
                    ))}
                <button type="button" className={BTN} disabled={busy} onClick={pack}>
                  Buy a page pack (<span className="aa-amount">{usd(price("pack")?.price_month_cents)}</span> for {(price("pack")?.pages ?? 500).toLocaleString("en-US")} pages)
                </button>
                {live && (
                  <button type="button" className={BTN} disabled={busy} onClick={manage}>Manage billing</button>
                )}
              </div>
            )}
            {seatQuote && (
              <div role="status" className="mt-3 rounded-lg border border-[var(--accent)] p-3 text-sm text-[var(--text-secondary)]">
                <p className="text-[var(--text-primary)]">
                  Add 1 {KIND[seatQuote.level]} seat and pay <span className="aa-amount font-semibold">{usd(seatQuote.charge_cents)}</span> now?
                </p>
                <p className="mt-1">
                  That covers the days left until {status.period_end ? manilaDate(status.period_end) : "your next billing date"}. After that the seat is{" "}
                  <span className="aa-amount">{seatPrice(seatQuote.level)}</span> on your normal bill.
                </p>
                <div className="mt-3 flex gap-2">
                  <button type="button" className={BTN_PRIMARY} disabled={busy} onClick={() => addSeat(seatQuote.level, seatQuote.charge_cents)}>
                    Pay and add seat
                  </button>
                  <button type="button" className={BTN} disabled={busy} onClick={() => setSeatQuote(null)}>
                    Not now
                  </button>
                </div>
              </div>
            )}
            {owner && !configured && <p className="mt-4 text-sm text-[var(--text-secondary)]">{NOT_SET_UP}</p>}
            {!owner && <p className="mt-3 text-sm text-[var(--text-secondary)]">Your firm owner manages the plan.</p>}
          </section>
        )}

        {status && owner && configured && (
          <section>
            <div className="mb-3 flex flex-wrap items-center gap-3">
              <h2 className="mr-auto text-sm font-semibold text-[var(--text-primary)]">{live ? "Change plan" : "Choose a plan"}</h2>
              <div role="radiogroup" aria-label="Billing period" className="flex rounded-lg border border-[var(--border)] bg-[var(--bg-secondary)] p-0.5">
                {(["month", "year"] as const).map((value) => (
                  <button
                    key={value}
                    type="button"
                    role="radio"
                    aria-checked={period === value}
                    onClick={() => setPeriod(value)}
                    className={`rounded-md px-3 py-1 text-sm ${period === value ? "bg-[var(--accent)] text-white" : "text-[var(--text-secondary)]"}`}
                  >
                    {value === "month" ? "Monthly" : "Yearly"}
                  </button>
                ))}
              </div>
            </div>
            {live && (
              <p className="mb-3 text-sm text-[var(--text-secondary)]">
                Upgrades are charged today, less the unused days on your current plan, and your billing date moves to today. Downgrades start on your next billing date.
              </p>
            )}
            {upgrade?.quote && (
              <div role="status" className="mb-3 rounded-xl border border-[var(--accent)] bg-[var(--bg-secondary)] p-4 text-sm text-[var(--text-secondary)]">
                <p className="text-[var(--text-primary)]">
                  Switch to {target(upgrade.plan, upgrade.interval, upgrade.level)} and pay <span className="aa-amount font-semibold">{usd(upgrade.quote.charge_cents)}</span> now?
                </p>
                <p className="mt-1">
                  {upgrade.quote.credit_cents > 0 && (
                    <>
                      <span className="aa-amount">{usd(upgrade.quote.credit_cents)}</span> is off for the unused days on your current plan.{" "}
                    </>
                  )}
                  We charge your saved card. After that it renews automatically every {upgrade.interval} from today.
                </p>
                <div className="mt-3 flex gap-2">
                  <button type="button" className={BTN_PRIMARY} disabled={busy} onClick={() => change(upgrade.plan, upgrade)}>
                    Pay and switch
                  </button>
                  <button type="button" className={BTN} disabled={busy} onClick={() => setUpgrade(null)}>
                    Not now
                  </button>
                </div>
              </div>
            )}
            <div className="grid gap-3 sm:grid-cols-3">
              {(["pro", "max", "company"] as const).map((key) => {
                const p = price(key);
                if (!p) return null;
                const wanted = key === "company" && seatLevel ? (kind ?? seatLevel) : undefined;
                const same = (s: { plan_key: string | null; interval: Interval | null; level?: SeatLevel | null }) =>
                  s.plan_key === key && s.interval === period && (!wanted || s.level === wanted);
                const current = live && same({ ...status, level: seatLevel });
                return (
                  <PlanCard
                    key={key}
                    plan={p}
                    interval={period}
                    note={current ? "Your plan" : scheduled && same(scheduled) ? "Starts on your next billing date" : null}
                    current={current}
                    seats={key === "company" && !(live && status.plan_key === "company") ? seats : null}
                    onSeats={setSeats}
                    kind={wanted ?? null}
                    onKind={setKind}
                    action={live ? `Switch to ${target(key, period, wanted)}` : key === "company" ? "Choose Company" : `Choose ${p.name}`}
                    disabled={busy}
                    onChoose={() => (live ? change(key, undefined, period, wanted) : checkout(key))}
                  />
                );
              })}
            </div>
          </section>
        )}
      </div>
    </div>
  );
}

function PlanCard({
  plan,
  interval,
  current,
  note,
  seats,
  onSeats,
  kind,
  onKind,
  action,
  disabled,
  onChoose,
}: {
  plan: PlanPrice;
  interval: Interval;
  current: boolean;
  /** Shown instead of the button. */
  note: string | null;
  seats: { pro: number; max: number } | null;
  onSeats: (s: { pro: number; max: number }) => void;
  /** On Company already: only the kind of seat to change to. */
  kind: SeatLevel | null;
  onKind: (level: SeatLevel) => void;
  action: string;
  disabled: boolean;
  onChoose: () => void;
}) {
  const levels = plan.seat_levels ?? {};
  const cents = (row: { price_month_cents?: number | null; price_year_cents?: number | null } | undefined) =>
    interval === "year" ? row?.price_year_cents : row?.price_month_cents;
  const min = plan.min_seats ?? 2;
  // One kind of seat per firm: the other count stays 0.
  const [level, setLevel] = useState<SeatLevel>("pro");
  const count = seats ? seats[level] : 0;
  const choose = (to: SeatLevel, n: number) => {
    setLevel(to);
    onSeats({ pro: 0, max: 0, [to]: n });
  };
  return (
    <div className={`flex flex-col rounded-xl border bg-[var(--bg-secondary)] p-4 ${current ? "border-[var(--accent)]" : "border-[var(--border)]"}`}>
      <h3 className="text-base font-semibold text-[var(--text-primary)]">{plan.name}</h3>
      {plan.kind === "seats" ? (
        <div className="mt-1 space-y-0.5 text-sm text-[var(--text-secondary)]">
          <p>
            Pro seat <span className="aa-amount">{usd(cents(levels.pro), interval)}</span> or Max seat{" "}
            <span className="aa-amount">{usd(cents(levels.max), interval)}</span>
          </p>
          <p>From {min} seats, all Pro or all Max</p>
        </div>
      ) : (
        <div className="mt-1 space-y-0.5 text-sm text-[var(--text-secondary)]">
          <p className="aa-amount text-[var(--text-primary)]">{usd(cents(plan), interval)}</p>
          <p>{(plan.pages ?? 0).toLocaleString("en-US")} pages a month · 1 person</p>
        </div>
      )}
      {seats && (
        <div className="mt-3 flex gap-2 text-sm">
          <input
            type="number"
            min={min}
            max={1000}
            value={count || ""}
            onChange={(e) => choose(level, Math.max(0, Math.min(1000, Math.trunc(Number(e.target.value)) || 0)))}
            className={`${INPUT} w-16`}
            aria-label="Seats"
          />
          <select value={level} onChange={(e) => choose(e.target.value as SeatLevel, count)} className={INPUT} aria-label="Kind of seat">
            <option value="pro">Pro seats</option>
            <option value="max">Max seats</option>
          </select>
        </div>
      )}
      {kind && (
        <select value={kind} onChange={(e) => onKind(e.target.value as SeatLevel)} className={`${INPUT} mt-3 w-fit text-sm`} aria-label="Kind of seat">
          <option value="pro">Pro seats</option>
          <option value="max">Max seats</option>
        </select>
      )}
      <div className="mt-auto pt-4">
        {note ? (
          <p className="text-sm font-medium text-[var(--accent)]">{note}</p>
        ) : (
          <button type="button" className={BTN_PRIMARY} disabled={disabled || (!!seats && count < min)} onClick={onChoose}>
            {action}
          </button>
        )}
      </div>
    </div>
  );
}
