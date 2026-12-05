"use client";

import { useState } from "react";
import ThreadList from "@/components/mail/ThreadList";
import ThreadView from "@/components/mail/ThreadView";
import type { MailBox } from "@/types/mail";

const COMPANY_BOXES: MailBox[] = ["all", "unread", "closed"];
const FIRM_BOXES: MailBox[] = ["all", "unread", "unmatched", "closed"];

interface Props {
  /** One company's Messages view; omit for the firm Inbox. */
  companyId?: string;
  initialThreadId?: string | null;
}

/** The list and the open conversation side by side (stacked on phones). */
export default function MessagesPanel({ companyId, initialThreadId = null }: Props) {
  const [box, setBox] = useState<MailBox>("all");
  const [threadId, setThreadId] = useState<string | null>(initialThreadId);
  const [refresh, setRefresh] = useState(0);
  return (
    <div className="grid gap-4 lg:grid-cols-[minmax(0,20rem)_minmax(0,1fr)]">
      <ThreadList
        companyId={companyId}
        boxes={companyId ? COMPANY_BOXES : FIRM_BOXES}
        box={box}
        onBox={setBox}
        selectedId={threadId}
        onSelect={setThreadId}
        refreshKey={refresh}
        showCompany={!companyId}
      />
      <div data-focus={threadId ? `thread:${threadId}` : undefined} className="min-w-0">
        {threadId ? (
          <ThreadView key={threadId} threadId={threadId} companyId={companyId} onChanged={() => setRefresh((n) => n + 1)} />
        ) : (
          <p className="py-6 text-sm text-[var(--text-secondary)]">Pick a conversation to read it.</p>
        )}
      </div>
    </div>
  );
}
