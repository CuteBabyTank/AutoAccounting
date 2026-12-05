"use client";

import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { X } from "@phosphor-icons/react";
import { accountingApi } from "@/lib/accounting-api";
import { apiErrorMessage } from "@/lib/accounting-format";
import { useAuth } from "@/lib/auth";
import { mailApi } from "@/lib/mail-api";
import { BTN, BTN_PRIMARY, INPUT } from "@/components/work/ui";
import type { MailRef, ThreadOut } from "@/types/mail";

export type MailPreset = "missing" | "resend" | "wrong";

const REPLY_LINE = "You can reply to this email and attach photos or PDFs.";
const LABEL = "mb-1 block text-[11px] font-medium text-[var(--text-secondary)]";
const EMAIL_RE = /^[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+$/;

interface Props {
  company: { id: string; registered_name: string };
  preset?: MailPreset;
  /** Documents the email is about (shown in the email as an "About" list by the server). */
  refs?: MailRef[];
  /** The document as the panel names it ("Invoice Acme 2026-10-04"), for the templates. */
  documentLabel?: string;
  /** Overview rows with no documents, as "1601-C · Oct 2026". */
  missing?: string[];
  threadId?: string;
  onClose: () => void;
  onSent?: (thread: ThreadOut) => void;
}

export function templateFor(preset: MailPreset, opts: { missing: string[]; documentLabel?: string; page?: number }) {
  if (preset === "missing") {
    const lines = opts.missing.map((m) => `• ${m}`).join("\n");
    return {
      subject: "Missing documents",
      body: `Hi,\n\nWe still need these documents to finish your filings:\n\n${lines ? `${lines}\n` : ""}• \n\n${REPLY_LINE}\n\nThank you.`,
    };
  }
  if (preset === "resend") {
    const doc = opts.documentLabel || "one of the documents you sent";
    return {
      subject: "Please re-send a document",
      body: `Hi,\n\nPage ${opts.page ?? 1} of ${doc} is cut off or blurry. Could you send a clearer copy?\n\n${REPLY_LINE}\n\nThank you.`,
    };
  }
  const doc = opts.documentLabel || "one of the documents you sent";
  return {
    subject: "Please check a document",
    body: `Hi,\n\nSomething on ${doc} doesn't look right: \n\nCould you check it and send a corrected copy if needed?\n\nThank you.`,
  };
}

const CHIPS: { key: MailPreset; label: string }[] = [
  { key: "missing", label: "Missing documents" },
  { key: "resend", label: "Please re-send" },
  { key: "wrong", label: "Something looks wrong" },
];

/** Write and send an email to a client. Templates fill the subject and body; everything stays editable. */
export default function ComposeDialog({ company, preset, refs = [], documentLabel, missing = [], threadId, onClose, onSent }: Props) {
  const ref = useRef<HTMLDialogElement>(null);
  const [name, setName] = useState(company.registered_name);
  const [clientEmail, setClientEmail] = useState<string | null>(null);   // null until loaded
  const [to, setTo] = useState("");
  const [showCc, setShowCc] = useState(false);
  const [cc, setCc] = useState("");
  const [subject, setSubject] = useState("");
  const [body, setBody] = useState("");
  const [busy, setBusy] = useState(false);
  // A failed send is still stored in a conversation; a retry goes into the same one.
  const [failedThreadId, setFailedThreadId] = useState<string | null>(null);
  const { user } = useAuth();
  const canEditCompany = user?.role === "admin" || user?.role === "enterprise" || user?.role === "manager";
  const [error, setError] = useState("");

  const page = refs[0]?.page;
  const apply = (p: MailPreset) => {
    const t = templateFor(p, { missing, documentLabel, page });
    setSubject(t.subject);
    setBody(t.body);
  };

  useEffect(() => {
    ref.current?.showModal();
    if (preset) apply(preset);
    let cancelled = false;
    accountingApi
      .listCompanies()
      .then((all) => {
        if (cancelled) return;
        const found = all.find((c) => c.id === company.id);
        const email = found?.email ?? "";
        if (found) setName(found.registered_name);
        setClientEmail(email);
        setTo(email);
      })
      .catch(() => !cancelled && setClientEmail(""));
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const noEmailOnFile = clientEmail === "";
  const ccList = cc.split(/[,;\s]+/).filter(Boolean);
  const toOk = EMAIL_RE.test(to.trim());
  const ccOk = ccList.every((a) => EMAIL_RE.test(a)) && ccList.length <= 5;
  const canSend = !busy && clientEmail !== null && (!noEmailOnFile || canEditCompany) && toOk && ccOk && subject.trim() !== "" && body.trim() !== "";

  async function send() {
    if (!canSend) return;
    setBusy(true);
    setError("");
    try {
      if (noEmailOnFile) {
        // The client's email is kept on the company, so save it there first.
        const all = await accountingApi.listCompanies();
        const full = all.find((c) => c.id === company.id);
        if (!full) throw new Error("missing");
        // eslint-disable-next-line @typescript-eslint/no-unused-vars
        const { id: _id, created_at: _c, archived_at: _a, ...input } = full;
        await accountingApi.updateCompany(company.id, { ...input, email: to.trim() });
        setClientEmail(to.trim());
      }
      const thread = await mailApi.send(company.id, {
        to: to.trim(),
        cc: ccList,
        subject: subject.trim(),
        body,
        thread_id: threadId ?? failedThreadId,
        refs,
      });
      const last = thread.messages[thread.messages.length - 1];
      if (last?.status === "failed") {
        setFailedThreadId(thread.id);
        setError("Not sent, try again");
        return;
      }
      onSent?.(thread);
      onClose();
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't send the email"));
    } finally {
      setBusy(false);
    }
  }

  return createPortal(
    <dialog
      ref={ref}
      aria-labelledby="compose-title"
      onCancel={(e) => {
        e.preventDefault();
        if (!busy) onClose();
      }}
      onClick={(e) => e.target === e.currentTarget && !busy && onClose()}
      className="lp-skin m-auto w-full max-w-lg rounded-xl border border-[var(--border)] bg-[var(--bg-secondary)] p-6 text-[var(--text-primary)] shadow-xl backdrop:bg-black/40"
    >
      <div className="mb-1 flex items-center justify-between">
        <h3 id="compose-title" className="text-lg font-semibold">{threadId ? "Reply" : "Email client"}</h3>
        <button type="button" onClick={onClose} disabled={busy} aria-label="Close" className="-mr-1.5 rounded-lg p-1.5 text-[var(--text-secondary)] hover:bg-[var(--bg-primary)]">
          <X size={18} />
        </button>
      </div>
      <p className="mb-3 truncate text-sm text-[var(--text-secondary)]">{name}</p>

      {!threadId && (
        <div className="mb-3 flex flex-wrap gap-1.5" aria-label="Templates">
          {CHIPS.map((c) => (
            <button key={c.key} type="button" className={BTN} disabled={busy} onClick={() => apply(c.key)}>{c.label}</button>
          ))}
        </div>
      )}

      <div className="space-y-3">
        <div>
          <label className={LABEL} htmlFor="mail-to">{noEmailOnFile ? "Add the client's email" : "To"}</label>
          <input id="mail-to" type="email" className={`${INPUT} w-full`} value={to} disabled={busy || clientEmail === null || (noEmailOnFile && !canEditCompany)} maxLength={255} onChange={(e) => setTo(e.target.value)} />
          {noEmailOnFile && (
            <p className="mt-1 text-xs text-[var(--text-secondary)]">
              {canEditCompany ? "We'll save it on the company." : "Ask a manager to add this client's email on the company."}
            </p>
          )}
        </div>
        {showCc ? (
          <div>
            <label className={LABEL} htmlFor="mail-cc">CC (up to 5, separated by commas)</label>
            <input id="mail-cc" className={`${INPUT} w-full`} value={cc} disabled={busy} onChange={(e) => setCc(e.target.value)} />
            {!ccOk && <p className="mt-1 text-xs text-[var(--alert-error-text)]">Check the CC addresses.</p>}
          </div>
        ) : (
          <button type="button" className="text-sm font-medium text-[var(--accent)] hover:underline" onClick={() => setShowCc(true)}>Add CC</button>
        )}
        <div>
          <label className={LABEL} htmlFor="mail-subject">Subject</label>
          <input id="mail-subject" className={`${INPUT} w-full`} value={subject} disabled={busy} maxLength={200} onChange={(e) => setSubject(e.target.value.replace(/[\r\n]+/g, " "))} />
        </div>
        <div>
          <label className={LABEL} htmlFor="mail-body">Message</label>
          <textarea id="mail-body" className={`${INPUT} w-full`} rows={10} value={body} disabled={busy} maxLength={20000} onChange={(e) => setBody(e.target.value)} />
        </div>
        {refs.length > 0 && <p className="text-xs text-[var(--text-secondary)]">The email will list the document it is about.</p>}
      </div>

      {error && <p role="alert" className="mt-3 text-sm text-[var(--alert-error-text)]">{error}</p>}
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" className={BTN} onClick={onClose} disabled={busy}>Cancel</button>
        <button type="button" className={BTN_PRIMARY} onClick={send} disabled={!canSend}>{busy ? "Sending…" : "Send"}</button>
      </div>
    </dialog>,
    document.body,
  );
}
