"use client";

import { useState } from "react";
import { Copy, CheckCircle, PaperPlaneTilt } from "@phosphor-icons/react";
import { teamApi } from "@/lib/api";
import { apiErrorMessage } from "@/lib/accounting-format";
import type { Invite } from "@/types";

/** Team page: invite someone by email. Owners pick employee or manager; managers invite employees only. */
export default function InviteForm({ isOwner, onInvited }: { isOwner: boolean; onInvited: () => void }) {
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<"employee" | "manager">("employee");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [link, setLink] = useState("");
  const [copied, setCopied] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    const value = email.trim();
    if (!value) return;
    setError("");
    setNotice("");
    setLink("");
    setBusy(true);
    try {
      const made: Invite = await teamApi.invite(value, isOwner ? role : "employee");
      setEmail("");
      setNotice(made.sent === false && !made.link ? "Invite saved, but the email didn't go out. Try Resend." : `Invite sent to ${made.email}.`);
      if (made.link) setLink(made.link);
      onInvited();
    } catch (err) {
      setError(apiErrorMessage(err, "Couldn't send that invite"));
    } finally {
      setBusy(false);
    }
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText(link);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      /* the link stays visible to copy by hand */
    }
  }

  return (
    <form onSubmit={submit} data-tour="add-member" className="mb-4 flex flex-wrap items-center gap-2">
      <input
        type="email"
        value={email}
        onChange={(e) => setEmail(e.target.value)}
        placeholder="colleague@firm.com"
        aria-label="Email to invite"
        className="w-72 rounded-lg border border-[var(--border)] bg-[var(--bg-secondary)] px-3 py-2 text-sm text-[var(--text-primary)] focus:outline-none focus:border-[var(--accent)]"
      />
      <select
        value={isOwner ? role : "employee"}
        onChange={(e) => setRole(e.target.value as "employee" | "manager")}
        disabled={!isOwner}
        aria-label="Role"
        title={isOwner ? "Role" : "Managers invite employees"}
        className="rounded-lg border border-[var(--border)] bg-[var(--bg-secondary)] px-3 py-2 text-sm text-[var(--text-primary)] focus:outline-none focus:border-[var(--accent)] disabled:opacity-60"
      >
        <option value="employee">Employee</option>
        {isOwner && <option value="manager">Manager</option>}
      </select>
      <button
        type="submit"
        disabled={busy || !email.trim()}
        className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3 py-2 text-sm font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
      >
        <PaperPlaneTilt size={16} /> Invite someone
      </button>
      <p className="w-full text-xs text-[var(--text-secondary)]">
        We email them a link that works for 7 days. They sign in with the same email to join.
      </p>
      {error && <p className="w-full text-sm text-[var(--alert-error-text)]">{error}</p>}
      {notice && <p className="w-full text-sm text-[var(--text-primary)]">{notice}</p>}
      {link && (
        <div className="w-full rounded-lg border border-[var(--border)] bg-[var(--bg-secondary)] p-3">
          <p className="mb-2 text-xs text-[var(--text-secondary)]">Email isn&apos;t set up here, so copy this link to the person.</p>
          <div className="flex items-center gap-2">
            <input readOnly value={link} aria-label="Invite link" onFocus={(e) => e.currentTarget.select()}
              className="min-w-0 flex-1 rounded-lg border border-[var(--border)] bg-[var(--bg-primary)] px-3 py-2 font-mono text-xs text-[var(--text-primary)]" />
            <button type="button" onClick={copy}
              className="inline-flex shrink-0 items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3 py-2 text-xs font-medium text-white hover:bg-[var(--accent-hover)]">
              {copied ? <><CheckCircle weight="fill" size={14} /> Copied</> : <><Copy size={14} /> Copy</>}
            </button>
          </div>
        </div>
      )}
    </form>
  );
}
