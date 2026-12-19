"use client";

import { useCallback, useEffect, useState } from "react";
import { X } from "@phosphor-icons/react";
import Portal from "@/components/Portal";
import { adminApi } from "@/lib/api";
import { apiErrorMessage } from "@/lib/accounting-format";
import type { AdminFirmPlan, AdminFirmPlanAction, AdminPlan, AdminPlanEdit, AdminPolarEvent, SeatLevel } from "@/types";

const dollars = (cents: number) => (cents / 100).toFixed(2);
const toCents = (v: string) => Math.round(Number(v) * 100);
const whole = (v: string) => Math.round(Number(v));
const day = (iso: string | null) => (iso ? new Date(iso).toLocaleDateString("en-PH", { dateStyle: "medium" }) : "");

const STATE_LABELS: Record<AdminFirmPlan["state"], string> = { active: "Active", trial: "Trial", custom: "Custom", lapsed: "Lapsed" };
const th = "px-3 pt-2 pb-2.5 font-medium";
const num = "aa-field !h-8 !rounded-[9px] w-24 px-2 text-right text-[13px] tabular-nums";

interface Draft {
  name: string;
  month: string;
  year: string;
  pages: string;
  tokens: string;
  isPublic: boolean;
  levels: Record<string, Record<keyof SeatLevel, string>>;
}

function draftOf(p: AdminPlan): Draft {
  const levels: Draft["levels"] = {};
  for (const [k, v] of Object.entries(p.seat_levels ?? {})) {
    levels[k] = {
      pages: String(v.pages),
      casper_tokens: String(v.casper_tokens),
      price_month_cents: dollars(v.price_month_cents),
      price_year_cents: dollars(v.price_year_cents),
    };
  }
  return {
    name: p.name,
    month: dollars(p.price_month_cents),
    year: dollars(p.price_year_cents),
    pages: String(p.pages),
    tokens: String(p.casper_tokens),
    isPublic: p.public,
    levels,
  };
}

function editOf(p: AdminPlan, d: Draft): AdminPlanEdit {
  const body: AdminPlanEdit = {
    name: d.name.trim(),
    price_month_cents: toCents(d.month),
    price_year_cents: toCents(d.year),
    pages: whole(d.pages),
    casper_tokens: whole(d.tokens),
    public: d.isPublic,
  };
  if (p.kind === "seats") {
    body.seat_levels = Object.fromEntries(
      Object.entries(d.levels).map(([k, v]) => [
        k,
        {
          pages: whole(v.pages),
          casper_tokens: whole(v.casper_tokens),
          price_month_cents: toCents(v.price_month_cents),
          price_year_cents: toCents(v.price_year_cents),
        },
      ]),
    );
  }
  return body;
}

