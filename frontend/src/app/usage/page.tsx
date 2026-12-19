"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import UsageMeter, { MeterRow, poolLine } from "@/components/plans/UsageMeter";
import { apiErrorMessage } from "@/lib/accounting-format";
import { plansApi, PLANS_PATH } from "@/lib/plans-api";
import type { UsageReport } from "@/types/plans";

/** Usage: your pages this cycle and Casper today, the firm's page pack, and (owners and managers) every seat. */
export default function UsagePage() {
  const [usage, setUsage] = useState<UsageReport | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    plansApi.usage().then(setUsage).catch((e) => setError(apiErrorMessage(e, "Couldn't load your usage")));
  }, []);

  const me = usage?.me;
  return (
    <div className="lp relative min-h-screen">
      <div className="max-w-3xl p-4 sm:p-8 page-enter">
        <div className="mb-6 flex flex-wrap items-center gap-3">
          <h1 className="mr-auto text-2xl font-bold text-[var(--text-primary)]">Usage</h1>
          <Link href={PLANS_PATH} className="text-sm font-medium text-[var(--accent)] hover:underline">
            Plans
          </Link>
        </div>

        {error && (
          <div className="mb-4 rounded-lg border border-[var(--alert-error-border)] bg-[var(--alert-error-bg)] px-3 py-2 text-sm text-[var(--alert-error-text)]">
            {error}
          </div>
        )}

        {usage && !me && <p className="text-sm text-[var(--text-secondary)]">This space isn&apos;t metered.</p>}

        {me && (
          <section className="mb-6 rounded-xl border border-[var(--border)] bg-[var(--bg-secondary)] p-5">
            <h2 className="mb-3 text-sm font-semibold text-[var(--text-primary)]">You</h2>
            <UsageMeter pages={me.pages} casper={me.casper} />
            <p className="mt-3 text-xs text-[var(--text-secondary)]">
              {me.pages.used.toLocaleString("en-US")} of {me.pages.limit.toLocaleString("en-US")} pages read
              {me.pages.pending ? `, ${me.pages.pending.toLocaleString("en-US")} waiting to be read` : ""}.
            </p>
            {!!usage?.pool && <p className="mt-1 text-xs text-[var(--text-secondary)]">{poolLine(usage.pool)} for everyone in this space.</p>}
          </section>
        )}

        {me && usage?.seats && usage.seats.length > 0 && (
          <section className="rounded-xl border border-[var(--border)] bg-[var(--bg-secondary)] p-5">
            <h2 className="mb-3 text-sm font-semibold text-[var(--text-primary)]">Everyone in this space</h2>
            <ul className="divide-y divide-[var(--border)]">
              {usage.seats.map((seat) => (
                <li key={seat.user_id} className="py-3 first:pt-0 last:pb-0">
                  <p className="mb-1.5 flex items-baseline gap-2 text-sm">
                    <span className="truncate font-medium text-[var(--text-primary)]">{seat.name}</span>
                    <span className="text-xs text-[var(--text-secondary)]">{seat.level === "max" ? "Max" : "Pro"} seat</span>
                    <span className="ml-auto text-xs tabular-nums text-[var(--text-secondary)]">
                      {seat.pages.used.toLocaleString("en-US")} / {seat.pages.limit.toLocaleString("en-US")} pages
                    </span>
                  </p>
                  <MeterRow label="Pages this cycle" pct={seat.pages.used_pct} compact />
                  <div className="mt-1">
                    <MeterRow label="Casper today" pct={seat.casper.used_pct} compact />
                  </div>
                </li>
              ))}
            </ul>
          </section>
        )}
      </div>
    </div>
  );
}
