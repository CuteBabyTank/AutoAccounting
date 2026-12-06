"use client";

import { useEffect, useState } from "react";
import Dialog, { LABEL } from "@/components/billing/Dialog";
import { peso } from "@/components/billing/format";
import { useFilePreview } from "@/components/accounting/PdfPreview";
import { confirmDialog } from "@/components/ui/Dialogs";
import { BTN, BTN_PRIMARY, Chip, INPUT, shortDate } from "@/components/work/ui";
import { accountingApi } from "@/lib/accounting-api";
import { apiErrorMessage } from "@/lib/accounting-format";
import { billingApi } from "@/lib/billing-api";
import { manilaToday } from "@/lib/billing-dates";
import { useFeatures } from "@/lib/features";
import type { StatementList, StatementRow, StatementStatus } from "@/types/billing";

const PAGE = 25;
const STATUS_LABEL: Record<StatementStatus, string> = {
  draft: "Draft", sent: "Sent", proof_received: "Proof received", paid: "Paid", void: "Void",
};
const TONE: Record<StatementStatus, "gray" | "blue" | "yellow" | "green" | "red"> = {
  draft: "gray", sent: "blue", proof_received: "yellow", paid: "green", void: "gray",
};

interface Props {
  /** Bump to reload after a statement is made elsewhere. */
  refreshKey: number;
  onChanged: () => void;
}