function PlanRow({ plan, busy, onSave, onArchive }: {
  plan: AdminPlan;
  busy: boolean;
  onSave: (key: string, body: AdminPlanEdit) => void;
  onArchive: (plan: AdminPlan) => void;
}) {
  const [d, setD] = useState<Draft>(() => draftOf(plan));
  useEffect(() => setD(draftOf(plan)), [plan]);
  const set = (patch: Partial<Draft>) => setD((x) => ({ ...x, ...patch }));
  const setLevel = (level: string, field: keyof SeatLevel, value: string) =>
    setD((x) => ({ ...x, levels: { ...x.levels, [level]: { ...x.levels[level], [field]: value } } }));
  const seats = plan.kind === "seats";
  const archived = plan.archived_at !== null;
  const dirty = JSON.stringify(d) !== JSON.stringify(draftOf(plan));
  const valid = d.name.trim() !== "" && [d.month, d.year, d.pages, d.tokens, ...Object.values(d.levels).flatMap((l) => Object.values(l))]
    .every((v) => v.trim() !== "" && Number.isFinite(Number(v)) && Number(v) >= 0);

  return (
    <>
      <tr className={`text-[var(--lp-text)] ${archived ? "opacity-60" : ""}`}>
        <td className="px-3 py-2">
          <input aria-label={`Name of ${plan.key}`} value={d.name} onChange={(e) => set({ name: e.target.value })} className="aa-field !h-8 !rounded-[9px] w-32 px-2 text-[13px]" />
          <span className="mt-0.5 block text-[11px] text-[var(--lp-faint)]">{plan.key}{archived ? ", archived" : ""}</span>
        </td>
        <td className="px-3 py-2 text-right"><input aria-label={`Monthly price of ${plan.key}`} inputMode="decimal" value={d.month} onChange={(e) => set({ month: e.target.value })} className={num} /></td>
        <td className="px-3 py-2 text-right"><input aria-label={`Yearly price of ${plan.key}`} inputMode="decimal" value={d.year} onChange={(e) => set({ year: e.target.value })} className={num} /></td>
        <td className="px-3 py-2 text-right">
          {seats ? <span className="text-xs text-[var(--lp-faint)]">per level</span> : (
            <input aria-label={`Pages of ${plan.key}`} inputMode="numeric" value={d.pages} onChange={(e) => set({ pages: e.target.value })} className={num} />
          )}
        </td>
        <td className="px-3 py-2 text-right">
          {seats ? <span className="text-xs text-[var(--lp-faint)]">per level</span> : (
            <input aria-label={`Casper tokens of ${plan.key}`} inputMode="numeric" value={d.tokens} onChange={(e) => set({ tokens: e.target.value })} className={`${num} !w-28`} />
          )}
        </td>
        <td className="px-3 py-2 text-center">
          <input type="checkbox" aria-label={`${plan.key} is public`} checked={d.isPublic} onChange={(e) => set({ isPublic: e.target.checked })} />
        </td>
        <td className="px-2 py-2">
          <div className="flex justify-end gap-0.5">
            <button disabled={busy || !dirty || !valid} onClick={() => onSave(plan.key, editOf(plan, d))} className="aa-ghost !text-[var(--lp-accent)]">Save</button>
            {plan.key !== "trial" && plan.key !== "custom" && (
              <button disabled={busy} onClick={() => onArchive(plan)} className="aa-ghost">{archived ? "Restore" : "Archive"}</button>
            )}
          </div>
        </td>
      </tr>
      {seats && Object.keys(d.levels).map((level) => (
        <tr key={level} className="text-[var(--lp-text)]">
          <td className="px-3 py-1.5 pl-8 text-xs text-[var(--lp-muted)]">{level === "max" ? "Max seat" : "Pro seat"}</td>
          <td className="px-3 py-1.5 text-right"><input aria-label={`${level} seat monthly price`} inputMode="decimal" value={d.levels[level].price_month_cents} onChange={(e) => setLevel(level, "price_month_cents", e.target.value)} className={num} /></td>
          <td className="px-3 py-1.5 text-right"><input aria-label={`${level} seat yearly price`} inputMode="decimal" value={d.levels[level].price_year_cents} onChange={(e) => setLevel(level, "price_year_cents", e.target.value)} className={num} /></td>
          <td className="px-3 py-1.5 text-right"><input aria-label={`${level} seat pages`} inputMode="numeric" value={d.levels[level].pages} onChange={(e) => setLevel(level, "pages", e.target.value)} className={num} /></td>
          <td className="px-3 py-1.5 text-right"><input aria-label={`${level} seat Casper tokens`} inputMode="numeric" value={d.levels[level].casper_tokens} onChange={(e) => setLevel(level, "casper_tokens", e.target.value)} className={`${num} !w-28`} /></td>
          <td colSpan={2} />
        </tr>
      ))}
    </>
  );
}

