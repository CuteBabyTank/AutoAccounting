"use client";

import { useState } from "react";
import { apiErrorMessage } from "@/lib/accounting-format";
import { workApi } from "@/lib/work-api";
import { BTN, BTN_PRIMARY, INPUT } from "@/components/work/ui";
import type { FirmSettings } from "@/types/work";

interface Props {
  settings: FirmSettings;
  /** The owner (enterprise role) may change the handle; everyone else reads it. */
  isOwner: boolean;
  onSaved: (next: FirmSettings) => void;
}

/** The firm's address clients write to. Shown inside the firm settings card. */
export default function MailHandleCard({ settings, isOwner, onSaved }: Props) {
  const [handle, setHandle] = useState(settings.mail_handle ?? "");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);

  if (!settings.mail_address) {
    return <p className="mt-3 text-sm text-[var(--text-secondary)]">Email isn&apos;t set up yet.</p>;
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText(settings.mail_address ?? "");
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setError("Couldn't copy. Select the address and copy it by hand.");
    }
  }

  async function save() {
    setBusy(true);
    setError("");
    try {
      const next = await workApi.saveSettings({ mail_handle: handle.trim().toLowerCase() });
      setHandle(next.mail_handle ?? "");
      onSaved(next);
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't change the address"));
    } finally {
      setBusy(false);
    }
  }

  const domain = settings.mail_address.slice(settings.mail_address.indexOf("@"));
  return (
    <div className="mt-3 text-sm text-[var(--text-primary)]">
      <div className="flex flex-wrap items-center gap-2">
        <span>Your firm&apos;s email address</span>
        <code className="rounded bg-[var(--bg-primary)] px-2 py-1">{settings.mail_address}</code>
        <button type="button" onClick={copy} className={BTN}>{copied ? "Copied" : "Copy"}</button>
      </div>
      {isOwner && (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <label htmlFor="mail-handle">Change it to</label>
          <input id="mail-handle" className={`${INPUT} w-44`} maxLength={40} value={handle} onChange={(e) => setHandle(e.target.value)} />
          <span className="text-[var(--text-secondary)]">{domain}</span>
          <button type="button" disabled={busy || handle.trim() === "" || handle.trim().toLowerCase() === settings.mail_handle} onClick={save} className={BTN_PRIMARY}>Save</button>
        </div>
      )}
      {error && <p role="alert" className="mt-2 text-sm text-[var(--alert-error-text)]">{error}</p>}
    </div>
  );
}
