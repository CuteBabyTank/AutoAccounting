"use client";

import { useCallback, useState } from "react";
import BillingSettings from "@/components/billing/BillingSettings";
import ScheduleForm from "@/components/billing/ScheduleForm";
import SchedulesTab from "@/components/billing/SchedulesTab";
import StatementForm from "@/components/billing/StatementForm";
import StatementsTab from "@/components/billing/StatementsTab";
import { BTN, BTN_PRIMARY } from "@/components/work/ui";
import { useAuth } from "@/lib/auth";

const TABS = ["statements", "schedules", "settings"] as const;
type Tab = (typeof TABS)[number];
const TAB_LABEL: Record<Tab, string> = { statements: "Statements", schedules: "Schedules", settings: "Settings" };

export default function BillingPage() {
  const { user } = useAuth();
  const [tab, setTab] = useState<Tab>("statements");
  const [form, setForm] = useState<"schedule" | "statement" | null>(null);
  const [refresh, setRefresh] = useState(0);
  const bump = useCallback(() => setRefresh((n) => n + 1), []);
  const allowed = user?.role === "admin" || user?.role === "enterprise" || user?.role === "manager";

  return (
    <div className="lp relative min-h-screen">
      <div className="max-w-5xl p-4 sm:p-8 page-enter">
        <div className="mb-4 flex flex-wrap items-center gap-2">
          <h1 className="text-2xl font-bold text-[var(--text-primary)]">Billing</h1>
          {allowed && (
            <div className="ml-auto flex gap-2">
              <button type="button" className={BTN} onClick={() => setForm("statement")}>New statement</button>
              <button type="button" className={BTN_PRIMARY} onClick={() => setForm("schedule")}>New schedule</button>
            </div>
          )}
        </div>
        {!allowed ? (
          <p className="text-sm text-[var(--text-secondary)]">Billing is for firm owners and managers.</p>
        ) : (
          <>
            <div role="tablist" className="mb-4 flex w-fit rounded-lg border border-[var(--border)] bg-[var(--bg-secondary)] p-0.5">
              {TABS.map((t) => (
                <button
                  key={t}
                  role="tab"
                  aria-selected={tab === t}
                  onClick={() => setTab(t)}
                  className={`rounded-md px-3 py-1.5 text-sm font-medium ${tab === t ? "bg-[var(--accent-subtle)] text-[var(--text-primary)]" : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"}`}
                >
                  {TAB_LABEL[t]}
                </button>
              ))}
            </div>
            {tab === "statements" && <StatementsTab refreshKey={refresh} onChanged={bump} />}
            {tab === "schedules" && <SchedulesTab refreshKey={refresh} onChanged={bump} />}
            {tab === "settings" && <div className="max-w-xl"><BillingSettings /></div>}
            {form === "schedule" && <ScheduleForm onClose={() => setForm(null)} onSaved={bump} />}
            {form === "statement" && <StatementForm onClose={() => setForm(null)} onChanged={bump} />}
          </>
        )}
      </div>
    </div>
  );
}
