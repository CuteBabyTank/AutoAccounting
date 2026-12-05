"use client";

import { useEffect, useState } from "react";
import ScheduleForm from "@/components/billing/ScheduleForm";
import { endsText, frequencyWord, peso } from "@/components/billing/format";
import { confirmDialog } from "@/components/ui/Dialogs";
import { BTN, Chip, shortDate } from "@/components/work/ui";
import { apiErrorMessage } from "@/lib/accounting-format";
import { billingApi } from "@/lib/billing-api";
import type { ScheduleRow } from "@/types/billing";

interface Props {
  refreshKey: number;
  onChanged: () => void;
}

export default function SchedulesTab({ refreshKey, onChanged }: Props) {
  const [rows, setRows] = useState<ScheduleRow[] | null>(null);
  const [error, setError] = useState("");
  const [editing, setEditing] = useState<ScheduleRow | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    billingApi.schedules().then((r) => !cancelled && setRows(r)).catch((e) => !cancelled && setError(apiErrorMessage(e, "Couldn't load the schedules")));
    return () => {
      cancelled = true;
    };
  }, [refreshKey]);

  const reload = onChanged;

  async function run(s: ScheduleRow, fn: () => Promise<unknown>, fallback: string) {
    setBusyId(s.id);
    setError("");
    try {
      await fn();
      reload();
    } catch (e) {
      setError(apiErrorMessage(e, fallback));
    } finally {
      setBusyId(null);
    }
  }

  async function remove(s: ScheduleRow) {
    if (!(await confirmDialog({ title: "Delete this schedule?", message: s.company_name, confirmLabel: "Delete", danger: true }))) return;
    await run(s, () => billingApi.deleteSchedule(s.id), "Couldn't delete it");
  }

  return (
    <div>
      {error && <p role="alert" className="mb-3 text-sm text-[var(--alert-error-text)]">{error}</p>}
      {rows && rows.length === 0 && <p className="text-sm text-[var(--text-secondary)]">No schedules yet. Use New schedule to bill a client on repeat.</p>}
      <ul className="divide-y divide-[var(--border)] rounded-lg border border-[var(--border)] bg-[var(--bg-primary)] empty:hidden">
        {rows?.map((s) => {
          const busy = busyId === s.id;
          return (
            <li key={s.id} className="px-3 py-2 text-sm">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium text-[var(--text-primary)]">{s.company_name}</span>
                <span className="text-[var(--text-secondary)]"><span className="aa-amount">{peso(s.total)}</span> {frequencyWord(s.frequency)}</span>
                <Chip tone={s.auto_send ? "blue" : "gray"}>{s.auto_send ? "Sends automatically" : "You send"}</Chip>
                {s.blocked && <Chip tone={s.blocked === "Paused" ? "gray" : "yellow"}>{s.blocked}</Chip>}
              </div>
              <div className="mt-1 flex flex-wrap items-center gap-2">
                <span className="text-xs text-[var(--text-secondary)]">
                  {s.next_run_on ? `Next ${shortDate(s.next_run_on)}` : "Nothing more due"} · {endsText(s, shortDate)}
                </span>
                <span className="ml-auto flex flex-wrap gap-1.5">
                  <button type="button" className={BTN} disabled={busy} onClick={() => setEditing(s)}>Edit</button>
                  <button type="button" className={BTN} disabled={busy} onClick={() => run(s, () => billingApi.updateSchedule(s.id, { active: !s.active }), "Couldn't change it")}>{s.active ? "Pause" : "Resume"}</button>
                  {s.created_count === 0 && <button type="button" className={BTN} disabled={busy} onClick={() => remove(s)}>Delete</button>}
                </span>
              </div>
              {s.last_error && <p className="mt-1 text-xs text-[var(--alert-error-text)]">{s.last_error}</p>}
            </li>
          );
        })}
      </ul>
      {editing && <ScheduleForm schedule={editing} onClose={() => setEditing(null)} onSaved={reload} />}
    </div>
  );
}
