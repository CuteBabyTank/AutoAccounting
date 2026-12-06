"use client";

import { useEffect, useState } from "react";
import Dialog, { LABEL } from "@/components/billing/Dialog";
import BillingSettings from "@/components/billing/BillingSettings";
import LinesEditor, { cleanLines, type LineDraft } from "@/components/billing/LinesEditor";
import { peso } from "@/components/billing/format";
import { useFilePreview } from "@/components/accounting/PdfPreview";
import { BTN, BTN_PRIMARY, INPUT } from "@/components/work/ui";
import { accountingApi } from "@/lib/accounting-api";
import { apiErrorMessage } from "@/lib/accounting-format";
import { billingApi } from "@/lib/billing-api";
import { useFeatures } from "@/lib/features";
import type { Company } from "@/types/accounting";
import type { BillingSettingsOut, StatementDetail } from "@/types/billing";

interface Props {
  companyId?: string;
  onClose: () => void;
  /** A statement was made or sent: the lists should reload. */
  onChanged: () => void;
}

/** One-off statement: client, lines, due days. Saves a draft, then Preview and Send. */
export default function StatementForm({ companyId, onClose, onChanged }: Props) {
  const { on } = useFeatures();
  const mailOn = on("mail");
  const [companies, setCompanies] = useState<Company[] | null>(null);
  const [settings, setSettings] = useState<BillingSettingsOut | null>(null);
  const [company, setCompany] = useState(companyId ?? "");
  const [lines, setLines] = useState<LineDraft[]>([{ description: "", amount: "" }]);
  const [addVat, setAddVat] = useState(false);
  const [dueDays, setDueDays] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [made, setMade] = useState<StatementDetail | null>(null);
  const [detailsSaved, setDetailsSaved] = useState(false);
  const preview = useFilePreview();

  useEffect(() => {
    let cancelled = false;
    accountingApi.listCompanies().then((c) => !cancelled && setCompanies(c)).catch((e) => !cancelled && setError(apiErrorMessage(e, "Couldn't load your clients")));
    billingApi.settings().then((s) => !cancelled && setSettings(s)).catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  const due = dueDays ?? String(settings?.default_due_days ?? 15);
  const dueNum = Number(due);
  const dueOk = due.trim() !== "" && Number.isInteger(dueNum) && dueNum >= 0 && dueNum <= 120;
  const cleaned = cleanLines(lines);
  const needsDetails = settings !== null && settings.billing_name === "" && !detailsSaved;
  const picked = companies?.find((c) => c.id === company);
  const canCreate = !busy && !needsDetails && !!company && !!cleaned && dueOk;

  async function create() {
    if (!canCreate || !cleaned) return;
    setBusy(true);
    setError("");
    try {
      setMade(await billingApi.createStatement({ company_id: company, lines: cleaned, add_vat: addVat, due_days: dueNum }));
      onChanged();
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't make the statement"));
    } finally {
      setBusy(false);
    }
  }

  async function send() {
    if (!made) return;
    setBusy(true);
    setError("");
    try {
      const sent = await billingApi.send(made.id);
      setMade(sent);
      onChanged();
      if (sent.status === "sent") onClose();
      else if (sent.sending === "unsure") setError("It may have been sent. Check the Statements list before sending again.");
      else setError(sent.send_error || "Not sent, try again");
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't send the statement"));
    } finally {
      setBusy(false);
    }
  }

  if (made) {
    return (
      <>
        <Dialog title={`Billing statement ${made.number}`} subtitle={made.company_name} busy={busy} onClose={onClose}>
          <p className="text-sm text-[var(--text-primary)]">
            Total <span className="aa-amount font-medium">{peso(made.total)}</span>, due {made.due_date}. Saved as a draft.
          </p>
          {!mailOn && <p className="mt-2 text-sm text-[var(--text-secondary)]">Email is switched off.</p>}
          {error && <p role="alert" className="mt-3 text-sm text-[var(--alert-error-text)]">{error}</p>}
          <div className="mt-4 flex flex-wrap justify-end gap-2">
            <button type="button" className={BTN} disabled={busy} onClick={() => preview.open(`Billing statement ${made.number}`, () => billingApi.pdf(made.id), `${made.number}.pdf`)}>Preview PDF</button>
            {mailOn ? (
              <>
                <button type="button" className={BTN} disabled={busy} onClick={onClose}>Send later</button>
                <button type="button" className={BTN_PRIMARY} disabled={busy} onClick={send}>{busy ? "Sending…" : "Send"}</button>
              </>
            ) : (
              <button type="button" className={BTN_PRIMARY} disabled={busy} onClick={onClose}>Done</button>
            )}
          </div>
        </Dialog>
        {preview.node}
      </>
    );
  }

  return (
    <Dialog title="New statement" busy={busy} wide onClose={onClose}>
      {needsDetails ? (
        <div className="mt-2">
          <p className="mb-3 text-sm text-[var(--text-secondary)]">First, your details. They go on every statement.</p>
          <BillingSettings compact onSaved={() => setDetailsSaved(true)} />
        </div>
      ) : (
        <div className="mt-3 space-y-4">
          <div>
            <label className={LABEL} htmlFor="st-client">Bill</label>
            <select id="st-client" className={`${INPUT} w-full`} value={company} disabled={busy || !!companyId} onChange={(e) => setCompany(e.target.value)}>
              <option value="">Pick a client</option>
              {(companies ?? []).filter((c) => !c.archived_at || c.id === company).map((c) => <option key={c.id} value={c.id}>{c.registered_name}</option>)}
            </select>
            {picked && !picked.email && <p className="mt-1 text-xs text-[var(--badge-yellow-text)]">This client has no email yet. Add it on the company before sending.</p>}
          </div>
          <div>
            <span className={LABEL}>Amount</span>
            <LinesEditor lines={lines} onChange={setLines} disabled={busy} addVat={addVat} onAddVat={setAddVat} />
          </div>
          <div>
            <label className={LABEL} htmlFor="st-due">Due, days after today</label>
            <input id="st-due" type="number" min={0} max={120} className={`${INPUT} w-20`} value={due} disabled={busy} onChange={(e) => setDueDays(e.target.value)} />
          </div>
          {error && <p role="alert" className="text-sm text-[var(--alert-error-text)]">{error}</p>}
          <div className="flex justify-end gap-2">
            <button type="button" className={BTN} disabled={busy} onClick={onClose}>Cancel</button>
            <button type="button" className={BTN_PRIMARY} disabled={!canCreate} onClick={create}>{busy ? "Saving…" : "Make statement"}</button>
          </div>
        </div>
      )}
    </Dialog>
  );
}
