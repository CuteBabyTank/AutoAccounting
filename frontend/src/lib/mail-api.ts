// Client email: send, threads, close / reopen, held files, filing an unmatched thread.
import api, { seg } from "@/lib/api";
import type { MailSendIn, ThreadOut, ThreadParams, ThreadRow } from "@/types/mail";

const BASE = "/accounting";

export const mailApi = {
  send: (companyId: string, body: MailSendIn) =>
    api.post<ThreadOut>(`${BASE}/companies/${seg(companyId)}/mail`, body).then((r) => r.data),
  threads: (params: ThreadParams = {}) =>
    api.get<{ total: number; threads: ThreadRow[] }>(`${BASE}/mail/threads`, { params }).then((r) => r.data),
  thread: (id: string) => api.get<ThreadOut>(`${BASE}/mail/threads/${seg(id)}`).then((r) => r.data),
  setStatus: (id: string, status: "open" | "closed") =>
    api.post<{ id: string; status: "open" | "closed" }>(`${BASE}/mail/threads/${seg(id)}/status`, { status }).then((r) => r.data),
  /** Send a message's held attachments to the document reader. */
  addFiles: (messageId: string) =>
    api.post<{ ingest_state: string; upload_id: string | null; added: number; skipped: string[]; lost: string[] }>(`${BASE}/mail/messages/${seg(messageId)}/add-files`).then((r) => r.data),
  /** File an unmatched conversation under a company. */
  fileThread: (id: string, companyId: string) =>
    api.post<{ held_files: number }>(`${BASE}/mail/threads/${seg(id)}/company`, { company_id: companyId }).then((r) => r.data),
};
