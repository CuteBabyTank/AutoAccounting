"use client";

import { useEffect, useMemo, useState } from "react";
import {
  Clock,
  EnvelopeSimple,
  Copy,
  CheckCircle,
  PaperPlaneTilt,
  Buildings,
  SignOut,
  ChatCircleDots,
} from "@phosphor-icons/react";
import { useAuth } from "@/lib/auth";
import { HOMEPAGE, roleLabel } from "@/lib/roles";
import { apiErrorMessage } from "@/lib/accounting-format";
import { spacesApi } from "@/lib/spaces";
import api from "@/lib/api";
import { plansApi } from "@/lib/plans-api";
import type { MyInvite } from "@/types";
import AppFlow from "@/components/layout/AppFlow";
import LogoMark from "@/components/layout/LogoMark";

const CONTACT_EMAIL = "matthewfrasersim@gmail.com";

export default function PendingPage() {
  const { user, logout, enterSpace } = useAuth();
  const [copied, setCopied] = useState(false);
  const [invites, setInvites] = useState<MyInvite[] | null>(null);
  const [pausedIn, setPausedIn] = useState<string[]>([]);
  const [joining, setJoining] = useState("");
  const [joinError, setJoinError] = useState("");
  const [selfServe, setSelfServe] = useState(false);
  const [starting, setStarting] = useState(false);
  const [trialError, setTrialError] = useState("");

  useEffect(() => {
    api
      .get<{ self_serve_spaces?: boolean }>("/auth/config")
      .then((res) => setSelfServe(!!res.data.self_serve_spaces))
      .catch(() => undefined);
    spacesApi.mine().then(setInvites).catch(() => setInvites([]));
    spacesApi.paused().then(setPausedIn).catch(() => setPausedIn([]));
  }, []);

  const join = async (invite: MyInvite) => {
    setJoinError("");
    setJoining(invite.id);
    try {
      const res = await spacesApi.acceptMine(invite.id);
      enterSpace(res.token);
    } catch (e) {
      setJoinError(apiErrorMessage(e, "Couldn't join. Try again."));
      setJoining("");
    }
  };

  const startTrial = async () => {
    setTrialError("");
    setStarting(true);
    try {
      const res = await plansApi.trial();
      enterSpace(res.token);
    } catch (e) {
      setTrialError(apiErrorMessage(e, "Couldn't start your trial. Try again."));
      setStarting(false);
    }
  };

  const copyEmail = async () => {
    if (!user?.email) return;
    try {
      await navigator.clipboard.writeText(user.email);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch { /* ignore */ }
  };

  const gmailHref = useMemo(() => {
    const subject = "Setting up our firm on AutoAccounting";
    const body = [
      "Drop your details and we’ll reach out to get you set up.",
      "",
      "Full Name*:",
      "Viber Number*:",
      "Company / Organization:",
      "Anything else we should know?:",
    ].join("\n");
    const params = new URLSearchParams({
      view: "cm",
      fs: "1",
      to: CONTACT_EMAIL,
      su: subject,
      body,
    });
    return `https://mail.google.com/mail/?${params.toString().replace(/\+/g, "%20")}`;
  }, []);

  return (
    <div className="lp min-h-screen w-full relative">
      <AppFlow />

      {/* Top bar */}
      <div className="relative flex items-center justify-between px-6 py-5 max-w-6xl mx-auto">
        <a href={HOMEPAGE} className="flex items-center gap-2 text-[var(--text-primary)] font-semibold tracking-tight hover:opacity-80 transition-opacity">
          <LogoMark width={34} height={24} />
          AutoAccounting
        </a>
        <button
          onClick={logout}
          className="flex items-center gap-1.5 text-sm text-[var(--text-secondary)] hover:text-[var(--text-primary)] transition-colors"
        >
          <SignOut size={16} /> Sign out
        </button>
      </div>

      {/* Hero card */}
      <div className="relative max-w-3xl mx-auto px-6 pt-6 pb-16">
        <div className="bg-[var(--bg-secondary)] rounded-3xl border border-[var(--border)] shadow-xl shadow-black/5 overflow-hidden">
          {/* Status header */}
          <div className="px-8 pt-10 pb-8 text-center border-b border-[var(--border)] bg-gradient-to-b from-[var(--accent-subtle)] to-transparent">
            <div className="inline-flex items-center justify-center w-16 h-16 rounded-2xl bg-[var(--accent)] text-white mb-4 shadow-lg shadow-[var(--accent)]/30">
              <Clock weight="bold" size={32} />
            </div>
            <h1 className="text-3xl font-bold text-[var(--text-primary)] tracking-tight">
              Account pending verification
            </h1>
            <p className="mt-3 text-[var(--text-secondary)] text-base max-w-md mx-auto">
              You&apos;re signed in, but your account isn&apos;t linked to an accounting firm yet. Pick the path that fits.
            </p>
          </div>

          {/* Path 1: already on a team */}
          <div className="px-8 py-7 border-b border-[var(--border)]">
            <div className="flex items-start gap-4">
              <div className="shrink-0 w-10 h-10 rounded-xl bg-[var(--badge-blue-bg)] text-[var(--badge-blue-text)] flex items-center justify-center">
                <Buildings weight="bold" size={20} />
              </div>
              <div className="flex-1 min-w-0">
                <h2 className="text-lg font-semibold text-[var(--text-primary)]">
                  {invites && invites.length > 0 ? "You have been invited" : "Already part of a firm?"}
                </h2>
                {invites && invites.length > 0 ? (
                  <ul className="mt-3 space-y-2">
                    {invites.map((invite) => (
                      <li key={invite.id} className="flex items-center gap-3 rounded-xl border border-[var(--border)] bg-[var(--bg-primary)] px-4 py-3">
                        <div className="min-w-0 flex-1">
                          <p className="truncate text-sm font-medium text-[var(--text-primary)]">{invite.firm_name}</p>
                          <p className="text-xs text-[var(--text-secondary)]">As {roleLabel(invite.role).toLowerCase()}</p>
                        </div>
                        <button
                          type="button"
                          disabled={!!joining}
                          onClick={() => join(invite)}
                          className="shrink-0 rounded-lg bg-[var(--accent)] px-3 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-60"
                        >
                          {joining === invite.id ? "Joining..." : "Join"}
                        </button>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <>
                    <p className="mt-1 text-sm text-[var(--text-secondary)]">
                      Ask your firm&apos;s owner or a manager to invite you from their Team page. They&apos;ll need the email below.
                    </p>
                    <div className="mt-4 flex items-center gap-2 bg-[var(--bg-primary)] rounded-xl border border-[var(--border)] px-4 py-3">
                      <EnvelopeSimple size={18} className="text-[var(--text-secondary)] shrink-0" />
                      <span className="text-[var(--text-primary)] font-mono text-sm truncate flex-1">
                        {user?.email ?? "your Google account"}
                      </span>
                      <button
                        onClick={copyEmail}
                        className="flex items-center gap-1.5 text-xs font-medium px-3 py-1.5 rounded-lg bg-[var(--accent)] text-white hover:bg-[var(--accent-hover)] transition-colors"
                      >
                        {copied ? (
                          <>
                            <CheckCircle weight="fill" size={14} /> Copied
                          </>
                        ) : (
                          <>
                            <Copy size={14} /> Copy
                          </>
                        )}
                      </button>
                    </div>
                  </>
                )}
                {pausedIn.map((firm) => (
                  <p key={firm} className="mt-3 text-sm text-[var(--text-primary)]">
                    Your access to {firm} is turned off. Ask your firm owner to turn it back on.
                  </p>
                ))}
                {joinError && <p className="mt-2 text-sm text-[var(--alert-error-text)]">{joinError}</p>}
              </div>
            </div>
          </div>

          {/* Path 2: not on a team */}
          <div className="px-8 py-7">
            <div className="flex items-start gap-4">
              <div className="shrink-0 w-10 h-10 rounded-xl bg-[var(--accent-subtle)] text-[var(--accent)] flex items-center justify-center">
                <ChatCircleDots weight="bold" size={20} />
              </div>
              <div className="flex-1 min-w-0">
                <h2 className="text-lg font-semibold text-[var(--text-primary)]">
                  Setting up a new firm?
                </h2>
                <p className="mt-1 text-sm text-[var(--text-secondary)]">
                  {selfServe ? "Try it free for 30 days, or drop your details and we\u2019ll set your firm up." : <>Drop your details and we&apos;ll set your firm up.</>}
                </p>
                {selfServe && (
                  <button
                    type="button"
                    disabled={starting}
                    onClick={startTrial}
                    className="mt-4 mr-2 inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-[var(--accent)] text-white text-sm font-medium hover:bg-[var(--accent-hover)] transition-colors shadow-md shadow-[var(--accent)]/20 disabled:opacity-60"
                  >
                    {starting ? "Starting..." : "Start your free trial"}
                  </button>
                )}
                <a
                  href={gmailHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="mt-4 inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-[var(--accent)] text-white text-sm font-medium hover:bg-[var(--accent-hover)] transition-colors shadow-md shadow-[var(--accent)]/20"
                >
                  <PaperPlaneTilt size={16} weight="fill" /> Contact us
                </a>
                <p className="mt-3 text-[11px] text-[var(--text-tertiary)]">
                  Opens a Gmail compose window addressed to our support team.
                </p>
                {trialError && <p role="alert" className="mt-2 text-sm text-[var(--alert-error-text)]">{trialError}</p>}
              </div>
            </div>
          </div>
        </div>

        <p className="mt-6 text-center text-xs text-[var(--text-tertiary)]">
          Just got an invite? It shows up above. If it doesn&apos;t, check that you signed in with the email it was sent to.
        </p>

        <div className="mt-4 flex items-center justify-center gap-4 text-xs text-[var(--text-tertiary)]">
          <a href={`mailto:${CONTACT_EMAIL}`} className="hover:text-[var(--text-primary)] transition-colors">Support</a>
        </div>
      </div>
    </div>
  );
}