function FirmDialog({ firm, plans, busy, onAction, onPool, onClose }: {
  firm: AdminFirmPlan;
  plans: AdminPlan[];
  busy: boolean;
  onAction: (body: AdminFirmPlanAction) => void;
  onPool: (pages: number, reason: string) => void;
  onClose: () => void;
}) {
  const c = firm.custom_limits;
  const [seats, setSeats] = useState(String(c?.seats ?? firm.members));
  const [pages, setPages] = useState(String(c?.pages ?? 2000));
  const [tokens, setTokens] = useState(String(c?.casper_tokens ?? 600000));
  const [endsAt, setEndsAt] = useState(c?.ends_at ? c.ends_at.slice(0, 10) : "");
  const [days, setDays] = useState("7");
  const [moveTo, setMoveTo] = useState("");
  const [poolPages, setPoolPages] = useState("500");
  const [reason, setReason] = useState("");
  const movable = plans.filter((p) => (p.kind === "personal" || p.kind === "seats") && p.key !== "trial" && !p.archived_at);
  const trialish = firm.plan_key === "trial";
  const inRange = (v: string, lo: number, hi: number) => v.trim() !== "" && Number.isInteger(Number(v)) && Number(v) >= lo && Number(v) <= hi;
  const customOk = inRange(seats, 1, 1000) && inRange(pages, 0, 1_000_000) && inRange(tokens, 0, 100_000_000);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const section = "space-y-2 border-t border-[var(--lp-border)] px-5 py-4";
  const label = "text-xs text-[var(--lp-muted)]";

  return (
    <Portal>
      <div className="lp-skin overlay-enter fixed inset-0 z-[70] flex items-center justify-center bg-black/40 p-4" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
        <div role="dialog" aria-modal="true" aria-labelledby="firm-plan-title" className="aa-card modal-enter flex max-h-[calc(100dvh-2rem)] w-full max-w-lg flex-col overflow-y-auto rounded-2xl">
          <div className="flex items-start gap-3 px-5 pt-5 pb-3">
            <div className="min-w-0 flex-1">
              <h2 id="firm-plan-title" className="truncate text-base font-semibold text-[var(--lp-text)]">{firm.name}</h2>
              <p className="mt-0.5 text-sm text-[var(--lp-muted)]">
                {STATE_LABELS[firm.state]}{firm.plan_key ? `, ${firm.plan_key}` : ", no plan yet"}
                {firm.trial_ends_at ? `, trial to ${day(firm.trial_ends_at)}` : ""}
                {firm.pending_change ? `, moves to ${firm.pending_change.plan_key} on ${day(firm.pending_change.at)}` : ""}
              </p>
            </div>
            <button onClick={onClose} aria-label="Close" className="-mr-1.5 rounded-lg p-1.5 text-[var(--lp-muted)] hover:bg-[var(--lp-bg-gray)] hover:text-[var(--lp-text)]"><X size={16} /></button>
          </div>

          <div className={section}>
            <p className="text-sm font-medium text-[var(--lp-text)]">Set Custom</p>
            <div className="flex flex-wrap items-end gap-2">
              <label className={label}>Seats<input value={seats} onChange={(e) => setSeats(e.target.value)} inputMode="numeric" className={`${num} mt-0.5 block`} /></label>
              <label className={label}>Pages a month<input value={pages} onChange={(e) => setPages(e.target.value)} inputMode="numeric" className={`${num} mt-0.5 block`} /></label>
              <label className={label}>Casper tokens a day<input value={tokens} onChange={(e) => setTokens(e.target.value)} inputMode="numeric" className={`${num} !w-32 mt-0.5 block`} /></label>
              <label className={label}>Ends (optional)<input type="date" value={endsAt} onChange={(e) => setEndsAt(e.target.value)} className="aa-field !h-8 !rounded-[9px] mt-0.5 block px-2 text-[13px]" /></label>
              <button disabled={busy || !customOk} className="aa-btn" onClick={() => onAction({ custom: { seats: Number(seats), pages: Number(pages), casper_tokens: Number(tokens), ends_at: endsAt ? `${endsAt}T00:00:00Z` : null } })}>Set Custom</button>
            </div>
          </div>

          <div className={section}>
            <p className="text-sm font-medium text-[var(--lp-text)]">Trial</p>
            <div className="flex flex-wrap items-end gap-2">
              {firm.plan_key === null && (
                <button disabled={busy} className="aa-btn" onClick={() => onAction({ grant_trial: true })}>Grant a 30-day trial</button>
              )}
              {trialish && (
                <>
                  <label className={label}>Extend by (days)<input value={days} onChange={(e) => setDays(e.target.value)} inputMode="numeric" className={`${num} mt-0.5 block`} /></label>
                  <button disabled={busy || !inRange(days, 1, 90)} className="aa-btn" onClick={() => onAction({ extend_trial_days: Number(days) })}>Extend trial</button>
                </>
              )}
              {firm.plan_key !== null && !trialish && <p className="text-sm text-[var(--lp-muted)]">Only a trial can be extended or granted.</p>}
            </div>
          </div>

          <div className={section}>
            <p className="text-sm font-medium text-[var(--lp-text)]">Move to a plan</p>
            {firm.state === "custom" ? (
              <div className="flex flex-wrap items-end gap-2">
                <select aria-label="Plan to move to" value={moveTo} onChange={(e) => setMoveTo(e.target.value)} className="aa-field !h-8 !rounded-[9px] px-2 text-[13px]">
                  <option value="">Choose a plan</option>
                  {movable.map((p) => <option key={p.key} value={p.key}>{p.name}</option>)}
                </select>
                <button disabled={busy || !moveTo} className="aa-btn" onClick={() => onAction({ move_to: moveTo })}>Move in 30 days</button>
                <p className="w-full text-xs text-[var(--lp-muted)]">Their Custom limits stay for 30 days and the owner sees a banner to choose a plan.</p>
              </div>
            ) : <p className="text-sm text-[var(--lp-muted)]">Only a firm on Custom can be moved.</p>}
          </div>

          <div className={section}>
            <p className="text-sm font-medium text-[var(--lp-text)]">Grant page pack pages <span className="font-normal text-[var(--lp-faint)]">(pool now {firm.pool_pages.toLocaleString()})</span></p>
            <div className="flex flex-wrap items-end gap-2">
              <label className={label}>Pages<input value={poolPages} onChange={(e) => setPoolPages(e.target.value)} inputMode="numeric" className={`${num} mt-0.5 block`} /></label>
              <label className={`${label} min-w-0 flex-1`}>Reason<input value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} className="aa-field !h-8 !rounded-[9px] mt-0.5 block w-full px-2 text-[13px]" /></label>
              <button disabled={busy || !inRange(poolPages, 1, 100_000) || reason.trim() === ""} className="aa-btn" onClick={() => onPool(Number(poolPages), reason.trim())}>Grant</button>
            </div>
          </div>
        </div>
      </div>
    </Portal>
  );
}

