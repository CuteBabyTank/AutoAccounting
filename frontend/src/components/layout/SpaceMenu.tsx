"use client";

import { useCallback, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import Link from "next/link";
import { ChartBar, Check, CreditCard, Plus, SignOut, X } from "@phosphor-icons/react";
import api from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { apiErrorMessage } from "@/lib/accounting-format";
import { pickFallback, spaceLabel, spacesApi } from "@/lib/spaces";
import { roleLabel } from "@/lib/roles";
import { confirmDialog } from "@/components/ui/Dialogs";
import UsageMeter from "@/components/plans/UsageMeter";
import { plansApi, PLANS_PATH } from "@/lib/plans-api";
import type { Space } from "@/types";
import type { UsageReport } from "@/types/plans";

/** The account menu: which space you are working in, a way to move between them, leave one, start your own, sign out. */
export default function SpaceMenu({ onClose }: { onClose: () => void }) {
  const { user, switchSpace, enterSpace, logout } = useAuth();
  const [spaces, setSpaces] = useState<Space[] | null>(null);
  const [selfServe, setSelfServe] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [usage, setUsage] = useState<UsageReport | null>(null);
  // A platform-admin space has no plan: no meter, no Usage / Plans.
  const billed = !!user && user.role !== "admin";

  const load = useCallback(async () => {
    try {
      setSpaces(await spacesApi.list());
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't load your spaces"));
    }
  }, []);

  useEffect(() => {
    load();
    if (billed) plansApi.usage().then(setUsage).catch(() => undefined);
    api
      .get<{ self_serve_spaces?: boolean }>("/auth/config")
      .then((res) => setSelfServe(!!res.data.self_serve_spaces))
      .catch(() => undefined);
  }, [load, billed]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const current = spaces?.find((s) => s.current);
  const hasOwn = !!spaces?.some((s) => s.kind === "own");

  async function run(action: () => Promise<void>, fallback: string) {
    setError("");
    setBusy(true);
    try {
      await action();
    } catch (e) {
      setError(apiErrorMessage(e, fallback));
      setBusy(false);
    }
  }

  const choose = (space: Space) => {
    if (space.current || busy) return;
    void run(() => switchSpace(space.firm_id), "Couldn't switch spaces");
  };

  const leave = (space: Space) =>
    run(async () => {
      const ok = await confirmDialog({
        title: `Leave ${space.name}?`,
        message: "You will lose access to its documents and clients. They can invite you again.",
        confirmLabel: "Leave this space",
        danger: true,
      });
      if (!ok) {
        setBusy(false);
        return;
      }
      await spacesApi.leave(space.firm_id);
      const rest = await spacesApi.list();
      if (!space.current) {
        setSpaces(rest);
        setBusy(false);
        return;
      }
      const next = pickFallback(rest);
      if (next) await switchSpace(next.firm_id);
      else logout();
    }, "Couldn't leave this space");

  const startOwn = () =>
    run(async () => {
      const res = await spacesApi.startOwn();
      enterSpace(res.token);
    }, "Couldn't start your space");

  return createPortal(
    <div
      className="lp-skin overlay-enter fixed inset-0 z-50 flex items-end sm:items-center justify-center bg-black/40 p-4"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Your spaces"
        onClick={(e) => e.stopPropagation()}
        className="modal-enter w-full max-w-sm rounded-xl border border-[var(--border)] bg-[var(--bg-secondary)] p-5 shadow-xl"
      >
        <div className="mb-4 flex items-start justify-between gap-3">
          <div className="min-w-0">
            <p className="text-xs text-[var(--text-secondary)]">You are working in</p>
            <h3 className="truncate text-lg font-semibold text-[var(--text-primary)]">{current?.name ?? "..."}</h3>
            {current && (
              <p className="text-xs text-[var(--text-secondary)]">
                {spaceLabel(current)} · {roleLabel(current.role)}
              </p>
            )}
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="rounded-lg p-1 text-[var(--text-secondary)] hover:bg-[var(--bg-primary)]"
          >
            <X size={18} />
          </button>
        </div>

        {usage?.me && (
          <div className="mb-4 rounded-lg border border-[var(--border)] bg-[var(--bg-primary)] px-3 py-2.5">
            <UsageMeter pages={usage.me.pages} casper={usage.me.casper} pool={usage.pool} compact />
          </div>
        )}

        {spaces && spaces.length > 0 && (
          <ul className="mb-3 space-y-1" aria-label="Spaces">
            {spaces.map((space) => (
              <li key={space.firm_id} className="flex items-center gap-1">
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => choose(space)}
                  aria-current={space.current ? "true" : undefined}
                  className={`flex min-w-0 flex-1 items-center gap-2 rounded-lg px-3 py-2 text-left text-sm hover:bg-[var(--bg-primary)] disabled:opacity-60 ${
                    space.current ? "bg-[var(--bg-primary)]" : ""
                  }`}
                >
                  <span className="min-w-0 flex-1">
                    <span className="block truncate font-medium text-[var(--text-primary)]">{space.name}</span>
                    <span className="block text-xs text-[var(--text-secondary)]">
                      {spaceLabel(space)} · {roleLabel(space.role)}
                    </span>
                  </span>
                  {space.current && <Check size={16} weight="bold" className="shrink-0 text-[var(--accent)]" aria-label="Current space" />}
                </button>
                {space.kind === "member" && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => leave(space)}
                    className="shrink-0 rounded-lg px-2 py-1 text-xs text-[var(--error)] hover:underline disabled:opacity-60"
                  >
                    Leave this space
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
        {spaces && spaces.length === 0 && (
          <p className="mb-3 text-sm text-[var(--text-secondary)]">You are not in a space yet.</p>
        )}

        {error && (
          <div className="mb-3 rounded-lg border border-[var(--alert-error-border)] bg-[var(--alert-error-bg)] px-3 py-2 text-sm text-[var(--alert-error-text)]">
            {error}
          </div>
        )}

        <div className="flex flex-col gap-1 border-t border-[var(--border)] pt-3">
          {selfServe && spaces && !hasOwn && (
            <button
              type="button"
              disabled={busy}
              onClick={startOwn}
              className="flex items-center gap-2 rounded-lg px-3 py-2 text-sm text-[var(--text-primary)] hover:bg-[var(--bg-primary)] disabled:opacity-60"
            >
              <Plus size={16} /> Start your own space
            </button>
          )}
          {billed && (
            <>
              <Link
                href="/usage"
                onClick={onClose}
                className="flex items-center gap-2 rounded-lg px-3 py-2 text-sm text-[var(--text-primary)] hover:bg-[var(--bg-primary)]"
              >
                <ChartBar size={16} /> Usage
              </Link>
              <Link
                href={PLANS_PATH}
                onClick={onClose}
                className="flex items-center gap-2 rounded-lg px-3 py-2 text-sm text-[var(--text-primary)] hover:bg-[var(--bg-primary)]"
              >
                <CreditCard size={16} /> Plans
              </Link>
            </>
          )}
          <button
            type="button"
            onClick={() => {
              onClose();
              logout();
            }}
            className="flex items-center gap-2 rounded-lg px-3 py-2 text-sm text-[var(--text-primary)] hover:bg-[var(--bg-primary)]"
          >
            <SignOut size={16} /> Sign out
          </button>
        </div>
      </div>
    </div>,
    document.body,
  );
}
