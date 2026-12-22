"use client";

import { useCallback, useEffect, useState } from "react";
import { ShieldCheck } from "@phosphor-icons/react";
import InviteForm from "@/components/team/InviteForm";
import PendingInvites from "@/components/team/PendingInvites";
import AccessPanel from "@/components/team/AccessPanel";
import SeatPicker from "@/components/team/SeatPicker";
import { plansApi } from "@/lib/plans-api";
import type { BillingStatus, SeatLevel } from "@/types/plans";
import { useAuth } from "@/lib/auth";
import Hint from "@/components/guide/Hint";
import ChecklistTemplates from "@/components/work/ChecklistTemplates";
import FirmSettingsCard from "@/components/work/FirmSettingsCard";
import AuditLogPanel from "@/components/accounting/AuditLogPanel";
import { useFeatures } from "@/lib/features";
import { GuideButton } from "@/components/guide/GuideTour";
import PageGuide from "@/components/guide/PageGuide";
import { TEAM_TOUR } from "@/components/guide/tours";
import { TEAM_SPOTS } from "@/components/guide/tours/spots";
import { useGuide } from "@/lib/guides";
import { teamApi } from "@/lib/api";
import { apiErrorMessage, formatPeso } from "@/lib/accounting-format";
import { roleLabel } from "@/lib/roles";
import type { FirmUsage, Invite, Member } from "@/types";
import { confirmDialog } from "@/components/ui/Dialogs";

const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];

