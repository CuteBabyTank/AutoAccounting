"use client";

import { useCallback, useEffect, useState } from "react";
import { apiErrorMessage } from "@/lib/accounting-format";
import { mailApi } from "@/lib/mail-api";
import type { MailBox, ThreadRow } from "@/types/mail";

const BOX_LABELS: Record<MailBox, string> = { all: "All", unread: "Unread", unmatched: "Unmatched", closed: "Closed" };
const PAGE = 25;

export function when(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleString("en-PH", { dateStyle: "medium", timeStyle: "short" });
}

interface Props {
  /** One company's conversations; omit for the whole firm. */
  companyId?: string;
  boxes: MailBox[];
  box: MailBox;
  onBox: (box: MailBox) => void;
  selectedId: string | null;
  onSelect: (id: string) => void;
  /** Bump to reload (after a send, a status change or a filing). */
  refreshKey: number;
  showCompany?: boolean;
}

/** Conversations, newest first, with the box filter. Loads the first page again whenever the box or refreshKey changes. */
export default function ThreadList({ companyId, boxes, box, onBox, selectedId, onSelect, refreshKey, showCompany = false }: Props) {
  const [rows, setRows] = useState<ThreadRow[]>([]);
  const [total, setTotal] = useState(0);
  const [loaded, setLoaded] = useState(false);
  const [more, setMore] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    mailApi
      .threads({ company_id: companyId, box, limit: PAGE })
      .then((r) => {
        if (cancelled) return;
        setRows(r.threads);
        setTotal(r.total);
        setError("");
      })
      .catch((e) => !cancelled && setError(apiErrorMessage(e, "Couldn't load the conversations")))
      .finally(() => !cancelled && setLoaded(true));
    return () => {
      cancelled = true;
    };
  }, [companyId, box, refreshKey]);

  const showMore = useCallback(async () => {
    setMore(true);
    try {
      const r = await mailApi.threads({ company_id: companyId, box, offset: rows.length, limit: PAGE });
      setRows((cur) => [...cur, ...r.threads.filter((t) => !cur.some((c) => c.id === t.id))]);
      setTotal(r.total);
    } catch (e) {
      setError(apiErrorMessage(e, "Couldn't load more conversations"));
    } finally {
      setMore(false);
    }
  }, [companyId, box, rows.length]);

  return (
    <div className="flex min-w-0 flex-col gap-2">
      <div role="tablist" aria-label="Show" className="flex flex-wrap gap-1">
        {boxes.map((b) => (
          <button
            key={b}
            role="tab"
            aria-selected={b === box}
            onClick={() => onBox(b)}
            className={`rounded-full px-3 py-1 text-xs font-medium ${b === box ? "bg-[var(--accent-subtle)] text-[var(--text-primary)]" : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"}`}
          >
            {BOX_LABELS[b]}
          </button>
        ))}
      </div>
      {error && <p className="text-sm text-[var(--alert-error-text)]">{error}</p>}
      {loaded && !error && rows.length === 0 && (
        <p className="py-6 text-sm text-[var(--text-secondary)]">No conversations here.</p>
      )}
      <ul className="flex flex-col gap-1">
        {rows.map((t) => (
          <li key={t.id}>
            <button
              onClick={() => onSelect(t.id)}
              aria-current={t.id === selectedId}
              className={`w-full rounded-lg border px-3 py-2 text-left ${t.id === selectedId ? "border-[var(--accent)] bg-[var(--accent-subtle)]" : "border-[var(--border)] hover:bg-[var(--bg-hover)]"}`}
            >
              <div className="flex items-center gap-2">
                {t.unread && <span aria-label="Unread" className="h-2 w-2 shrink-0 rounded-full bg-[var(--accent)]" />}
                <span className={`min-w-0 flex-1 truncate text-sm ${t.unread ? "font-semibold" : "font-medium"} text-[var(--text-primary)]`}>{t.subject || "(no subject)"}</span>
                <span className="shrink-0 text-[11px] text-[var(--text-secondary)]">{when(t.last_message_at)}</span>
              </div>
              {showCompany && (
                <div className="truncate text-xs text-[var(--text-secondary)]">{t.company_id ? t.company_name : "Unmatched: no client yet"}</div>
              )}
              <div className="truncate text-xs text-[var(--text-secondary)]">{t.preview}</div>
            </button>
          </li>
        ))}
      </ul>
      {rows.length < total && (
        <button disabled={more} onClick={showMore} className="self-start text-sm text-[var(--accent)] disabled:opacity-60">
          {more ? "Loading…" : "Show more"}
        </button>
      )}
    </div>
  );
}