export default function StatementsTab({ refreshKey, onChanged }: Props) {
  const { on } = useFeatures();
  const mailOn = on("mail");
  const [status, setStatus] = useState("");
  const [company, setCompany] = useState("");
  const [offset, setOffset] = useState(0);
  const [data, setData] = useState<StatementList | null>(null);
  const [clients, setClients] = useState<{ id: string; registered_name: string }[]>([]);
  const [error, setError] = useState("");
  const [note, setNote] = useState("");
  const [busyIds, setBusyIds] = useState<Set<string>>(new Set());
  const [confirmBulk, setConfirmBulk] = useState(false);
  const [bulk, setBulk] = useState(false);
  const [paying, setPaying] = useState<StatementRow | null>(null);
  const preview = useFilePreview();

  useEffect(() => {
    accountingApi.listCompanies().then(setClients).catch(() => undefined);
  }, []);

  useEffect(() => {
    let cancelled = false;
    billingApi
      .statements({
        status: (status || undefined) as StatementStatus | "overdue" | undefined,
        company_id: company || undefined, offset, limit: PAGE,
      })
      .then((d) => {
        if (cancelled) return;
        setData(d);
        setError("");
      })
      .catch((e) => !cancelled && setError(apiErrorMessage(e, "Couldn't load the statements")));
    return () => {
      cancelled = true;
    };
  }, [status, company, offset, refreshKey]);

  const reload = onChanged;

  async function run(row: StatementRow, fn: () => Promise<unknown>, fallback: string) {
    setBusyIds((s) => new Set(s).add(row.id));
    setError("");
    setNote("");
    try {
      await fn();
      reload();
    } catch (e) {
      setError(apiErrorMessage(e, fallback));
    } finally {
      setBusyIds((s) => {
        const next = new Set(s);
        next.delete(row.id);
        return next;
      });
    }
  }

  async function sendAll() {
    setConfirmBulk(false);
    setBulk(true);
    setError("");
    setNote("");
    try {
      const r = await billingApi.sendReady();
      setNote(`Sent ${r.sent}${r.failed ? `, ${r.failed} couldn't be sent (see the red notes)` : ""}.`);
      reload();
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't send the statements"));
    } finally {
      setBulk(false);
    }
  }

  async function sendAgain(row: StatementRow) {
    if (!(await confirmDialog({
      title: `Send ${row.number} again?`,
      message: "Its last send stopped part way, so the client may already have it. Check with them first, or they could get it twice.",
      confirmLabel: "Send again",
    }))) return;
    await run(row, () => billingApi.send(row.id, true), "Couldn't send it");
  }

  async function voidRow(row: StatementRow) {
    if (!(await confirmDialog({ title: `Void ${row.number}?`, message: "It keeps its number but can't be sent or paid.", confirmLabel: "Void", danger: true }))) return;
    await run(row, () => billingApi.voidStatement(row.id), "Couldn't void it");
  }

  const rows = data?.statements ?? [];
  const drafts = data?.ready_count ?? 0;
  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <select aria-label="Status" className={INPUT} value={status} onChange={(e) => { setStatus(e.target.value); setOffset(0); }}>
          <option value="">All statuses</option>
          <option value="draft">Draft</option>
          <option value="sent">Sent</option>
          <option value="proof_received">Proof received</option>
          <option value="overdue">Overdue</option>
          <option value="paid">Paid</option>
          <option value="void">Void</option>
        </select>
        <select aria-label="Client" className={INPUT} value={company} onChange={(e) => { setCompany(e.target.value); setOffset(0); }}>
          <option value="">All clients</option>
          {clients.map((c) => <option key={c.id} value={c.id}>{c.registered_name}</option>)}
        </select>
        {!mailOn && <span className="ml-auto text-sm text-[var(--text-secondary)]">Email is switched off.</span>}
        {mailOn && drafts > 0 && (confirmBulk ? (
          <span className="ml-auto flex items-center gap-2 text-sm">
            <span className="text-[var(--text-primary)]">Send {drafts} {drafts === 1 ? "statement" : "statements"} to clients?</span>
            <button type="button" className={BTN_PRIMARY} disabled={bulk} onClick={sendAll}>Send</button>
            <button type="button" className={BTN} disabled={bulk} onClick={() => setConfirmBulk(false)}>Cancel</button>
          </span>
        ) : (
          <button type="button" className={`${BTN_PRIMARY} ml-auto`} disabled={bulk} onClick={() => setConfirmBulk(true)}>
            {bulk ? "Sending…" : `Send all ready (${drafts})`}
          </button>
        ))}
      </div>
      {data && (
        <p className="mb-3 text-sm text-[var(--text-secondary)]">
          Unpaid <span className="aa-amount font-medium text-[var(--text-primary)]">{peso(data.unpaid_total)}</span>
          {Number(data.overdue_total) > 0 && <> · Overdue <span className="aa-amount font-medium text-[var(--badge-red-text)]">{peso(data.overdue_total)}</span></>}
        </p>
      )}
      {error && <p role="alert" className="mb-3 text-sm text-[var(--alert-error-text)]">{error}</p>}
      {note && <p role="status" className="mb-3 text-sm text-[var(--text-secondary)]">{note}</p>}
      {data && rows.length === 0 && <p className="text-sm text-[var(--text-secondary)]">No statements yet. Use New schedule to bill a client every month, or New statement for a one-off.</p>}
      <ul className="divide-y divide-[var(--border)] rounded-lg border border-[var(--border)] bg-[var(--bg-primary)] empty:hidden">
        {rows.map((r) => {
          const busy = busyIds.has(r.id);
          const open = r.status === "sent" || r.status === "proof_received";
          return (
            <li key={r.id} className="px-3 py-2 text-sm">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium text-[var(--text-primary)]">{r.number}</span>
                <span className="text-[var(--text-primary)]">{r.company_name}</span>
                <span className="text-[var(--text-secondary)]">{r.period_label}</span>
                <Chip tone={TONE[r.status]}>{STATUS_LABEL[r.status]}</Chip>
                {r.overdue && <Chip tone="red">Overdue</Chip>}
                <span className="aa-amount ml-auto font-medium text-[var(--text-primary)]">{peso(r.total)}</span>
              </div>
              <div className="mt-1 flex flex-wrap items-center gap-2">
                <span className="text-xs text-[var(--text-secondary)]">
                  Issued {shortDate(r.issue_date)} · Due {shortDate(r.due_date)}{r.paid_at ? ` · Paid ${shortDate(r.paid_at)}` : ""}
                </span>
                <span className="ml-auto flex flex-wrap gap-1.5">
                  <button type="button" className={BTN} disabled={busy} onClick={() => preview.open(`Billing statement ${r.number}`, () => billingApi.pdf(r.id), `${r.number}.pdf`)}>PDF</button>
                  {mailOn && r.status === "draft" && !r.sending && <button type="button" className={BTN_PRIMARY} disabled={busy} onClick={() => run(r, () => billingApi.send(r.id), "Couldn't send it")}>{r.send_error ? "Retry" : "Send"}</button>}
                  {mailOn && r.status === "draft" && r.sending === "unsure" && <button type="button" className={BTN} disabled={busy} onClick={() => sendAgain(r)}>Send again</button>}
                  {open && <button type="button" className={BTN} disabled={busy} onClick={() => setPaying(r)}>Mark paid</button>}
                  {r.has_proof && <button type="button" className={BTN} disabled={busy} onClick={() => preview.open(`Proof of payment for ${r.number}`, () => billingApi.proof(r.id), r.proof_name ?? `${r.number}-proof`)}>View proof</button>}
                  {(r.status === "draft" || r.status === "sent") && <button type="button" className={BTN} disabled={busy} onClick={() => voidRow(r)}>Void</button>}
                </span>
              </div>
              {r.status === "draft" && r.sending === "sending" && <p className="mt-1 text-xs text-[var(--text-secondary)]">Sending…</p>}
              {r.status === "draft" && r.sending === "unsure" && <p className="mt-1 text-xs text-[var(--badge-yellow-text)]">May have been sent. Check with the client before sending it again.</p>}
              {r.status === "draft" && !r.sending && r.send_error && <p className="mt-1 text-xs text-[var(--alert-error-text)]">Not sent: {r.send_error}</p>}
            </li>
          );
        })}
      </ul>
      {data && data.total > PAGE && (
        <div className="mt-3 flex items-center gap-2 text-sm text-[var(--text-secondary)]">
          <button type="button" className={BTN} disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>Newer</button>
          <span>{offset + 1} to {Math.min(offset + PAGE, data.total)} of {data.total}</span>
          <button type="button" className={BTN} disabled={offset + PAGE >= data.total} onClick={() => setOffset(offset + PAGE)}>Older</button>
        </div>
      )}
      {paying && <MarkPaid row={paying} onClose={() => setPaying(null)} onDone={() => { setPaying(null); reload(); }} />}
      {preview.node}
    </div>
  );
}