export default function TeamPage() {
  const { user } = useAuth();
  const isOwner = user?.role === "enterprise" || user?.role === "admin";
  const [members, setMembers] = useState<Member[]>([]);
  const [usage, setUsage] = useState<FirmUsage | null>(null);
  const [invites, setInvites] = useState<Invite[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [showAudit, setShowAudit] = useState(false);
  const [accessFor, setAccessFor] = useState<Member | null>(null);
  const [plan, setPlan] = useState<BillingStatus | null>(null);
  const [ownSeat, setOwnSeat] = useState<SeatLevel | null>(null);
  const { on } = useFeatures();
  const guide = useGuide("team");

  const load = useCallback(async () => {
    try {
      const [m, u, i] = await Promise.all([teamApi.members(), teamApi.usage(), teamApi.invites()]);
      setMembers(m);
      setUsage(u);
      setInvites(i);
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't load your team"));
    }
    if (user?.role !== "enterprise") return;
    // The owner on a Company plan picks each person's seat (their own included, read from the seat list).
    try {
      const status = await plansApi.status();
      setPlan(status);
      if (status.plan_key === "company" && status.status !== "custom") {
        const seats = (await plansApi.usage()).seats ?? [];
        setOwnSeat((seats.find((s) => s.user_id === user.id)?.level as SeatLevel | undefined) ?? "pro");
      }
    } catch {
      /* no seat pickers without the plan */
    }
  }, [user?.role, user?.id]);

  useEffect(() => {
    load();
  }, [load]);

  async function run(action: () => Promise<unknown>, fallback: string) {
    setError("");
    setBusy(true);
    try {
      await action();
      await load();
    } catch (e) {
      setError(apiErrorMessage(e, fallback));
    } finally {
      setBusy(false);
    }
  }

  // Managers can't act on other managers; only the owner promotes/demotes.
  const canEdit = (m: Member) => isOwner || m.role === "employee";
  // Seat levels: the space's owner, on a Company plan that has both kinds (a firm normally has one kind of seat).
  const picksSeats =
    user?.role === "enterprise" && plan?.plan_key === "company" && plan.status !== "custom" && (plan.seats.pro ?? 0) > 0 && (plan.seats.max ?? 0) > 0;

  return (
    <div className="lp relative min-h-screen">
      <div className="p-4 sm:p-8 max-w-5xl page-enter">
        <div className="mb-6 flex flex-wrap items-center gap-3">
          <div className="mr-auto">
            <h1 className="text-2xl font-bold text-[var(--text-primary)]">Team</h1>
            <p className="mt-1 text-sm text-[var(--text-secondary)]">
              {usage?.organization_name ? `${usage.organization_name} · ` : ""}People who can work on your firm&apos;s clients.
            </p>
          </div>
          <GuideButton open={guide.open} onClick={guide.toggle} />
        </div>

        <PageGuide open={guide.open} onClose={guide.dismiss} label="Team" spots={TEAM_SPOTS} slides={TEAM_TOUR} />
        <FirmSettingsCard />
        <ChecklistTemplates />
        {on("audit") && <div className="mb-6">
          <button className="mb-3 text-sm text-[var(--accent)]" onClick={() => setShowAudit((show) => !show)}>{showAudit ? "Hide firm audit log" : "Firm audit log"}</button>
          {showAudit && <AuditLogPanel companyName="All firm activity" />}
        </div>}

        {usage && (
          <div data-tour="usage" className="mb-6 grid gap-3 sm:grid-cols-2">
            <div className="rounded-xl border border-[var(--border)] bg-[var(--bg-secondary)] p-4">
              <p className="flex items-center gap-1 text-xs text-[var(--text-secondary)]">
                Pages extracted in {MONTHS[usage.month - 1]}
                <Hint align="right">Every page our AI reads counts once, across everyone in your firm. Duplicates you drop again aren&apos;t counted.</Hint>
              </p>
              <p className="mt-1 text-2xl font-semibold text-[var(--text-primary)]">{usage.pages_used.toLocaleString()}</p>
            </div>
            <div className="rounded-xl border border-[var(--border)] bg-[var(--bg-secondary)] p-4">
              <p className="flex items-center gap-1 text-xs text-[var(--text-secondary)]">
                Prepaid budget
                <Hint align="right">
                  {usage.billing_enabled
                    ? "Each extracted page is paid from this balance. Uploads pause at ₱0 until it's topped up."
                    : "Uploads are free right now, so there's no budget to watch."}
                </Hint>
              </p>
              <p className="mt-1 text-2xl font-semibold text-[var(--text-primary)]">
                {usage.billing_enabled ? `₱${formatPeso(usage.budget)}` : "Not billed"}
              </p>
            </div>
          </div>
        )}

        <InviteForm isOwner={isOwner} onInvited={load} />
        <PendingInvites invites={invites} onChanged={load} />

        {error && (
          <div className="mb-4 rounded-lg border border-[var(--alert-error-border)] bg-[var(--alert-error-bg)] px-4 py-2 text-sm text-[var(--alert-error-text)]">
            {error}
          </div>
        )}

        {picksSeats && ownSeat && user && (
          <div className="mb-3 flex flex-wrap items-center gap-2 text-sm text-[var(--text-secondary)]">
            <span>Your seat</span>
            <SeatPicker userId={user.id} level={ownSeat} label="you" onChanged={load} />
          </div>
        )}

        <div data-tour="members" className="overflow-x-auto rounded-xl border border-[var(--border)] bg-[var(--bg-secondary)]">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-xs text-[var(--text-secondary)]">
                <th className="px-4 py-3 font-medium">Member</th>
                <th className="px-4 py-3 font-medium">
                  Role <Hint>Employees upload and review documents. Managers can also set up clients and invite or deactivate staff. Deactivated members keep their account but can&apos;t sign in.</Hint>
                </th>
                <th className="px-4 py-3 font-medium">Status</th>
                {picksSeats && (
                  <th className="px-4 py-3 font-medium">
                    Seat <Hint>Pro and Max seats come with different monthly pages and Casper use. A full level offers to add a seat.</Hint>
                  </th>
                )}
                <th className="px-4 py-3 font-medium">
                  Access <Hint>Choose which areas each person can use and what Casper may do for them. Anything turned off disappears from their screens. The firm owner always has full access.</Hint>
                </th>
                <th className="px-4 py-3" />
              </tr>
            </thead>
            <tbody>
              {members.map((m) => (
                <tr key={m.id} className="border-t border-[var(--border)] text-[var(--text-primary)]">
                  <td className="px-4 py-3">
                    <div className="font-medium">{m.nickname || m.email}</div>
                    {m.nickname && <div className="text-xs text-[var(--text-secondary)]">{m.email}</div>}
                  </td>
                  <td className="px-4 py-3">{roleLabel(m.role)}</td>
                  <td className="px-4 py-3">{m.is_active ? "Active" : "Deactivated"}</td>
                  {picksSeats && (
                    <td className="px-4 py-3">
                      <SeatPicker userId={m.id} level={m.seat_level ?? "pro"} label={m.nickname || m.email} onChanged={load} />
                    </td>
                  )}
                  <td className="px-4 py-3">
                    {m.can_edit_access ? (
                      <button
                        type="button"
                        onClick={() => setAccessFor(m)}
                        className="group inline-flex items-center gap-1.5 rounded-full border border-[var(--border)] px-2.5 py-1 text-xs text-[var(--text-primary)] hover:border-[var(--accent)]"
                        title="Change what they can use"
                      >
                        <ShieldCheck size={13} className="text-[var(--accent)]" />
                        {m.access_summary || "Full access"}
                        <span className="text-[var(--accent)] group-hover:underline">Change</span>
                      </button>
                    ) : (
                      <span className="text-xs text-[var(--text-secondary)]">{m.access_summary || "Full access"}</span>
                    )}
                  </td>
                  <td className="px-4 py-3">
                    {canEdit(m) && (
                      <div className="flex flex-wrap justify-end gap-3 text-xs">
                        {isOwner && m.role === "employee" && (
                          <button disabled={busy} onClick={() => run(() => teamApi.promote(m.id), "Couldn't promote")} className="text-[var(--accent)] hover:underline">
                            Make manager
                          </button>
                        )}
                        {isOwner && m.role === "manager" && (
                          <button disabled={busy} onClick={async () => { if (await confirmDialog({ title: `Make ${m.email} an employee?`, message: "Their manager permissions will be removed.", confirmLabel: "Make employee" })) run(() => teamApi.demote(m.id), "Couldn't demote"); }} className="text-[var(--accent)] hover:underline">
                            Make employee
                          </button>
                        )}
                        <button disabled={busy} onClick={async () => { if (!m.is_active || await confirmDialog({ title: `Deactivate ${m.email}?`, message: "Their account and records stay, but they cannot sign in.", confirmLabel: "Deactivate", danger: true })) run(() => teamApi.setActive(m.id, !m.is_active), "Couldn't update"); }} className="text-[var(--accent)] hover:underline">
                          {m.is_active ? "Deactivate" : "Reactivate"}
                        </button>
                        <button
                          disabled={busy}
                          onClick={async () => {
                            if (await confirmDialog({ title: `Remove ${m.email} from the firm?`, message: "Their account stays and can be re-added.", confirmLabel: "Remove", danger: true })) {
                              run(() => teamApi.remove(m.id), "Couldn't remove");
                            }
                          }}
                          className="text-[var(--error)] hover:underline"
                        >
                          Remove
                        </button>
                      </div>
                    )}
                  </td>
                </tr>
              ))}
              {members.length === 0 && (
                <tr>
                  <td colSpan={picksSeats ? 6 : 5} className="px-4 py-8 text-center text-sm text-[var(--text-secondary)]">
                    Just you so far. Invite a colleague by email above.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
      {accessFor && (
        <AccessPanel
          member={accessFor}
          onClose={() => setAccessFor(null)}
          onSaved={(saved) => setMembers((list) => list.map((x) => (x.id === saved.id ? saved : x)))}
        />
      )}
    </div>
  );
}
