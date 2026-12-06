"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { apiErrorMessage } from "@/lib/accounting-format";
import { accountingApi } from "@/lib/accounting-api";
import { useAuth } from "@/lib/auth";
import { useFeatures } from "@/lib/features";
import { MAIL_READ_EVENT } from "@/lib/focus";
import { mailApi } from "@/lib/mail-api";
import { canAddHeldFiles, fileCountLabel, holdText, replySubject, replyTo } from "@/lib/mail-format";
import { when } from "@/components/mail/ThreadList";
import { BTN, BTN_PRIMARY, INPUT } from "@/components/work/ui";
import type { Company } from "@/types/accounting";
import type { MailMessage, ThreadOut } from "@/types/mail";

const POLL_MS = 30_000;

function Chips({ message, companyId, canAdd, busy, onAdd }: {
  message: MailMessage; companyId: string | null; canAdd: boolean; busy: boolean; onAdd: () => void;
}) {
  const atts = message.attachments;
  if (atts.length === 0) return null;
  const done = atts.filter((a) => a.state === "read" || a.state === "added");
  const held = atts.filter((a) => a.state === "held");
  const reading = atts.filter((a) => a.state === "reading");
  const skipped = atts.filter((a) => a.state === "skipped");
  const sent = atts.filter((a) => a.state === "sent");
  const chip = "rounded-md border border-[var(--border)] bg-[var(--bg-primary)] px-2 py-1 text-xs text-[var(--text-primary)]";
  return (
    <div className="mt-2 flex flex-col gap-1.5 text-xs">
      {sent.length > 0 && <div className="flex flex-wrap gap-1.5">{sent.map((a, i) => <span key={i} className={chip}>{a.name}</span>)}</div>}
      {done.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5">
          <span className={chip}>{fileCountLabel(done.length)}</span>
          {companyId && <a className="text-[var(--accent)] underline" href={`/accounting?company=${companyId}`}>view</a>}
        </div>
      )}
      {reading.length > 0 && <span className={`${chip} w-fit`}>Reading…</span>}
      {held.length > 0 && (
        <div className="flex flex-col gap-1">
          <div className="flex flex-wrap gap-1.5">{held.map((a, i) => <span key={i} className={chip}>{a.name}</span>)}</div>
          <span className="text-[var(--text-secondary)]">{holdText(message.hold_reason)}</span>
          {canAdd && <button disabled={busy} onClick={onAdd} className={`${BTN} w-fit`}>{busy ? "Adding…" : "Add these files to documents"}</button>}
        </div>
      )}
      {skipped.map((a, i) => (
        <span key={i} className={`${chip} w-fit`}>{a.name}{a.reason ? `: ${a.reason}` : ""}</span>
      ))}
    </div>
  );
}

function Bubble({ m, companyId, canManage, uploadOn, busy, onAdd }: {
  m: MailMessage; companyId: string | null; canManage: boolean; uploadOn: boolean; busy: boolean; onAdd: () => void;
}) {
  const filed = companyId !== null;
  const [earlier, setEarlier] = useState(false);
  const mine = m.direction === "out";
  return (
    <div className={`flex ${mine ? "justify-end" : "justify-start"}`}>
      <div className={`max-w-[90%] rounded-2xl px-3 py-2 ${mine ? "bg-[var(--accent-subtle)]" : "border border-[var(--border)] bg-[var(--bg-secondary)]"}`}>
        <div className="mb-1 flex flex-wrap items-center gap-x-2 text-[11px] text-[var(--text-secondary)]">
          <span>{mine ? (m.sent_by_name || "You") : m.from_addr}</span>
          <span>{when(m.created_at)}</span>
          {!mine && !m.sender_ok && (
            <span className="rounded-full bg-[var(--badge-yellow-bg)] px-1.5 font-medium text-[var(--badge-yellow-text)]">Sent from an address we don&apos;t know</span>
          )}
          {mine && m.status === "failed" && (
            <span className="rounded-full bg-[var(--badge-red-bg)] px-1.5 font-medium text-[var(--badge-red-text)]">Not sent</span>
          )}
          {mine && m.status === "sending" && (m.maybe_sent ? (
            <span className="rounded-full bg-[var(--badge-yellow-bg)] px-1.5 font-medium text-[var(--badge-yellow-text)]">May have been sent. Check with the client</span>
          ) : (
            <span className="rounded-full bg-[var(--bg-secondary)] px-1.5 font-medium">Sending…</span>
          ))}
        </div>
        <p className="whitespace-pre-wrap break-words text-sm text-[var(--text-primary)]">{m.body_text}</p>
        {m.quoted_text && (
          <>
            <button onClick={() => setEarlier((v) => !v)} className="mt-1 text-xs text-[var(--accent)]">
              {earlier ? "Hide earlier messages" : "Show earlier messages"}
            </button>
            {earlier && <p className="mt-1 whitespace-pre-wrap break-words border-l-2 border-[var(--border)] pl-2 text-xs text-[var(--text-secondary)]">{m.quoted_text}</p>}
          </>
        )}
        <Chips message={m} companyId={companyId} canAdd={canAddHeldFiles(m, canManage, filed, uploadOn)} busy={busy} onAdd={onAdd} />
      </div>
    </div>
  );
}

