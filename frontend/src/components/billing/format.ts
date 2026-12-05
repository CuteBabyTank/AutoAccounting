import { formatPeso } from "@/lib/accounting-format";
import type { Frequency, ScheduleRow } from "@/types/billing";

/** "₱8,000" for whole pesos, "₱8,000.50" otherwise. */
export function peso(value: string | number): string {
  const text = formatPeso(value);
  return `₱${text.endsWith(".00") ? text.slice(0, -3) : text}`;
}

export const FREQUENCY_LABEL: Record<Frequency, string> = {
  weekly: "Weekly",
  biweekly: "Every 2 weeks",
  monthly: "Monthly",
  quarterly: "Quarterly",
  yearly: "Yearly",
};

/** Lower-case for running text ("₱8,000 monthly"). */
export const frequencyWord = (f: Frequency) => (f === "biweekly" ? "every 2 weeks" : f);

export function endsText(s: Pick<ScheduleRow, "end_kind" | "end_date" | "end_count" | "created_count">, shortDate: (d: string) => string): string {
  if (s.end_kind === "date" && s.end_date) return `Ends ${shortDate(s.end_date)}`;
  if (s.end_kind === "count" && s.end_count) return `${s.created_count} of ${s.end_count} made`;
  return "Never ends";
}
