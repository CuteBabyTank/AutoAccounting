"use client";

import { useEffect, useState } from "react";
import { Buildings, EnvelopeSimple } from "@phosphor-icons/react";
import { useAuth } from "@/lib/auth";
import { TOKEN_KEY } from "@/lib/api";
import { HOMEPAGE } from "@/lib/roles";
import { apiErrorMessage } from "@/lib/accounting-format";
import { clearPersonalStorage } from "@/lib/personal-storage";
import { PENDING_INVITE_KEY, spacesApi } from "@/lib/spaces";
import AppFlow from "@/components/layout/AppFlow";
import LogoMark from "@/components/layout/LogoMark";
import type { InviteInfo } from "@/types";

const BTN =
  "inline-flex items-center justify-center gap-2 rounded-xl bg-[var(--accent)] px-5 py-2.5 text-sm font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-60 transition-colors";
const LINK_BTN =
  "inline-flex items-center justify-center rounded-xl border border-[var(--border)] px-5 py-2.5 text-sm font-medium text-[var(--text-primary)] hover:bg-[var(--bg-primary)] transition-colors";

/** A problem code from the invite as a plain sentence. */
function problemText(code: string, info: InviteInfo): string {
  const who = info.inviter_name || "the person who invited you";
  switch (code) {
    case "expired":
      return `This invite has expired. Ask ${who} to send a new one.`;
    case "revoked":
      return `This invite was cancelled. Ask ${who} to send a new one.`;
    case "used":
      return "This invite has already been used.";
    case "firm_unavailable":
      return `${info.firm_name} isn't available right now. Try again later.`;
    case "admin":
      return "Platform admins can't join a firm.";
    case "own_firm":
      return "This is your own space.";
    case "unverified":
      return "Confirm your email first, then open the invite again.";
    case "inactive":
      return "Your access to this firm is turned off. Ask the firm owner to turn it back on.";
    default:
      return "This invite can't be used.";
  }
}

export default function InvitePage() {
  const { user, loading, enterSpace } = useAuth();
  const [token, setToken] = useState<string | null>(null);
  const [info, setInfo] = useState<InviteInfo | null>(null);
  const [invalid, setInvalid] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [wrongAccount, setWrongAccount] = useState(false);

  // The link's token (or the one kept while signing in), then what it is for.
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const fromLink = params.get("token");
    const found = fromLink || sessionStorage.getItem(PENDING_INVITE_KEY);
    // The token is a bearer credential: keep it out of the address bar and history. A reload reads it back from
    // sessionStorage, so it stays there while the page is open (cleared on accept and sign-out).
    if (fromLink) {
      sessionStorage.setItem(PENDING_INVITE_KEY, fromLink);
      window.history.replaceState(null, "", "/invite");
    }
    setToken(found);
    if (!found) {
      setInvalid("This invite link isn't valid.");
      return;
    }
    spacesApi
      .invite(found)
      .then(setInfo)
      .catch((e) => setInvalid(apiErrorMessage(e, "This invite link isn't valid.")));
  }, []);

  // Signed out: keep the token so signing in returns here.
  useEffect(() => {
    if (!loading && !user && token) sessionStorage.setItem(PENDING_INVITE_KEY, token);
  }, [loading, user, token]);

  async function accept() {
    if (!token) return;
    setError("");
    setBusy(true);
    try {
      const res = await spacesApi.acceptInvite(token);
      enterSpace(res.token);
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: { code?: string } } } }).response?.data?.detail;
      setWrongAccount(detail?.code === "wrong_account");
      setError(apiErrorMessage(e, "Couldn't join. Try again."));
      setBusy(false);
    }
  }

  /** Sign out of this account without losing the invite, then sign in with the right one. */
  function useAnotherAccount() {
    if (!token) return;
    sessionStorage.removeItem(TOKEN_KEY);
    clearPersonalStorage();
    sessionStorage.setItem(PENDING_INVITE_KEY, token);
    window.location.assign("/login");
  }

  const problem = info?.problem ?? null;

  return (
    <div className="lp min-h-screen w-full relative">
      <AppFlow />
      <div className="relative flex items-center justify-between px-6 py-5 max-w-6xl mx-auto">
        <a href={HOMEPAGE} className="flex items-center gap-2 text-[var(--text-primary)] font-semibold tracking-tight hover:opacity-80 transition-opacity">
          <LogoMark width={34} height={24} />
          AutoAccounting
        </a>
      </div>

      <div className="relative max-w-lg mx-auto px-6 pt-6 pb-16">
        <div className="bg-[var(--bg-secondary)] rounded-3xl border border-[var(--border)] shadow-xl shadow-black/5 p-8 text-center">
          {invalid ? (
            <>
              <h1 className="text-2xl font-bold text-[var(--text-primary)] tracking-tight">Invite not found</h1>
              <p className="mt-3 text-sm text-[var(--text-secondary)]">{invalid}</p>
              <a href={HOMEPAGE} className={`${LINK_BTN} mt-6`}>Go to the homepage</a>
            </>
          ) : !info || loading ? (
            <p className="text-sm text-[var(--text-secondary)]">Loading your invite...</p>
          ) : (
            <>
              <div className="inline-flex items-center justify-center w-14 h-14 rounded-2xl bg-[var(--accent-subtle)] text-[var(--accent)] mb-4">
                <Buildings weight="bold" size={28} />
              </div>
              <h1 className="text-2xl font-bold text-[var(--text-primary)] tracking-tight">
                Join {info.firm_name}
              </h1>
              <p className="mt-3 text-sm text-[var(--text-secondary)]">
                {info.inviter_name} invited you to join {info.firm_name} as {info.role === "employee" ? "an employee" : "a manager"}.
              </p>
              <p className="mt-4 inline-flex items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg-primary)] px-4 py-2 font-mono text-sm text-[var(--text-primary)]">
                <EnvelopeSimple size={16} className="shrink-0 text-[var(--text-secondary)]" />
                {info.email_masked}
              </p>

              {problem ? (
                <p className="mt-6 text-sm text-[var(--text-primary)]">{problemText(problem, info)}</p>
              ) : user ? (
                <div className="mt-6">
                  <p className="mb-3 text-xs text-[var(--text-secondary)]">Signed in as {user.email}</p>
                  <button type="button" onClick={accept} disabled={busy} className={BTN}>
                    {busy ? "Joining..." : `Join ${info.firm_name}`}
                  </button>
                </div>
              ) : (
                <div className="mt-6 flex flex-col items-center gap-3">
                  <a href="/login" className={BTN}>
                    Sign in or create an account with {info.email_masked}
                  </a>
                  <p className="text-xs text-[var(--text-secondary)]">Use the email this invite was sent to.</p>
                </div>
              )}

              {error && (
                <div className="mt-4 rounded-lg border border-[var(--alert-error-border)] bg-[var(--alert-error-bg)] px-4 py-2 text-sm text-[var(--alert-error-text)]">
                  {error}
                </div>
              )}
              {user && wrongAccount && (
                <button type="button" onClick={useAnotherAccount} className="mt-4 text-sm text-[var(--accent)] hover:underline">
                  Sign in with another account
                </button>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
