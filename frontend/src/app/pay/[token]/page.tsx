"use client";

import { useEffect, useState } from "react";
import { useParams } from "next/navigation";
import { API_URL } from "@/lib/api";
import AppFlow from "@/components/layout/AppFlow";

// Public page: plain fetch, no Authorization header, no cookies. The link's token is the credential.

interface PayMethod {
  label: string;
  details: string;
  qr_url: string | null;
}

interface PayStatement {
  number: string;
  status: "open" | "proof_received" | "paid" | "void";
  firm: { name: string; address: string; tin: string };
  client: { name: string; address: string };
  issue_date: string | null;
  due_date: string | null;
  period_label: string | null;
  lines: { description: string; amount: string }[];
  subtotal: string;
  vat: string;
  total: string;
  methods: PayMethod[];
  proof_submitted: boolean;
  not_official: string;
}

const MAX_BYTES = 10 * 1024 * 1024;
const INVALID = "This link isn't valid.";

function peso(value: string): string {
  const n = Number(value);
  return "₱" + (Number.isFinite(n) ? n.toLocaleString("en-PH", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : value);
}

function dateText(iso: string | null): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso ?? "");
  if (!m) return iso ?? "";
  const months = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
  return `${months[Number(m[2]) - 1] ?? m[2]} ${Number(m[3])}, ${m[1]}`;
}

async function detailOf(res: Response, fallback: string): Promise<string> {
  try {
    const body = await res.json();
    if (typeof body?.detail === "string" && body.detail) return body.detail;
  } catch {
    /* not JSON */
  }
  return fallback;
}

function Card({ children }: { children: React.ReactNode }) {
  return (
    <div className="rounded-2xl border border-[var(--border)] bg-[var(--bg-secondary)] p-5 shadow-sm shadow-black/5">{children}</div>
  );
}

