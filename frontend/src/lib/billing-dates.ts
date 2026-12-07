// Client-side mirror of backend compute/billing_schedule.py, for the "Next three" preview before a schedule is
// saved. Dates are "YYYY-MM-DD" strings. Occurrence n is always counted from the anchor (never from the previous
// clamped date), so a 31st anchor clamps to Feb 28/29 and is back on the 31st in March. Statement k falls on anchor
// step k + `offset` (moved only by `rebase`, as on the server, so a resume or a rule change never back-dates).
import type { EndKind, Frequency } from "@/types/billing";

export interface Rule {
  frequency: Frequency;
  anchor: string;
  endKind: EndKind;
  endDate: string | null;
  endCount: number | null;
  /** Statement k is anchor step k + offset (0 for a new schedule). */
  offset?: number;
}

const MONTH_STEP: Partial<Record<Frequency, number>> = { monthly: 1, quarterly: 3, yearly: 12 };
const DAY_STEP: Partial<Record<Frequency, number>> = { weekly: 7, biweekly: 14 };
const MAX_COUNT = 600;

const pad = (n: number) => String(n).padStart(2, "0");
const iso = (y: number, m: number, d: number) => `${String(y).padStart(4, "0")}-${pad(m)}-${pad(d)}`;
const daysIn = (year: number, month: number) => new Date(Date.UTC(year, month, 0)).getUTCDate();

export function addDaysIso(day: string, days: number): string {
  const d = new Date(`${day}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

/** The n-th (0-based) statement date. */
export function occurrence(rule: Rule, n: number): string {
  n += rule.offset ?? 0;
  if (n < 0) throw new Error("before the anchor");
  const days = DAY_STEP[rule.frequency];
  if (days) return addDaysIso(rule.anchor, days * n);
  const step = MONTH_STEP[rule.frequency];
  if (!step) throw new Error("unknown frequency");
  const [y, m, d] = rule.anchor.split("-").map(Number);
  const months = m - 1 + step * n;
  const year = y + Math.floor(months / 12);
  const month = (months % 12) + 1;
  return iso(year, month, Math.min(d, daysIn(year, month)));
}

/** The next `n` statement dates, starting after `createdCount` already made. Honors how the schedule ends. */
export function nextDates(rule: Rule, createdCount = 0, n = 3): string[] {
  const out: string[] = [];
  for (let i = Math.max(createdCount, 0); out.length < n && i < createdCount + 20000; i++) {
    if (rule.endKind === "count" && rule.endCount !== null && i >= rule.endCount) break;
    let d: string;
    try {
      d = occurrence(rule, i);
    } catch {
      if (i + (rule.offset ?? 0) < 0) continue; // before the anchor: skip, as the server's `occurrences` stops
      break;
    }
    if (rule.endKind === "date" && rule.endDate !== null && d > rule.endDate) break;
    out.push(d);
  }
  return out;
}

/** The offset that makes statement `createdCount` the first anchor step on or after `today` and after `after`
 *  (the last statement's date). Mirrors the server's `rebase`; `rule.offset` is ignored. */
export function rebase(rule: Rule, createdCount: number, today: string, after: string | null = null): number {
  const base: Rule = { ...rule, offset: 0 };
  const floor = after !== null && after >= today ? addDaysIso(after, 1) : today;
  for (let j = 0; j < 20000; j++) {
    let d: string;
    try {
      d = occurrence(base, j);
    } catch {
      break;
    }
    if (d >= floor) return j - createdCount;
  }
  return rule.offset ?? 0;
}

/** The offset after an edit, as the server's `rebased_offset`: a new frequency / first date once statements exist
 *  restarts at the first step on or after today and after `lastIssued` (the real last statement date); with none made yet it starts at the anchor. */
export function editedOffset(old: Rule, next: Rule, createdCount: number, today: string, lastIssued: string | null): number {
  const changed = old.frequency !== next.frequency || old.anchor !== next.anchor;
  if (!changed) return old.offset ?? 0;
  if (createdCount === 0) return 0;
  return rebase(next, createdCount, today, lastIssued);
}

/** Same checks as the server's `rule_problem`; null when the rule is fine. */
export function ruleProblem(rule: Rule): string | null {
  if (rule.endKind === "never") return null;
  if (rule.endKind === "date") {
    return rule.endDate === null || rule.endDate < rule.anchor ? "The end date must be on or after the first statement." : null;
  }
  if (rule.endKind === "count") {
    const c = rule.endCount;
    return c === null || !Number.isInteger(c) || c < 1 || c > MAX_COUNT ? `Number of statements must be between 1 and ${MAX_COUNT}.` : null;
  }
  return "Pick when billing ends.";
}

/** Today on the firm's Manila calendar ("YYYY-MM-DD"), whatever the browser clock says. */
export function manilaToday(now: Date = new Date()): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Manila", year: "numeric", month: "2-digit", day: "2-digit" }).format(now);
}

/** The next 5th of a month on or after `today` (the form's default first statement date). */
export function nextFifth(today: string): string {
  const [y, m, d] = today.split("-").map(Number);
  if (d <= 5) return iso(y, m, 5);
  return m === 12 ? iso(y + 1, 1, 5) : iso(y, m + 1, 5);
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];

/** "Jan 5" ("Jan 5, 2027" with `year`). */
export function shortDay(day: string, year = false): string {
  const [y, m, d] = day.split("-").map(Number);
  return `${MONTHS[m - 1]} ${d}${year ? `, ${y}` : ""}`;
}

/** "Jan 5 · Feb 5 · Mar 5, 2027" (the year is shown once when all dates share it, else on each). */
export function datesLine(days: string[]): string {
  if (days.length === 0) return "";
  const sameYear = days.every((d) => d.slice(0, 4) === days[0].slice(0, 4));
  if (sameYear) return `${days.map((d) => shortDay(d)).join(" · ")}, ${days[0].slice(0, 4)}`;
  return days.map((d) => shortDay(d, true)).join(" · ");
}

/** What `{period}` becomes for a statement issued on `issue` (matches the server's `period_label`). */
export function periodLabel(frequency: Frequency, issue: string): string {
  const [y, m] = issue.split("-").map(Number);
  if (frequency === "monthly") return `${MONTH_NAMES[m - 1]} ${y}`;
  if (frequency === "quarterly") return `Q${Math.floor((m - 1) / 3) + 1} ${y}`;
  if (frequency === "yearly") return String(y);
  const end = addDaysIso(issue, (DAY_STEP[frequency] ?? 7) - 1);
  return end.slice(0, 4) !== issue.slice(0, 4) ? `${shortDay(issue, true)} to ${shortDay(end, true)}` : `${shortDay(issue)} to ${shortDay(end, true)}`;
}

/** Whole centavos from a typed amount ("8,000.5" -> 800050); null when it isn't a valid amount. */
export function toCentavos(text: string): number | null {
  const t = text.replace(/,/g, "").trim();
  const m = /^(\d+)(?:\.(\d{1,2}))?$/.exec(t);
  if (!m) return null;
  return Number(m[1]) * 100 + Number((m[2] ?? "").padEnd(2, "0") || 0);
}

/** "800050" centavos -> "8000.50" (the form the server takes). */
export function centavosText(c: number): string {
  return `${Math.floor(c / 100)}.${pad(c % 100)}`;
}
