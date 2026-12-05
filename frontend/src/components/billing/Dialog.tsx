"use client";

import { useEffect, useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { X } from "@phosphor-icons/react";

interface Props {
  title: string;
  subtitle?: string;
  busy?: boolean;
  wide?: boolean;
  onClose: () => void;
  children: ReactNode;
}

/** The modal shell the billing forms share (same look as the email compose dialog). */
export default function Dialog({ title, subtitle, busy = false, wide = false, onClose, children }: Props) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    ref.current?.showModal();
  }, []);
  return createPortal(
    <dialog
      ref={ref}
      aria-label={title}
      onCancel={(e) => {
        e.preventDefault();
        if (!busy) onClose();
      }}
      onClick={(e) => e.target === e.currentTarget && !busy && onClose()}
      className={`lp-skin m-auto w-full ${wide ? "max-w-2xl" : "max-w-lg"} rounded-xl border border-[var(--border)] bg-[var(--bg-secondary)] p-6 text-[var(--text-primary)] shadow-xl backdrop:bg-black/40`}
    >
      <div className="mb-1 flex items-center justify-between">
        <h3 className="text-lg font-semibold">{title}</h3>
        <button type="button" onClick={onClose} disabled={busy} aria-label="Close" className="-mr-1.5 rounded-lg p-1.5 text-[var(--text-secondary)] hover:bg-[var(--bg-primary)]">
          <X size={18} />
        </button>
      </div>
      {subtitle && <p className="mb-3 text-sm text-[var(--text-secondary)]">{subtitle}</p>}
      {children}
    </dialog>,
    document.body,
  );
}

export const LABEL = "mb-1 block text-[11px] font-medium text-[var(--text-secondary)]";
