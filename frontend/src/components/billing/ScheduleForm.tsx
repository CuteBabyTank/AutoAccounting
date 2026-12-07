"use client";

import { useEffect, useMemo, useState } from "react";
import Dialog, { LABEL } from "@/components/billing/Dialog";
import BillingSettings from "@/components/billing/BillingSettings";
import LinesEditor, { cleanLines, type LineDraft } from "@/components/billing/LinesEditor";
import { FREQUENCY_LABEL } from "@/components/billing/format";
import { BTN, BTN_PRIMARY, INPUT } from "@/components/work/ui";
import { accountingApi } from "@/lib/accounting-api";
import { apiErrorMessage } from "@/lib/accounting-format";
import { billingApi } from "@/lib/billing-api";
import { datesLine, editedOffset, manilaToday, nextDates, nextFifth, periodLabel, ruleProblem, type Rule } from "@/lib/billing-dates";
import type { Company } from "@/types/accounting";
import type { BillingSettingsOut, EndKind, Frequency, ScheduleRow } from "@/types/billing";

const FREQUENCIES: Frequency[] = ["weekly", "biweekly", "monthly", "quarterly", "yearly"];
const DEFAULT_LINE = "Accounting services – {period}";

interface Props {
  /** Prefill (and lock) the client, as from a company's Overview. */
  companyId?: string;
  /** Edit this schedule instead of making a new one. */
  schedule?: ScheduleRow;
  onClose: () => void;
  onSaved: (s: ScheduleRow) => void;
}