export default function PayPage() {
  const params = useParams<{ token: string }>();
  const token = params?.token ?? "";
  const base = `${API_URL}/api/pay/${encodeURIComponent(token)}`;

  const [data, setData] = useState<PayStatement | null>(null);
  const [state, setState] = useState<"loading" | "invalid" | "error" | "ready">("loading");
  const [file, setFile] = useState<File | null>(null);
  const [problem, setProblem] = useState("");
  const [sending, setSending] = useState(false);
  const [submitted, setSubmitted] = useState(false);

  useEffect(() => {
    if (!token) return;
    const ctl = new AbortController();
    fetch(base, { signal: ctl.signal, credentials: "omit", cache: "no-store", referrerPolicy: "no-referrer" })
      .then(async (res) => {
        if (res.status === 404) return setState("invalid");
        if (!res.ok) return setState("error");
        setData(await res.json());
        setState("ready");
      })
      .catch((err) => {
        if (err?.name !== "AbortError") setState("error");
      });
    return () => ctl.abort();
  }, [base, token]);

  function pick(f: File | null) {
    setProblem("");
    if (f && f.size > MAX_BYTES) {
      setFile(null);
      setProblem("That file is over 10 MB.");
      return;
    }
    setFile(f);
  }

  async function submit() {
    if (!file || sending) return;
    setSending(true);
    setProblem("");
    try {
      const form = new FormData();
      form.append("file", file);
      const res = await fetch(`${base}/proof`, { method: "POST", body: form, credentials: "omit", referrerPolicy: "no-referrer" });
      if (res.ok) {
        setSubmitted(true);
      } else if (res.status === 404) {
        setState("invalid");
      } else if (res.status === 409) {
        setProblem(await detailOf(res, "We already have your proof of payment."));
        setData((d) => (d ? { ...d, proof_submitted: true } : d));
      } else {
        setProblem(await detailOf(res, "We couldn't send your proof. Please try again."));
      }
    } catch {
      setProblem("We couldn't reach the server. Check your connection and try again.");
    } finally {
      setSending(false);
    }
  }

  let body: React.ReactNode;
  if (state === "loading") {
    body = <p className="text-center text-[var(--text-secondary)]">Loading...</p>;
  } else if (state === "invalid") {
    body = (
      <Card>
        <h1 className="text-xl font-bold text-[var(--text-primary)]">{INVALID}</h1>
        <p className="mt-2 text-[var(--text-secondary)]">Ask the firm for a new link.</p>
      </Card>
    );
  } else if (state === "error" || !data) {
    body = (
      <Card>
        <h1 className="text-xl font-bold text-[var(--text-primary)]">We couldn&apos;t load this page.</h1>
        <p className="mt-2 text-[var(--text-secondary)]">Please try again in a moment.</p>
      </Card>
    );
  } else {
    const received = submitted || data.proof_submitted || data.status === "proof_received";
    const open = data.status === "open" && !received;
    body = (
      <>
        <div>
          <p className="text-sm text-[var(--text-secondary)]">{data.firm.name}</p>
          <h1 className="text-2xl font-bold tracking-tight text-[var(--text-primary)]">Statement {data.number}</h1>
          {data.client.name && <p className="text-[var(--text-secondary)]">For {data.client.name}</p>}
        </div>

        {data.status === "void" ? (
          <Card><p className="font-medium text-[var(--text-primary)]">This statement was cancelled.</p></Card>
        ) : data.status === "paid" ? (
          <Card><p className="font-medium text-[var(--text-primary)]">This statement is paid. Thank you.</p></Card>
        ) : received ? (
          <Card>
            <p className="font-medium text-[var(--text-primary)]">
              We got your proof of payment. {data.firm.name} will confirm it.
            </p>
          </Card>
        ) : null}

        <Card>
          {(data.period_label || data.issue_date || data.due_date) && (
            <p className="mb-3 text-sm text-[var(--text-secondary)]">
              {[data.period_label, data.issue_date && `Issued ${dateText(data.issue_date)}`, data.due_date && `Due ${dateText(data.due_date)}`]
                .filter(Boolean)
                .join(" · ")}
            </p>
          )}
          <ul className="divide-y divide-[var(--border)]">
            {data.lines.map((ln, i) => (
              <li key={i} className="flex justify-between gap-4 py-2">
                <span className="min-w-0 break-words text-[var(--text-primary)]">{ln.description}</span>
                <span className="shrink-0 tabular-nums text-[var(--text-primary)]">{peso(ln.amount)}</span>
              </li>
            ))}
          </ul>
          <dl className="mt-3 space-y-1 border-t border-[var(--border)] pt-3 text-sm">
            <div className="flex justify-between"><dt className="text-[var(--text-secondary)]">Subtotal</dt><dd className="tabular-nums">{peso(data.subtotal)}</dd></div>
            <div className="flex justify-between"><dt className="text-[var(--text-secondary)]">VAT</dt><dd className="tabular-nums">{peso(data.vat)}</dd></div>
            <div className="flex justify-between text-lg font-bold text-[var(--text-primary)]"><dt>Total</dt><dd className="tabular-nums">{peso(data.total)}</dd></div>
          </dl>
          <p className="mt-3 text-xs text-[var(--text-secondary)]">{data.not_official}</p>
        </Card>

        {open && (
          <>
            {data.methods.length > 0 && (
              <Card>
                <h2 className="text-lg font-semibold text-[var(--text-primary)]">How to pay</h2>
                <ul className="mt-3 space-y-5">
                  {data.methods.map((m, i) => (
                    <li key={i}>
                      <p className="font-medium text-[var(--text-primary)]">{m.label}</p>
                      {m.details && <p className="mt-1 whitespace-pre-wrap break-words text-[var(--text-secondary)]">{m.details}</p>}
                      {m.qr_url && (
                        // eslint-disable-next-line @next/next/no-img-element
                        <img src={`${API_URL}${m.qr_url}`} alt={`${m.label} QR code`} className="mt-3 w-full max-w-[16rem] rounded-xl border border-[var(--border)] bg-white" />
                      )}
                    </li>
                  ))}
                </ul>
              </Card>
            )}

            <Card>
              <h2 className="text-lg font-semibold text-[var(--text-primary)]">Already paid?</h2>
              <p className="mt-1 text-sm text-[var(--text-secondary)]">Upload one screenshot or PDF of your proof of payment (up to 10 MB).</p>
              <input
                type="file"
                accept="image/png,image/jpeg,application/pdf"
                onChange={(e) => pick(e.target.files?.[0] ?? null)}
                disabled={sending}
                aria-label="Proof of payment"
                className="mt-3 block w-full text-base file:mr-3 file:min-h-12 file:rounded-xl file:border-0 file:bg-[var(--accent-subtle)] file:px-4 file:font-medium file:text-[var(--text-primary)]"
              />
              {problem && <p role="alert" className="mt-3 text-sm text-red-600">{problem}</p>}
              <button
                type="button"
                onClick={submit}
                disabled={!file || sending}
                className="mt-4 min-h-12 w-full rounded-xl bg-[var(--accent)] px-4 font-semibold text-white transition-colors hover:bg-[var(--accent-hover)] disabled:opacity-50"
              >
                {sending ? "Sending..." : "Submit"}
              </button>
            </Card>
          </>
        )}
      </>
    );
  }

  return (
    <div className="lp relative min-h-screen w-full">
      <AppFlow />
      <main className="relative mx-auto flex max-w-xl flex-col gap-4 px-4 py-6 sm:py-10">{body}</main>
    </div>
  );
}