interface Props {
  threadId: string;
  /** The company whose Messages view this is; a thread filed under another client is refused. Omit in the Inbox. */
  companyId?: string;
  /** Called after anything that changes the list (reply, close / reopen, filing). */
  onChanged: () => void;
}

export default function ThreadView({ threadId, companyId: viewCompany, onChanged }: Props) {
  const { on } = useFeatures();
  const uploadOn = on("upload");
  const { user } = useAuth();
  const canManage = user?.role === "admin" || user?.role === "enterprise" || user?.role === "manager";
  const [thread, setThread] = useState<ThreadOut | null>(null);
  const [error, setError] = useState("");
  const [note, setNote] = useState("");
  const [reply, setReply] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [companies, setCompanies] = useState<Company[]>([]);
  const [pick, setPick] = useState("");
  const live = useRef(true);
  const bottom = useRef<HTMLDivElement>(null);
  const seen = useRef(0);
  // Bumps on every write; a read that started before the latest write is stale and dropped.
  const stamp = useRef(0);

  const load = useCallback(async () => {
    const started = stamp.current;
    try {
      const t = await mailApi.thread(threadId);
      window.dispatchEvent(new Event(MAIL_READ_EVENT));
      if (!live.current || started !== stamp.current) return;
      setThread(t);
      setError("");
    } catch (e) {
      if (live.current) setError(apiErrorMessage(e, "Couldn't load the conversation"));
    }
  }, [threadId]);

  useEffect(() => {
    live.current = true;
    load();
    // Poll while the tab is showing; a hidden tab waits until it is back.
    const timer = setInterval(() => {
      if (document.visibilityState === "visible") load();
    }, POLL_MS);
    return () => {
      live.current = false;
      clearInterval(timer);
    };
  }, [load]);

  // Scroll to the newest message when one arrives.
  useEffect(() => {
    const n = thread?.messages.length ?? 0;
    if (n > seen.current) bottom.current?.scrollIntoView?.({ block: "nearest" });
    seen.current = n;
  }, [thread?.messages.length]);

  const unmatched = thread !== null && thread.company_id === null;
  useEffect(() => {
    if (!unmatched) return;
    accountingApi.listCompanies().then((c) => live.current && setCompanies(c)).catch(() => undefined);
  }, [unmatched]);

  if (!thread) return error ? <p className="py-4 text-sm text-[var(--alert-error-text)]">{error}</p> : <p className="py-4 text-sm text-[var(--text-secondary)]">Loading…</p>;

  if (viewCompany && thread.company_id && thread.company_id !== viewCompany) {
    return <p className="py-4 text-sm text-[var(--text-secondary)]">This conversation belongs to another client.</p>;
  }
  const filed = thread.company_id !== null;
  const companyId = thread.company_id;

  async function run(key: string, fn: () => Promise<void>, fallback: string) {
    setBusy(key);
    setError("");
    setNote("");
    try {
      await fn();
    } catch (e) {
      setError(apiErrorMessage(e, fallback));
    } finally {
      if (live.current) setBusy(null);
    }
  }

  const send = () =>
    run("send", async () => {
      if (!companyId || !thread) return;
      const out = await mailApi.send(companyId, {
        to: replyTo(thread.messages), cc: [], subject: replySubject(thread.subject), body: reply, thread_id: thread.id, refs: [],
      });
      stamp.current++;
      setThread(out);
      if (out.messages[out.messages.length - 1]?.status === "failed") {
        setError("Not sent, try again");
        return;
      }
      setReply("");
      onChanged();
    }, "Couldn't send the reply");

  const toggle = () =>
    run("status", async () => {
      if (!thread) return;
      await mailApi.setStatus(thread.id, thread.status === "open" ? "closed" : "open");
      await load();
      onChanged();
    }, "Couldn't change the conversation");

  const addFiles = (messageId: string) =>
    run(`add:${messageId}`, async () => {
      const r = await mailApi.addFiles(messageId);
      stamp.current++;
      await load();
      onChanged();
      const bad = [...(r.skipped ?? []), ...(r.lost ?? [])];
      if (bad.length > 0) setNote(`Couldn't add: ${bad.join(", ")}`);
    }, "Couldn't add the files");

  const file = () =>
    run("file", async () => {
      if (!pick || !thread) return;
      const r = await mailApi.fileThread(thread.id, pick);
      await load();
      onChanged();
      if (r.held_files > 0) setNote(`Filed. ${r.held_files} held file${r.held_files === 1 ? "" : "s"} can now be added to documents.`);
    }, "Couldn't file the conversation");

  return (
    <div className="flex min-w-0 flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="min-w-0 flex-1 truncate text-base font-semibold text-[var(--text-primary)]">{thread.subject || "(no subject)"}</h2>
        {filed && <span className="text-xs text-[var(--text-secondary)]">{thread.company_name}</span>}
        <button disabled={busy !== null} onClick={toggle} className={BTN}>{thread.status === "open" ? "Close" : "Reopen"}</button>
      </div>
      {unmatched && (
        <div className="flex flex-wrap items-center gap-2 rounded-lg border border-dashed border-[var(--border)] p-3 text-sm text-[var(--text-primary)]">
          <label htmlFor="file-thread">File under company…</label>
          <select id="file-thread" className={INPUT} value={pick} onChange={(e) => setPick(e.target.value)}>
            <option value="">Choose a company</option>
            {companies.map((c) => <option key={c.id} value={c.id}>{c.registered_name}</option>)}
          </select>
          <button disabled={!pick || busy !== null} onClick={file} className={BTN_PRIMARY}>File</button>
        </div>
      )}
      <div className="flex flex-col gap-2">
        {thread.messages.map((m) => (
          <Bubble key={m.id} m={m} companyId={companyId} canManage={canManage} uploadOn={uploadOn} busy={busy === `add:${m.id}`} onAdd={() => addFiles(m.id)} />
        ))}
        <div ref={bottom} />
      </div>
      {note && <p className="text-sm text-[var(--text-secondary)]">{note}</p>}
      {error && <p role="alert" className="text-sm text-[var(--alert-error-text)]">{error}</p>}
      {filed ? (
        <div className="flex flex-col gap-2">
          <label htmlFor="mail-reply" className="sr-only">Reply</label>
          <textarea id="mail-reply" rows={3} maxLength={20000} className={`${INPUT} w-full`} placeholder="Write a reply" value={reply} onChange={(e) => setReply(e.target.value)} />
          <button disabled={busy !== null || reply.trim() === ""} onClick={send} className={`${BTN_PRIMARY} self-end`}>{busy === "send" ? "Sending…" : "Send reply"}</button>
        </div>
      ) : (
        <p className="text-xs text-[var(--text-secondary)]">File this conversation under a company to reply.</p>
      )}
    </div>
  );
}