/** Set up recurring billing for a client on one screen. */
export default function ScheduleForm({ companyId, schedule, onClose, onSaved }: Props) {
  const [companies, setCompanies] = useState<Company[] | null>(null);
  const [settings, setSettings] = useState<BillingSettingsOut | null>(null);
  const [company, setCompany] = useState(schedule?.company_id ?? companyId ?? "");
  const [lines, setLines] = useState<LineDraft[]>(
    schedule ? schedule.lines.map((l) => ({ description: l.description, amount: l.amount })) : [{ description: DEFAULT_LINE, amount: "" }],
  );
  const [addVat, setAddVat] = useState(schedule?.add_vat ?? false);
  const [frequency, setFrequency] = useState<Frequency>(schedule?.frequency ?? "monthly");
  const [anchor, setAnchor] = useState(schedule?.anchor_date ?? nextFifth(manilaToday()));
  const [dueDays, setDueDays] = useState<string | null>(schedule ? String(schedule.due_days) : null);
  const [endKind, setEndKind] = useState<EndKind>(schedule?.end_kind ?? "never");
  const [endDate, setEndDate] = useState(schedule?.end_date ?? "");
  const [endCount, setEndCount] = useState(String(schedule?.end_count ?? 12));
  const [autoSend, setAutoSend] = useState(schedule?.auto_send ?? true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [done, setDone] = useState<ScheduleRow | null>(null);
  const [detailsSaved, setDetailsSaved] = useState(false);

  useEffect(() => {
    let cancelled = false;
    accountingApi.listCompanies().then((c) => !cancelled && setCompanies(c)).catch((e) => !cancelled && setError(apiErrorMessage(e, "Couldn't load your clients")));
    billingApi.settings().then((s) => !cancelled && setSettings(s)).catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  const due = dueDays ?? String(settings?.default_due_days ?? 15);
  const needsDetails = !schedule && settings !== null && settings.billing_name === "" && !detailsSaved;
  const picked = companies?.find((c) => c.id === company);
  const rule: Rule = {
    frequency, anchor, endKind,
    endDate: endKind === "date" && endDate ? endDate : null,
    endCount: endKind === "count" && endCount.trim() !== "" ? Number(endCount) : null,
  };
  const problem = ruleProblem(rule);
  const cleaned = cleanLines(lines);
  const dueNum = Number(due);
  const dueOk = due.trim() !== "" && Number.isInteger(dueNum) && dueNum >= 0 && dueNum <= 120;
  const preview = useMemo(() => {
    if (!anchor || problem) return [];
    if (!schedule) return nextDates(rule, 0, 3);
    // As the server will save it: a new frequency / first date after statements exist restarts from today.
    const saved: Rule = {
      frequency: schedule.frequency, anchor: schedule.anchor_date, endKind: schedule.end_kind, endDate: schedule.end_date,
      endCount: schedule.end_count, offset: schedule.occurrence_offset,
    };
    const offset = editedOffset(saved, rule, schedule.created_count, manilaToday(), schedule.last_issue_date ?? null);
    return nextDates({ ...rule, offset }, schedule.created_count, 3);
  },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [frequency, anchor, endKind, endDate, endCount, problem, schedule]);
  const canSave = !busy && !needsDetails && !!company && !!cleaned && !!anchor && dueOk && !problem;

  async function save() {
    if (!canSave || !cleaned) return;
    setBusy(true);
    setError("");
    try {
      const body = {
        lines: cleaned, add_vat: addVat, frequency, anchor_date: anchor, end_kind: endKind,
        end_date: rule.endDate, end_count: rule.endCount, due_days: dueNum, auto_send: autoSend,
      };
      const saved = schedule ? await billingApi.updateSchedule(schedule.id, body) : await billingApi.createSchedule({ company_id: company, ...body });
      onSaved(saved);
      setDone(saved);
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't save the schedule"));
    } finally {
      setBusy(false);
    }
  }

  if (done) {
    return (
      <Dialog title="Billing is set up" subtitle={done.company_name} onClose={onClose}>
        <p className="text-sm text-[var(--text-primary)]">
          {done.next_dates.length ? <>Next three: {datesLine(done.next_dates)}</> : "No more statements are due."}
        </p>
        <p className="mt-1 text-sm text-[var(--text-secondary)]">
          {done.auto_send ? "Each statement is emailed to the client as it comes due." : "Each statement is prepared as a draft and waits for you to send it."}
        </p>
        {done.blocked && <p className="mt-2 text-sm text-[var(--badge-yellow-text)]">{done.blocked === "No client email" ? "Add the client's email on the company before the first statement can go out." : done.blocked}</p>}
        <div className="mt-4 flex justify-end">
          <button type="button" className={BTN_PRIMARY} onClick={onClose}>Done</button>
        </div>
      </Dialog>
    );
  }

  return (
    <Dialog title={schedule ? "Edit billing schedule" : "Set up billing"} busy={busy} wide onClose={onClose}>
      {needsDetails ? (
        <div className="mt-2">
          <p className="mb-3 text-sm text-[var(--text-secondary)]">First, your details. They go on every statement.</p>
          <BillingSettings compact onSaved={() => setDetailsSaved(true)} />
        </div>
      ) : (
        <div className="mt-3 space-y-4">
          <div>
            <label className={LABEL} htmlFor="sf-client">Bill</label>
            <select id="sf-client" className={`${INPUT} w-full`} value={company} disabled={busy || !!schedule || !!companyId} onChange={(e) => setCompany(e.target.value)}>
              <option value="">Pick a client</option>
              {(companies ?? []).filter((c) => !c.archived_at || c.id === company).map((c) => <option key={c.id} value={c.id}>{c.registered_name}</option>)}
            </select>
            {picked && !picked.email && <p className="mt-1 text-xs text-[var(--badge-yellow-text)]">This client has no email yet. Add it on the company so statements can be sent.</p>}
          </div>

          <div>
            <span className={LABEL}>Amount</span>
            <LinesEditor lines={lines} onChange={setLines} disabled={busy} addVat={addVat} onAddVat={setAddVat} periodHint={anchor ? periodLabel(frequency, anchor) : undefined} />
          </div>

          <div>
            <span className={LABEL}>How often</span>
            <div role="radiogroup" aria-label="How often" className="flex flex-wrap gap-1.5">
              {FREQUENCIES.map((f) => (
                <button key={f} type="button" role="radio" aria-checked={frequency === f} disabled={busy} onClick={() => setFrequency(f)}
                  className={`rounded-full border px-3 py-1 text-sm font-medium ${frequency === f ? "border-[var(--accent)] bg-[var(--accent-subtle)] text-[var(--text-primary)]" : "border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"}`}>
                  {FREQUENCY_LABEL[f]}
                </button>
              ))}
            </div>
          </div>

          <div className="flex flex-wrap items-end gap-4">
            <div>
              <label className={LABEL} htmlFor="sf-first">First statement on</label>
              <input id="sf-first" type="date" className={INPUT} value={anchor} disabled={busy} onChange={(e) => setAnchor(e.target.value)} />
            </div>
            <div>
              <label className={LABEL} htmlFor="sf-due">Due, days after</label>
              <input id="sf-due" type="number" min={0} max={120} className={`${INPUT} w-20`} value={due} disabled={busy} onChange={(e) => setDueDays(e.target.value)} />
            </div>
          </div>

          <fieldset className="text-sm">
            <legend className={LABEL}>Ends</legend>
            <div className="flex flex-wrap items-center gap-x-5 gap-y-2">
              <label className="flex items-center gap-2"><input type="radio" name="sf-ends" checked={endKind === "never"} disabled={busy} onChange={() => setEndKind("never")} /> Never</label>
              <label className="flex items-center gap-2">
                <input type="radio" name="sf-ends" checked={endKind === "date"} disabled={busy} onChange={() => setEndKind("date")} /> On
                <input type="date" aria-label="End date" className={INPUT} value={endDate} disabled={busy || endKind !== "date"} onChange={(e) => setEndDate(e.target.value)} />
              </label>
              <label className="flex items-center gap-2">
                <input type="radio" name="sf-ends" checked={endKind === "count"} disabled={busy} onChange={() => setEndKind("count")} /> After
                <input type="number" min={1} max={600} aria-label="Number of statements" className={`${INPUT} w-20`} value={endCount} disabled={busy || endKind !== "count"} onChange={(e) => setEndCount(e.target.value)} /> statements
              </label>
            </div>
            {problem && <p className="mt-1 text-xs text-[var(--alert-error-text)]">{problem}</p>}
          </fieldset>

          <div>
            <label className="flex items-center gap-2 text-sm">
              <input type="checkbox" checked={autoSend} disabled={busy} onChange={(e) => setAutoSend(e.target.checked)} /> Send automatically
            </label>
            <p className="ml-6 text-xs text-[var(--text-secondary)]">Off means we prepare it and you click Send.</p>
          </div>

          {preview.length > 0 && <p className="text-sm text-[var(--text-primary)]">Next three: {datesLine(preview)}</p>}
          {error && <p role="alert" className="text-sm text-[var(--alert-error-text)]">{error}</p>}
          <div className="flex justify-end gap-2">
            <button type="button" className={BTN} disabled={busy} onClick={onClose}>Cancel</button>
            <button type="button" className={BTN_PRIMARY} disabled={!canSave} onClick={save}>{busy ? "Saving…" : "Save"}</button>
          </div>
        </div>
      )}
    </Dialog>
  );
}
