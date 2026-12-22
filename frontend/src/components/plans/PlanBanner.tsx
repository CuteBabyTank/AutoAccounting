"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { usePathname } from "next/navigation";
import { useAuth } from "@/lib/auth";
import { daysLeft, manilaDate, ownsSpace, pendingChangeAt, PLAN_STATUS_EVENT, plansApi, PLANS_PATH } from "@/lib/plans-api";
import type { BillingStatus } from "@/types/plans";

export const LAPSED_BANNER = "This space's plan has ended. Reading documents and Casper are paused.";

export interface Banner {
  text: string;
  tone: "error" | "info";
  /** The "Choose a plan" link (owner only) and what joins it to the text. */
  link?: { sep: string; label: string };
}

/** What the banner says for this status and person, or null for none:
 * owner on trial "Trial: 12 days left · Choose a plan"; lapsed (everyone) the lapsed line, + "Choose a plan" for the
 * owner; owner still on Custom with a notice ahead "Your plan changes on Jan 4, 2027: choose a plan". */
export function bannerFor(status: BillingStatus, owner: boolean, now: number = Date.now()): Banner | null {
  if (status.state === "lapsed") {
    return { text: LAPSED_BANNER, tone: "error", ...(owner ? { link: { sep: " ", label: "Choose a plan" } } : {}) };
  }
  if (!owner) return null;
  if (status.state === "trial" && status.trial_ends_at) {
    const n = daysLeft(status.trial_ends_at, now);
    return { text: `Trial: ${n} ${n === 1 ? "day" : "days"} left`, tone: "info", link: { sep: " · ", label: "Choose a plan" } };
  }
  const changesAt = pendingChangeAt(status, now);
  if (changesAt) {
    return { text: `Your plan changes on ${manilaDate(changesAt)}`, tone: "info", link: { sep: ": ", label: "choose a plan" } };
  }
  return null;
}

/** The plan banner above every signed-in page. Not in a platform-admin space (never billed). */
export default function PlanBanner() {
  const { user } = useAuth();
  const pathname = usePathname();
  const [status, setStatus] = useState<BillingStatus | null>(null);
  const admin = user?.role === "admin";

  useEffect(() => {
    if (admin || !user || user.role === "unverified") return;
    let live = true;
    plansApi.status().then((s) => live && setStatus(s)).catch(() => undefined);
    return () => {
      live = false;
    };
    // Re-read on each page change, so a new plan shows without a reload.
  }, [admin, user, pathname]);

  useEffect(() => {
    const onStatus = (e: Event) => setStatus((e as CustomEvent<BillingStatus>).detail);
    window.addEventListener(PLAN_STATUS_EVENT, onStatus);
    return () => window.removeEventListener(PLAN_STATUS_EVENT, onStatus);
  }, []);

  if (admin || !status) return null;
  const banner = bannerFor(status, ownsSpace(user));
  if (!banner) return null;
  return (
    <div
      role="status"
      className={`relative z-10 border-b px-4 py-2 text-sm ${
        banner.tone === "error"
          ? "border-[var(--alert-error-border)] bg-[var(--alert-error-bg)] text-[var(--alert-error-text)]"
          : "border-[var(--border)] bg-[var(--accent-subtle)] text-[var(--text-primary)]"
      }`}
    >
      {banner.text}
      {banner.link && (
        <>
          {banner.link.sep}
          <Link href={PLANS_PATH} className="font-medium underline underline-offset-2">
            {banner.link.label}
          </Link>
        </>
      )}
    </div>
  );
}
