// Client email (routers/accounting_mail.py).

export interface MailRef {
  document_id: string;
  page: number;
}

export interface MailSendIn {
  to?: string | null;
  cc: string[];
  subject: string;
  body: string;
  thread_id?: string | null;
  refs: MailRef[];
}

export interface MailAttachment {
  name: string;
  size: number;
  type: string;
  state: "read" | "held" | "skipped" | "added" | "sent" | "reading";
  reason?: string;
  path?: string;
  file_id?: string;
}

export interface MailMessage {
  id: string;
  direction: "in" | "out";
  status: "sending" | "sent" | "failed" | "received" | "held";
  from_addr: string;
  to_addrs: string[];
  cc_addrs: string[];
  body_text: string;
  quoted_text: string | null;
  sender_ok: boolean;
  attachments: MailAttachment[];
  ingest_state: string | null;
  hold_reason: string | null;
  upload_id: string | null;
  created_at: string;
  sent_by_name: string;
  /** Still "sending" long after it started: the email may or may not have gone out. */
  maybe_sent: boolean;
}

export interface ThreadRow {
  id: string;
  company_id: string | null;
  company_name: string;
  subject: string;
  status: "open" | "closed";
  kind: string;
  last_message_at: string;
  last_direction: "in" | "out";
  unread: boolean;
  preview: string;
}

export interface ThreadOut extends ThreadRow {
  messages: MailMessage[];
}

export type MailBox = "all" | "unread" | "unmatched" | "closed";

export interface ThreadParams {
  company_id?: string;
  box?: MailBox;
  offset?: number;
  limit?: number;
}
