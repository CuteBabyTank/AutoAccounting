"use client";

import { useCallback, useEffect, useState } from "react";
import { billingApi } from "@/lib/billing-api";
import { apiErrorMessage } from "@/lib/accounting-format";
import { confirmDialog } from "@/components/ui/Dialogs";
import { BTN, BTN_PRIMARY, INPUT } from "@/components/work/ui";
import { LABEL } from "@/components/billing/Dialog";
import type { BillingSettingsOut, PaymentMethod } from "@/types/billing";

const MAX_QR = 5 * 1024 * 1024;

interface Props {
  /** "Your details" only (first use inside the schedule form): name, address, TIN, how clients pay. */
  compact?: boolean;
  onSaved?: (s: BillingSettingsOut) => void;
}

/** What goes on every statement: the firm's details, how clients pay, and (full view) numbering and due days. */
export default function BillingSettings({ compact = false, onSaved }: Props) {
  const [loaded, setLoaded] = useState<BillingSettingsOut | null>(null);
  const [name, setName] = useState("");
  const [address, setAddress] = useState("");
  const [tin, setTin] = useState("");
  const [prefix, setPrefix] = useState("BS-");
  const [dueDays, setDueDays] = useState("15");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    let cancelled = false;
    billingApi.settings().then((s) => {
      if (cancelled) return;
      setLoaded(s);
      setName(s.billing_name || s.default_name);
      setAddress(s.billing_address);
      setTin(s.billing_tin);
      setPrefix(s.statement_prefix);
      setDueDays(String(s.default_due_days));
    }).catch((e) => !cancelled && setError(apiErrorMessage(e, "Couldn't load your billing details")));
    return () => {
      cancelled = true;
    };
  }, []);

  async function save() {
    setBusy(true);
    setError("");
    setSaved(false);
    try {
      const days = Number(dueDays);
      const next = await billingApi.saveSettings({
        billing_name: name.trim(),
        billing_address: address,
        billing_tin: tin.trim(),
        ...(compact ? {} : { statement_prefix: prefix.trim().toUpperCase(), default_due_days: Number.isInteger(days) ? days : 15 }),
      });
      setLoaded(next);
      setPrefix(next.statement_prefix);
      setSaved(true);
      onSaved?.(next);
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't save"));
    } finally {
      setBusy(false);
    }
  }

  if (!loaded) return error ? <p role="alert" className="text-sm text-[var(--alert-error-text)]">{error}</p> : <p className="text-sm text-[var(--text-secondary)]">Loading…</p>;
  return (
    <div className="space-y-4">
      <div className="space-y-3">
        <div>
          <label className={LABEL} htmlFor="bs-name">Your firm&apos;s name on statements</label>
          <input id="bs-name" className={`${INPUT} w-full`} value={name} maxLength={200} onChange={(e) => setName(e.target.value)} />
        </div>
        <div>
          <label className={LABEL} htmlFor="bs-address">Address</label>
          <textarea id="bs-address" className={`${INPUT} w-full`} rows={2} value={address} maxLength={500} onChange={(e) => setAddress(e.target.value)} />
        </div>
        <div>
          <label className={LABEL} htmlFor="bs-tin">TIN (optional)</label>
          <input id="bs-tin" className={`${INPUT} w-full sm:w-60`} value={tin} maxLength={30} onChange={(e) => setTin(e.target.value)} />
        </div>
        {!compact && (
          <div className="flex flex-wrap gap-4">
            <div>
              <label className={LABEL} htmlFor="bs-prefix">Number prefix</label>
              <input id="bs-prefix" className={`${INPUT} w-28 uppercase`} value={prefix} maxLength={10} onChange={(e) => setPrefix(e.target.value)} />
              <p className="mt-1 text-xs text-[var(--text-secondary)]">Next number: {loaded.next_number}</p>
            </div>
            <div>
              <label className={LABEL} htmlFor="bs-due">Due days after the statement date</label>
              <input id="bs-due" type="number" min={0} max={120} className={`${INPUT} w-24`} value={dueDays} onChange={(e) => setDueDays(e.target.value)} />
            </div>
          </div>
        )}
        {error && <p role="alert" className="text-sm text-[var(--alert-error-text)]">{error}</p>}
        <div className="flex items-center gap-3">
          <button type="button" className={BTN_PRIMARY} disabled={busy || name.trim() === ""} onClick={save}>
            {busy ? "Saving…" : compact ? "Save details" : "Save"}
          </button>
          {saved && <span role="status" className="text-xs text-[var(--text-secondary)]">Saved.</span>}
        </div>
      </div>
      <PaymentMethods />
    </div>
  );
}

