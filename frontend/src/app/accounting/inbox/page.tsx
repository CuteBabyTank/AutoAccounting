"use client";

import { useEffect, useState } from "react";
import MessagesPanel from "@/components/mail/MessagesPanel";
import { MAIL_TARGET_EVENT } from "@/lib/focus";
import { safeId } from "@/lib/work-api";

export default function InboxPage() {
  // /accounting/inbox?thread=<id> (a notification): UUIDs only. A bell click on this page arrives as an event.
  const [thread, setThread] = useState<string | null>(null);
  const [ready, setReady] = useState(false);

  useEffect(() => {
    setThread(safeId(new URLSearchParams(window.location.search).get("thread")));
    setReady(true);
    const onTarget = (e: Event) => {
      const detail = (e as CustomEvent<unknown>).detail;
      if (typeof detail === "string") setThread(safeId(new URLSearchParams(detail).get("thread")));
    };
    window.addEventListener(MAIL_TARGET_EVENT, onTarget);
    return () => window.removeEventListener(MAIL_TARGET_EVENT, onTarget);
  }, []);

  return (
    <div className="lp relative min-h-screen">
      <div className="max-w-6xl p-4 sm:p-8 page-enter">
        <h1 className="mb-6 text-2xl font-bold text-[var(--text-primary)]">Inbox</h1>
        {ready && <MessagesPanel key={thread ?? "none"} initialThreadId={thread} />}
      </div>
    </div>
  );
}
