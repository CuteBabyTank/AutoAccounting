"use client";

import { useEffect, useState, type ReactNode } from "react";
import ComposeDialog, { type MailPreset } from "@/components/mail/ComposeDialog";
import { useFeatures } from "@/lib/features";
import { firmSettings } from "@/lib/work-api";
import type { MailRef } from "@/types/mail";

interface Props {
  company: { id: string; registered_name: string };
  children: ReactNode;
  className?: string;
  preset?: MailPreset;
  refs?: MailRef[];
  documentLabel?: string;
  missing?: string[];
  /** Runs before the dialog opens; return false to stay put (e.g. a save failed). */
  beforeOpen?: () => Promise<boolean> | boolean;
}

/** Opens the compose dialog. Hidden while email is switched off; disabled until the firm has an address. */
export default function EmailClientButton({ company, children, className, preset, refs, documentLabel, missing, beforeOpen }: Props) {
  const { on } = useFeatures();
  const [open, setOpen] = useState(false);
  const [sent, setSent] = useState(false);
  // undefined = not loaded yet (or couldn't load: the server still refuses what's off).
  const [address, setAddress] = useState<string | null | undefined>(undefined);
  const mailOn = on("mail");

  useEffect(() => {
    if (!mailOn) return;
    let cancelled = false;
    firmSettings()
      .then((s) => !cancelled && setAddress(s.mail_address))
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [mailOn]);

  if (!mailOn) return null;
  const notSetUp = address === null;
  return (
    <>
      <button
        type="button"
        className={className}
        disabled={notSetUp}
        title={notSetUp ? "Email isn't set up yet." : undefined}
        onClick={async () => {
          if (beforeOpen && !(await beforeOpen())) return;
          setSent(false);
          setOpen(true);
        }}
      >
        {children}
      </button>
      {sent && <span role="status" className="text-xs text-[var(--text-secondary)]">Email sent.</span>}
      {open && (
        <ComposeDialog
          company={company}
          preset={preset}
          refs={refs}
          documentLabel={documentLabel}
          missing={missing}
          onClose={() => setOpen(false)}
          onSent={() => setSent(true)}
        />
      )}
    </>
  );
}