/** How clients pay: bank or GCash text, optionally a QR image. Shown on statements and the Pay Now page. */
function PaymentMethods() {
  const [methods, setMethods] = useState<PaymentMethod[] | null>(null);
  const [error, setError] = useState("");
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<string | null>(null);

  const load = useCallback(() => {
    billingApi.methods().then(setMethods).catch((e) => setError(apiErrorMessage(e, "Couldn't load payment methods")));
  }, []);
  useEffect(load, [load]);

  async function remove(m: PaymentMethod) {
    if (!(await confirmDialog({ title: "Remove this payment method?", message: m.label, confirmLabel: "Remove", danger: true }))) return;
    try {
      await billingApi.deleteMethod(m.id);
      load();
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't remove it"));
    }
  }

  return (
    <div>
      <h4 className="mb-1 text-sm font-semibold text-[var(--text-primary)]">How clients pay</h4>
      <p className="mb-2 text-xs text-[var(--text-secondary)]">Bank account, GCash and so on. Shown on every statement and the Pay Now page.</p>
      {error && <p role="alert" className="mb-2 text-sm text-[var(--alert-error-text)]">{error}</p>}
      <ul className="space-y-2">
        {methods?.map((m) => (
          <li key={m.id} className="rounded-lg border border-[var(--border)] bg-[var(--bg-primary)] p-3 text-sm">
            {editing === m.id ? (
              <MethodForm method={m} onCancel={() => setEditing(null)} onDone={() => { setEditing(null); load(); }} />
            ) : (
              <div className="flex flex-wrap items-start gap-2">
                <div className="min-w-0 flex-1">
                  <p className="font-medium text-[var(--text-primary)]">{m.label}{m.has_qr && <span className="ml-2 text-xs font-normal text-[var(--text-secondary)]">QR added</span>}</p>
                  {m.details && <p className="whitespace-pre-wrap text-[var(--text-secondary)]">{m.details}</p>}
                </div>
                <button type="button" className={BTN} onClick={() => setEditing(m.id)}>Edit</button>
                <button type="button" className={BTN} onClick={() => remove(m)}>Remove</button>
              </div>
            )}
          </li>
        ))}
      </ul>
      {methods?.length === 0 && !adding && <p className="mb-2 text-sm text-[var(--text-secondary)]">None yet.</p>}
      {adding ? (
        <div className="mt-2 rounded-lg border border-[var(--border)] bg-[var(--bg-primary)] p-3">
          <MethodForm onCancel={() => setAdding(false)} onDone={() => { setAdding(false); load(); }} />
        </div>
      ) : (
        <button type="button" className={`${BTN} mt-2`} onClick={() => setAdding(true)}>Add a way to pay</button>
      )}
    </div>
  );
}

function MethodForm({ method, onCancel, onDone }: { method?: PaymentMethod; onCancel: () => void; onDone: () => void }) {
  const [label, setLabel] = useState(method?.label ?? "");
  const [details, setDetails] = useState(method?.details ?? "");
  const [qr, setQr] = useState<File | null>(null);
  const [removeQr, setRemoveQr] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function save() {
    setBusy(true);
    setError("");
    try {
      if (method) await billingApi.updateMethod(method.id, { label, details, qr, removeQr });
      else await billingApi.addMethod({ label, details, qr });
      onDone();
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't save"));
      setBusy(false);
    }
  }

  return (
    <div className="space-y-2">
      <div>
        <label className={LABEL}>Name (for example GCash or BDO)</label>
        <input className={`${INPUT} w-full`} value={label} maxLength={80} onChange={(e) => setLabel(e.target.value)} />
      </div>
      <div>
        <label className={LABEL}>Account name and number</label>
        <textarea className={`${INPUT} w-full`} rows={2} value={details} maxLength={500} onChange={(e) => setDetails(e.target.value)} />
      </div>
      <div>
        <label className={LABEL}>QR image (PNG or JPG, optional)</label>
        <input
          type="file"
          accept="image/png,image/jpeg"
          className="text-sm text-[var(--text-secondary)]"
          onChange={(e) => {
            const f = e.target.files?.[0] ?? null;
            if (f && f.size > MAX_QR) {
              setError("That image is too large. Use one under 5 MB.");
              e.target.value = "";
              return;
            }
            setError("");
            setQr(f);
          }}
        />
        {method?.has_qr && !qr && (
          <label className="mt-1 flex items-center gap-2 text-xs text-[var(--text-secondary)]">
            <input type="checkbox" checked={removeQr} onChange={(e) => setRemoveQr(e.target.checked)} /> Remove the current QR
          </label>
        )}
      </div>
      {error && <p role="alert" className="text-sm text-[var(--alert-error-text)]">{error}</p>}
      <div className="flex gap-2">
        <button type="button" className={BTN_PRIMARY} disabled={busy || label.trim() === ""} onClick={save}>{busy ? "Saving…" : "Save"}</button>
        <button type="button" className={BTN} disabled={busy} onClick={onCancel}>Cancel</button>
      </div>
    </div>
  );
}
