"use client";

import AmountInput from "@/components/AmountInput";
import { INPUT } from "@/components/work/ui";
import { toCentavos, centavosText } from "@/lib/billing-dates";
import { peso } from "@/components/billing/format";
import type { BillingLine } from "@/types/billing";

export const MAX_LINES = 20;

export interface LineDraft {
  description: string;
  amount: string;
}

/** Drafts the server will take (every line has text and a valid amount), amounts as 2-decimal strings; else null. */
export function cleanLines(lines: LineDraft[]): BillingLine[] | null {
  const out: BillingLine[] = [];
  for (const l of lines) {
    const c = toCentavos(l.amount);
    if (!l.description.trim() || c === null || c < 1) return null;
    out.push({ description: l.description.trim(), amount: centavosText(c) });
  }
  return out.length ? out : null;
}

interface Props {
  lines: LineDraft[];
  onChange: (lines: LineDraft[]) => void;
  disabled?: boolean;
  addVat: boolean;
  onAddVat: (on: boolean) => void;
  /** What {period} will read as, shown under the first line. */
  periodHint?: string;
}

/** Amount + description rows, "+ Add another line", optional 12% VAT, and a preview total (the server recomputes it). */
export default function LinesEditor({ lines, onChange, disabled, addVat, onAddVat, periodHint }: Props) {
  const set = (i: number, patch: Partial<LineDraft>) => onChange(lines.map((l, j) => (j === i ? { ...l, ...patch } : l)));
  const cents = lines.map((l) => toCentavos(l.amount));
  const sub = cents.reduce<number>((n, c) => n + (c ?? 0), 0);
  const vat = addVat ? Math.round(sub * 0.12) : 0;
  const showTotal = lines.length > 1 || addVat;
  return (
    <div className="space-y-2">
      {lines.map((l, i) => (
        <div key={i}>
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm text-[var(--text-secondary)]">₱</span>
            <AmountInput
              aria-label={`Amount, line ${i + 1}`}
              className={`${INPUT} w-32 text-right`}
              placeholder="0.00"
              value={l.amount}
              disabled={disabled}
              onValueChange={(v) => set(i, { amount: v })}
            />
            <span className="text-sm text-[var(--text-secondary)]">for</span>
            <input
              aria-label={`Description, line ${i + 1}`}
              className={`${INPUT} min-w-0 flex-1`}
              value={l.description}
              maxLength={200}
              disabled={disabled}
              onChange={(e) => set(i, { description: e.target.value })}
            />
            {lines.length > 1 && (
              <button type="button" aria-label={`Remove line ${i + 1}`} disabled={disabled} className="rounded px-2 text-sm text-[var(--text-secondary)] hover:text-[var(--text-primary)]" onClick={() => onChange(lines.filter((_, j) => j !== i))}>
                Remove
              </button>
            )}
          </div>
          {l.amount.trim() !== "" && (c => c === null || c < 1)(cents[i]) && (
            <p className="mt-1 text-xs text-[var(--alert-error-text)]">Enter an amount like 8000 or 8,000.50</p>
          )}
          {i === 0 && periodHint && l.description.includes("{period}") && (
            <p className="mt-1 text-xs text-[var(--text-secondary)]">Reads as: {l.description.replace("{period}", periodHint)}</p>
          )}
        </div>
      ))}
      <div className="flex flex-wrap items-center gap-4">
        {lines.length < MAX_LINES && (
          <button type="button" disabled={disabled} className="text-sm font-medium text-[var(--accent)] hover:underline" onClick={() => onChange([...lines, { description: "", amount: "" }])}>
            + Add another line
          </button>
        )}
        <label className="flex items-center gap-2 text-sm text-[var(--text-secondary)]">
          <input type="checkbox" checked={addVat} disabled={disabled} onChange={(e) => onAddVat(e.target.checked)} /> Add 12% VAT
        </label>
      </div>
      {showTotal && (
        <p className="text-sm text-[var(--text-secondary)]">
          Total <span className="aa-amount font-medium text-[var(--text-primary)]">{peso(sub / 100 + vat / 100)}</span>
          {addVat && <> (VAT <span className="aa-amount">{peso(vat / 100)}</span>)</>}
        </p>
      )}
    </div>
  );
}