/** Platform admin: the plan catalogue (prices, limits) and every firm's plan, trial, Custom limits and page pool. */
export default function Plans() {
  const [plans, setPlans] = useState<AdminPlan[] | null>(null);
  const [firms, setFirms] = useState<AdminFirmPlan[] | null>(null);
  const [events, setEvents] = useState<AdminPolarEvent[] | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    try {
      const [p, f, ev] = await Promise.all([adminApi.plans(), adminApi.firmPlans(), adminApi.polarEvents()]);
      setPlans(p);
      setFirms(f);
      setEvents(ev);
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't load plans"));
    }
  }, []);
  useEffect(() => {
    load();
  }, [load]);

  async function run(action: () => Promise<unknown>, fallback: string, done: string) {
    setError("");
    setNotice("");
    setBusy(true);
    try {
      await action();
      setNotice(done);
      await load();
      return true;
    } catch (e) {
      setError(apiErrorMessage(e, fallback));
      return false;
    } finally {
      setBusy(false);
    }
  }

  const editFirm = firms?.find((f) => f.firm_id === editing) ?? null;

  return (
    <div className="space-y-8">
      {error && <p className="rounded-xl border border-[var(--alert-error-border)] bg-[var(--alert-error-bg)] px-4 py-2.5 text-sm text-[var(--alert-error-text)]">{error}</p>}
      {notice && <p role="status" className="px-1 text-sm text-[var(--lp-muted)]">{notice}</p>}

      <section>
        <p className="px-1 text-[11px] font-medium text-[var(--lp-muted)]">Plans</p>
        <div className="h-px mt-1.5 mb-3 bg-[var(--lp-border)]" />
        <div className="aa-card overflow-x-auto rounded-2xl p-1.5">
          <table className="aa-table w-full text-sm">
            <thead>
              <tr className="text-left text-[11px] text-[var(--lp-muted)]">
                <th className={th}>Plan</th>
                <th className={`${th} text-right`}>Monthly (USD)</th>
                <th className={`${th} text-right`}>Yearly (USD)</th>
                <th className={`${th} text-right`}>Pages</th>
                <th className={`${th} text-right`}>Casper tokens a day</th>
                <th className={`${th} text-center`}>Public</th>
                <th className={th}><span className="sr-only">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {!plans && <tr><td colSpan={7} className="px-3 py-6 text-sm text-[var(--lp-muted)]">Loading plans…</td></tr>}
              {plans?.map((p) => (
                <PlanRow
                  key={p.key}
                  plan={p}
                  busy={busy}
                  onSave={(key, body) => run(() => adminApi.editPlan(key, body), "Couldn't save the plan", `Saved ${p.name}. Polar products keep their own prices until the setup script runs again.`)}
                  onArchive={(plan) => run(() => adminApi.editPlan(plan.key, { archived: plan.archived_at === null }), "Couldn't change the plan", plan.archived_at === null ? `Archived ${plan.name}.` : `Restored ${plan.name}.`)}
                />
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section>
        <p className="px-1 text-[11px] font-medium text-[var(--lp-muted)]">Firms</p>
        <div className="h-px mt-1.5 mb-3 bg-[var(--lp-border)]" />
        <div className="aa-card overflow-x-auto rounded-2xl p-1.5">
          <table className="aa-table w-full text-sm">
            <thead>
              <tr className="text-left text-[11px] text-[var(--lp-muted)]">
                <th className={th}>Firm</th>
                <th className={th}>Plan</th>
                <th className={th}>State</th>
                <th className={`${th} text-right`}>People</th>
                <th className={`${th} text-right`}>Pages this cycle</th>
                <th className={`${th} text-right`}>Pool</th>
                <th className={th}>Dates</th>
                <th className={th}><span className="sr-only">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {!firms && <tr><td colSpan={8} className="px-3 py-6 text-sm text-[var(--lp-muted)]">Loading firms…</td></tr>}
              {firms && firms.length === 0 && <tr><td colSpan={8} className="px-3 py-6 text-sm text-[var(--lp-muted)]">No firms yet.</td></tr>}
              {firms?.map((f) => (
                <tr key={f.firm_id} className="text-[var(--lp-text)]">
                  <td className="px-3 py-2"><span className="block truncate font-medium">{f.name}</span><span className="block truncate text-xs text-[var(--lp-muted)]">{f.email}</span></td>
                  <td className="px-3 py-2 text-[var(--lp-muted)]">{f.plan_key ?? "None"}</td>
                  <td className={`px-3 py-2 ${f.state === "lapsed" ? "text-[var(--error)]" : ""}`}>{STATE_LABELS[f.state]}</td>
                  <td className="px-3 py-2 text-right tabular-nums">{f.members}{f.seats ? ` / ${Object.values(f.seats).reduce((a, b) => a + b, 0)}` : ""}</td>
                  <td className="px-3 py-2 text-right tabular-nums">{f.pages_used.toLocaleString()} / {f.pages_limit.toLocaleString()}</td>
                  <td className="px-3 py-2 text-right tabular-nums">{f.pool_pages.toLocaleString()}</td>
                  <td className="px-3 py-2 text-xs text-[var(--lp-muted)]">
                    {f.trial_ends_at && <span className="block">Trial to {day(f.trial_ends_at)}</span>}
                    {f.pending_change && <span className="block">To {f.pending_change.plan_key} on {day(f.pending_change.at)}</span>}
                    {f.custom_limits?.ends_at && <span className="block">Custom to {day(f.custom_limits.ends_at)}</span>}
                    {f.resets_at && <span className="block">Resets {day(f.resets_at)}</span>}
                  </td>
                  <td className="px-2 py-2 text-right"><button disabled={busy} onClick={() => setEditing(f.firm_id)} className="aa-ghost !text-[var(--lp-accent)]">Edit</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section>
        <p className="px-1 text-[11px] font-medium text-[var(--lp-muted)]">Billing events with errors</p>
        <div className="h-px mt-1.5 mb-3 bg-[var(--lp-border)]" />
        <div className="aa-card overflow-x-auto rounded-2xl p-1.5">
          <table className="aa-table w-full text-sm">
            <thead>
              <tr className="text-left text-[11px] text-[var(--lp-muted)]">
                <th className={th}>Event</th>
                <th className={th}>Type</th>
                <th className={th}>Error</th>
                <th className={th}>Received</th>
                <th className={th}><span className="sr-only">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {!events && <tr><td colSpan={5} className="px-3 py-6 text-sm text-[var(--lp-muted)]">Loading events…</td></tr>}
              {events && events.length === 0 && <tr><td colSpan={5} className="px-3 py-6 text-sm text-[var(--lp-muted)]">No billing events with errors.</td></tr>}
              {events?.map((ev) => (
                <tr key={ev.id} className="text-[var(--lp-text)]">
                  <td className="px-3 py-2 font-mono text-xs">{ev.id}</td>
                  <td className="px-3 py-2 text-[var(--lp-muted)]">{ev.type}</td>
                  <td className="px-3 py-2 text-xs">{ev.error}{ev.processed_at ? "" : " (will retry)"}</td>
                  <td className="px-3 py-2 text-xs text-[var(--lp-muted)]">{day(ev.received_at)}</td>
                  <td className="px-2 py-2 text-right">
                    <button
                      disabled={busy}
                      onClick={() => run(() => adminApi.replayPolarEvent(ev.id), "Couldn't replay the event", `Replayed ${ev.id}. A failure still shows in this list.`)}
                      className="aa-ghost !text-[var(--lp-accent)]"
                    >
                      Replay
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {editFirm && plans && (
        <FirmDialog
          key={editFirm.firm_id}
          firm={editFirm}
          plans={plans}
          busy={busy}
          onClose={() => setEditing(null)}
          onAction={async (body) => {
            if (await run(() => adminApi.setFirmPlan(editFirm.firm_id, body), "Couldn't change the plan", `Updated ${editFirm.name}.`)) setEditing(null);
          }}
          onPool={async (pages, reason) => {
            if (await run(() => adminApi.grantPool(editFirm.firm_id, pages, reason), "Couldn't grant the pages", `Granted ${pages.toLocaleString()} pages to ${editFirm.name}.`)) setEditing(null);
          }}
        />
      )}
    </div>
  );
}
