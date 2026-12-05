"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import ScheduleForm from "@/components/billing/ScheduleForm";
import { frequencyWord, peso } from "@/components/billing/format";
import { BTN, shortDate } from "@/components/work/ui";
import { useAuth } from "@/lib/auth";
import { billingApi } from "@/lib/billing-api";
import { useFeatures } from "@/lib/features";
import type { ScheduleRow } from "@/types/billing";

interface Summary {
  schedules: ScheduleRow[];
  unpaidCount: number;
  unpaidTotal: string;
}

/** Company Overview: this client's billing in one line, or "Set up billing". Owners and managers only. */
export default function BillingCard({ companyId }: { companyId: string }) {
  const { user } = useAuth();
  const { on } = useFeatures();
  const allowed = on("billing") && (user?.role === "admin" || user?.role === "enterprise" || user?.role === "manager");
  const [summary, setSummary] = useState<Summary | null>(null);
  const [failed, setFailed] = useState(false);
  const [open, setOpen] = useState(false);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    if (!allowed) return;
    let cancelled = false;
    Promise.all([
      billingApi.schedules(companyId),
      billingApi.statements({ company_id: companyId, status: "sent", limit: 1 }),
      billingApi.statements({ company_id: companyId, status: "proof_received", limit: 1 }),
    ])
      .then(([schedules, sent, proof]) => {
        if (!cancelled) setSummary({ schedules, unpaidCount: sent.total + proof.total, unpaidTotal: sent.unpaid_total });
      })
      .catch(() => !cancelled && setFailed(true));
    return () => {
      cancelled = true;
    };
  }, [companyId, allowed, tick]);

  const reload = useCallback(() => setTick((n) => n + 1), []);
  if (!allowed || failed) return null;

  const active = summary?.schedules.find((s) => s.active) ?? summary?.schedules[0];
  const parts: string[] = [];
  if (active) {
    parts.push(`${peso(active.total)} ${frequencyWord(active.frequency)}`);
    parts.push(active.active && active.next_run_on ? `next ${shortDate(active.next_run_on).replace(/,? \d{4}$/, "")}` : active.active ? "nothing more due" : "paused");
  }
  const unpaid = summary && summary.unpaidCount > 0 ? `${summary.unpaidCount} unpaid (${peso(summary.unpaidTotal)})` : "";
  return (
    <div>
      <h3 className="mb-2 text-sm font-semibold text-[var(--text-primary)]">Billing</h3>
      <div className="flex flex-wrap items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg-primary)] px-3 py-2 text-sm">
        {!summary ? (
          <span className="text-[var(--text-secondary)]">Loading…</span>
        ) : (
          <>
            {active ? (
              <span className="aa-amount text-[var(--text-primary)]">{parts.join(" · ")}{unpaid ? ` · ${unpaid}` : ""}</span>
            ) : (
              <span className="text-[var(--text-secondary)]">{unpaid ? <span className="aa-amount">{unpaid}</span> : "Not billed yet."}</span>
            )}
            <span className="ml-auto flex gap-2">
              {!active && <button type="button" className={BTN} onClick={() => setOpen(true)}>Set up billing</button>}
              <Link href="/accounting/billing" className={BTN}>Open billing</Link>
            </span>
          </>
        )}
      </div>
      {open && <ScheduleForm companyId={companyId} onClose={() => setOpen(false)} onSaved={reload} />}
    </div>
  );
}
