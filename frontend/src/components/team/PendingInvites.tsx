"use client";

import { useState } from "react";
import { Copy, CheckCircle } from "@phosphor-icons/react";
import { teamApi } from "@/lib/api";
import { apiErrorMessage } from "@/lib/accounting-format";
import { roleLabel } from "@/lib/roles";
import { confirmDialog } from "@/components/ui/Dialogs";
import type { Invite } from "@/types";

const dateText = (iso: string) =>
  new Date(iso).toLocaleDateString("en-PH", { month: "short", day: "numeric", year: "numeric" });

/** Team page: invites still waiting to be accepted, with Resend and Revoke. */
export default function PendingInvites({ invites, onChanged }: { invites: Invite[]; onChanged: () => void }) {
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [note, setNote] = useState("");
  const [link, setLink] = useState<{ id: string; url: string } | null>(null);
  const [copied, setCopied] = useState(false);

  if (invites.length === 0) return null;

  async function resend(invite: Invite) {
    setError("");
    setNote("");
    setBusy(invite.id);
    try {
      const sent = await teamApi.resendInvite(invite.id);
      setLink(sent.link ? { id: invite.id, url: sent.link } : null);
      setNote(sent.sent === false && !sent.link ? "A new link was made, but the email didn't go out. Try again." : `A new invite was sent to ${invite.email}.`);
      onChanged();
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't resend that invite"));
    } finally {
      setBusy("");
    }
  }

  async function revoke(invite: Invite) {
    if (!(await confirmDialog({
      title: `Revoke the invite to ${invite.email}?`,
      message: "Their link stops working. You can invite them again later.",
      confirmLabel: "Revoke",
      danger: true,
    }))) return;
    setError("");
    setNote("");
    setBusy(invite.id);
    try {
      await teamApi.revokeInvite(invite.id);
      onChanged();
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't revoke that invite"));
    } finally {
      setBusy("");
    }
  }

  async function copy(url: string) {
    try {
      await navigator.clipboard.writeText(url);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      /* the link stays visible */
    }
  }

  return (
    <div data-tour="pending-invites" className="mb-4 overflow-x-auto rounded-xl border border-[var(--border)] bg-[var(--bg-secondary)]">
      <p className="px-4 pt-3 text-sm font-medium text-[var(--text-primary)]">Pending invites</p>
      {(error || note) && (
        <p className={`px-4 pt-1 text-xs ${error ? "text-[var(--alert-error-text)]" : "text-[var(--text-secondary)]"}`}>{error || note}</p>
      )}
      <table className="w-full text-sm">
        <tbody>
          {invites.map((invite) => (
            <tr key={invite.id} className="border-t border-[var(--border)] text-[var(--text-primary)]">
              <td className="px-4 py-3">
                <div className="font-medium">{invite.email}</div>
                <div className="text-xs text-[var(--text-secondary)]">
                  {roleLabel(invite.role)}{invite.invited_by_name ? ` · invited by ${invite.invited_by_name}` : ""} · expires {dateText(invite.expires_at)}
                </div>
                {link?.id === invite.id && (
                  <div className="mt-2 flex items-center gap-2">
                    <input readOnly value={link.url} aria-label="Invite link" onFocus={(e) => e.currentTarget.select()}
                      className="min-w-0 flex-1 rounded-lg border border-[var(--border)] bg-[var(--bg-primary)] px-2 py-1 font-mono text-xs" />
                    <button type="button" onClick={() => copy(link.url)} className="inline-flex items-center gap-1 text-xs text-[var(--accent)] hover:underline">
                      {copied ? <><CheckCircle weight="fill" size={14} /> Copied</> : <><Copy size={14} /> Copy</>}
                    </button>
                  </div>
                )}
              </td>
              <td className="px-4 py-3">
                <div className="flex flex-wrap justify-end gap-3 text-xs">
                  <button disabled={busy === invite.id} onClick={() => resend(invite)} className="text-[var(--accent)] hover:underline disabled:opacity-60">
                    Resend
                  </button>
                  <button disabled={busy === invite.id} onClick={() => revoke(invite)} className="text-[var(--error)] hover:underline disabled:opacity-60">
                    Revoke
                  </button>
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
