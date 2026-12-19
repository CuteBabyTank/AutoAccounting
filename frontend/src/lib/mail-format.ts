// Small pure helpers for the Messages screens (kept apart from the components so they can be tested).
import type { MailMessage } from "@/types/mail";

export const HOLD_TEXT: Record<string, string> = {
  sender: "Sent from an address we don't know.",
  budget: "Your page budget ran out.",
  plan_inactive: "Your plan isn't active.",
  pages_used: "This month's pages are used up.",
  archived: "This client is archived.",
  unmatched: "We couldn't tell which client this is.",
  rate: "Too many files at once.",
  off: "Email or uploads were switched off.",
  error: "We couldn't read this file.",
};

/** Hold reasons a manager can clear by sending the files to the reader (archived / unmatched need other fixes). */
const ADDABLE = new Set(["sender", "budget", "plan_inactive", "pages_used", "rate", "off", "error"]);

export function holdText(reason: string | null | undefined): string {
  return (reason && HOLD_TEXT[reason]) || "These files are on hold.";
}

export function canAddHeldFiles(message: MailMessage, isManager: boolean, filed: boolean, uploadOn = true): boolean {
  return (
    isManager && uploadOn && filed && message.direction === "in" && message.ingest_state === "held" &&
    ADDABLE.has(message.hold_reason ?? "") && message.attachments.some((a) => a.state === "held")
  );
}

/** The plain address inside "Name <a@b.ph>" (or the string itself when it already is one). */
export function plainAddress(raw: string): string | null {
  const m = /<([^<>\s]+@[^<>\s]+)>/.exec(raw);
  const addr = (m ? m[1] : raw).trim();
  return /^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$/.test(addr) ? addr : null;
}

/** Who a reply goes to: the last known sender on the thread, else null (the server uses the company's email). */
export function replyTo(messages: MailMessage[]): string | null {
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.direction === "in" && m.sender_ok) return plainAddress(m.from_addr);
  }
  return null;
}

export function replySubject(subject: string): string {
  return /^re:\s/i.test(subject) ? subject : `Re: ${subject}`.slice(0, 200);
}

export function fileCountLabel(n: number): string {
  return `${n} file${n === 1 ? "" : "s"} added`;
}