function MarkPaid({ row, onClose, onDone }: { row: StatementRow; onClose: () => void; onDone: () => void }) {
  const [date, setDate] = useState(manilaToday());
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function save() {
    setBusy(true);
    setError("");
    try {
      await billingApi.markPaid(row.id, date, note.trim());
      onDone();
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't mark it paid"));
      setBusy(false);
    }
  }
  return (
    <Dialog title={`Mark ${row.number} paid`} subtitle={`${row.company_name} · ${peso(row.total)}`} busy={busy} onClose={onClose}>
      <div className="mt-2 space-y-3">
        <div>
          <label className={LABEL} htmlFor="mp-date">Paid on</label>
          <input id="mp-date" type="date" max={manilaToday()} className={INPUT} value={date} onChange={(e) => setDate(e.target.value)} />
        </div>
        <div>
          <label className={LABEL} htmlFor="mp-note">Note (optional)</label>
          <input id="mp-note" className={`${INPUT} w-full`} value={note} maxLength={500} placeholder="GCash ref 1234" onChange={(e) => setNote(e.target.value)} />
        </div>
        {error && <p role="alert" className="text-sm text-[var(--alert-error-text)]">{error}</p>}
        <div className="flex justify-end gap-2">
          <button type="button" className={BTN} disabled={busy} onClick={onClose}>Cancel</button>
          <button type="button" className={BTN_PRIMARY} disabled={busy || !date} onClick={save}>{busy ? "Saving…" : "Mark paid"}</button>
        </div>
      </div>
    </Dialog>
  );
}
