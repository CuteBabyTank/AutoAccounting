import { describe, expect, it } from "vitest";
import { canAddHeldFiles, holdText, plainAddress, replySubject, replyTo } from "./mail-format";
import { parseTarget, targetHref } from "./search-nav";
import type { SearchItem } from "@/types/search";
import type { MailMessage } from "@/types/mail";

const msg = (over: Partial<MailMessage>): MailMessage => ({
  id: "m", direction: "in", status: "received", from_addr: "a@b.ph", to_addrs: [], cc_addrs: [], body_text: "",
  quoted_text: null, sender_ok: true, attachments: [], ingest_state: null, hold_reason: null, upload_id: null,
  created_at: "", sent_by_name: "", maybe_sent: false, ...over,
});
const held = { name: "a.pdf", size: 1, type: "application/pdf", state: "held" as const };

describe("mail format", () => {
  it("words each hold reason", () => {
    expect(holdText("budget")).toBe("Your page budget ran out.");
    expect(holdText("plan_inactive")).toBe("Your plan isn't active.");
    expect(holdText("pages_used")).toBe("This month's pages are used up.");
    expect(holdText("sender")).toBe("Sent from an address we don't know.");
    expect(holdText("???")).toBe("These files are on hold.");
  });
  it("offers Add files only to managers, on a filed thread, for fixable reasons", () => {
    const m = msg({ ingest_state: "held", hold_reason: "sender", attachments: [held] });
    expect(canAddHeldFiles(m, true, true)).toBe(true);
    expect(canAddHeldFiles(m, false, true)).toBe(false);
    expect(canAddHeldFiles(m, true, false)).toBe(false);
    expect(canAddHeldFiles(m, true, true, false)).toBe(false);
    expect(canAddHeldFiles({ ...m, hold_reason: "pages_used" }, true, true)).toBe(true);
    expect(canAddHeldFiles({ ...m, hold_reason: "plan_inactive" }, true, true)).toBe(true);
    expect(canAddHeldFiles({ ...m, hold_reason: "archived" }, true, true)).toBe(false);
    expect(canAddHeldFiles({ ...m, hold_reason: "unmatched" }, true, true)).toBe(false);
    expect(canAddHeldFiles({ ...m, ingest_state: "read" }, true, true)).toBe(false);
  });
  it("replies to the last known sender", () => {
    expect(replyTo([msg({ from_addr: "Juan <juan@x.ph>" }), msg({ direction: "out" })])).toBe("juan@x.ph");
    expect(replyTo([msg({ sender_ok: false })])).toBeNull();
    expect(plainAddress("not an address")).toBeNull();
  });
  it("prefixes Re: once", () => {
    expect(replySubject("Invoices")).toBe("Re: Invoices");
    expect(replySubject("RE: Invoices")).toBe("RE: Invoices");
  });
});

describe("parseTarget messages", () => {
  const id = "123e4567-e89b-42d3-a456-426614174000";
  it("opens a thread by UUID only", () => {
    const t = parseTarget(new URLSearchParams(`company=${id}&view=messages&thread=${id}`));
    expect(t.ref?.view).toBe("messages");
    expect(t.threadId).toBe(id);
    expect(parseTarget(new URLSearchParams(`company=${id}&view=messages&thread=nope`)).threadId).toBeNull();
  });
});

describe("targetHref messages", () => {
  const id = "123e4567-e89b-42d3-a456-426614174000";
  const item = (company_id: string | null): SearchItem => ({
    type: "messages", id, company_id, company_name: "", title: "", subtitle: "", date: null, amount: null, matched: [], score: 0,
  });
  it("opens a client's thread under the company and an unmatched one in the Inbox", () => {
    expect(targetHref(item(id))).toBe(`/accounting?company=${id}&view=messages&thread=${id}`);
    expect(targetHref(item(null))).toBe(`/accounting/inbox?thread=${id}`);
  });
});
