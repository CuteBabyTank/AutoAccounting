import type { CasperMeter, PageMeter } from "@/types/plans";
import { manilaDay, manilaTime } from "@/lib/plans-api";

/** "Resets Jan 4" (pages) / "Resets at 12:00 AM" (Casper), in Manila. */
export const pagesReset = (iso: string) => `Resets ${manilaDay(iso)}`;
export const casperReset = (iso: string) => `Resets at ${manilaTime(iso)}`;
export const casperResting = (iso: string) => `Casper is resting until ${manilaTime(iso)}`;
export const poolLine = (pages: number) => `Page pack: ${pages.toLocaleString("en-US")} ${pages === 1 ? "page" : "pages"} left`;

function barColor(pct: number): string {
  if (pct >= 100) return "var(--error)";
  if (pct >= 80) return "var(--alert-warning-text)";
  return "var(--accent)";
}

/** One bar: `label ████░░ 61% · note`. */
export function MeterRow({ label, pct, note, compact = false }: { label: string; pct: number; note?: string; compact?: boolean }) {
  const value = Math.max(0, Math.min(100, Math.round(pct)));
  return (
    <div className={`flex items-center gap-2 ${compact ? "text-xs" : "text-sm"}`}>
      <span className={`shrink-0 text-[var(--text-primary)] ${compact ? "w-28" : "w-36"}`}>{label}</span>
      <span
        role="progressbar"
        aria-label={label}
        aria-valuenow={value}
        aria-valuemin={0}
        aria-valuemax={100}
        className="relative h-1.5 min-w-12 flex-1 overflow-hidden rounded-full bg-[var(--bg-hover)]"
      >
        <span className="absolute inset-y-0 left-0 rounded-full" style={{ width: `${value}%`, background: barColor(value) }} />
      </span>
      <span className="shrink-0 tabular-nums text-[var(--text-secondary)]">{note ? `${value}% · ${note}` : `${value}%`}</span>
    </div>
  );
}

/** The person's pages this cycle and Casper today, plus the firm's page-pack pages when there are any. */
export default function UsageMeter({
  pages,
  casper,
  pool = 0,
  compact = false,
}: {
  pages?: PageMeter | null;
  casper?: CasperMeter | null;
  pool?: number;
  compact?: boolean;
}) {
  return (
    <div className="space-y-1.5">
      {pages && (
        <MeterRow label="Pages this cycle" pct={pages.used_pct} note={pages.resets_at ? pagesReset(pages.resets_at) : undefined} compact={compact} />
      )}
      {casper && (
        <MeterRow label="Casper today" pct={casper.used_pct} note={casper.resets_at ? casperReset(casper.resets_at) : undefined} compact={compact} />
      )}
      {pool > 0 && <p className={`${compact ? "text-xs" : "text-sm"} text-[var(--text-secondary)]`}>{poolLine(pool)}</p>}
    </div>
  );
}
