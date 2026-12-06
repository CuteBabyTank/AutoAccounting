// Billing: statements, schedules, firm settings, payment methods (routers/accounting_billing.py).
import api, { seg } from "@/lib/api";
import type {
  BillingSettingsIn, BillingSettingsOut, PaymentMethod, ScheduleIn, SchedulePatch, ScheduleRow, StatementDetail,
  StatementIn, StatementList, StatementStatus,
} from "@/types/billing";

const B = "/accounting/billing";

export interface StatementParams {
  status?: StatementStatus | "overdue";
  company_id?: string;
  offset?: number;
  limit?: number;
}

function methodForm(f: { label?: string; details?: string; qr?: File | null; removeQr?: boolean }): FormData {
  const form = new FormData();
  if (f.label !== undefined) form.append("label", f.label);
  if (f.details !== undefined) form.append("details", f.details);
  if (f.qr) form.append("qr_image", f.qr);
  if (f.removeQr) form.append("remove_qr", "true");
  return form;
}

export const billingApi = {
  statements: (params: StatementParams = {}) => api.get<StatementList>(`${B}/statements`, { params }).then((r) => r.data),
  createStatement: (body: StatementIn) => api.post<StatementDetail>(`${B}/statements`, body).then((r) => r.data),
  /** `again`: a person's explicit "Send again" for a statement whose earlier send may have gone out. */
  send: (id: string, again = false) =>
    api.post<StatementDetail>(`${B}/statements/${seg(id)}/send`, null, { params: again ? { again: true } : {} }).then((r) => r.data),
  sendReady: () => api.post<{ sent: number; failed: number }>(`${B}/statements/send-ready`).then((r) => r.data),
  markPaid: (id: string, paid_on: string, note: string) =>
    api.post<StatementDetail>(`${B}/statements/${seg(id)}/paid`, { paid_on, note }).then((r) => r.data),
  voidStatement: (id: string) => api.post<StatementDetail>(`${B}/statements/${seg(id)}/void`).then((r) => r.data),
  pdf: (id: string) =>
    api.get<Blob>(`${B}/statements/${seg(id)}/pdf`, { params: { preview: 1 }, responseType: "blob" }).then((r) => r.data),
  proof: (id: string) => api.get<Blob>(`${B}/statements/${seg(id)}/proof`, { responseType: "blob" }).then((r) => r.data),

  schedules: (company_id?: string) =>
    api.get<{ schedules: ScheduleRow[] }>(`${B}/schedules`, { params: company_id ? { company_id } : {} }).then((r) => r.data.schedules),
  createSchedule: (body: ScheduleIn) => api.post<ScheduleRow>(`${B}/schedules`, body).then((r) => r.data),
  updateSchedule: (id: string, body: SchedulePatch) => api.patch<ScheduleRow>(`${B}/schedules/${seg(id)}`, body).then((r) => r.data),
  deleteSchedule: (id: string) => api.delete(`${B}/schedules/${seg(id)}`).then(() => undefined),

  settings: () => api.get<BillingSettingsOut>(`${B}/settings`).then((r) => r.data),
  saveSettings: (body: BillingSettingsIn) => api.put<BillingSettingsOut>(`${B}/settings`, body).then((r) => r.data),

  methods: () => api.get<{ methods: PaymentMethod[] }>(`${B}/payment-methods`).then((r) => r.data.methods),
  addMethod: (f: { label: string; details: string; qr?: File | null }) =>
    api.post<PaymentMethod>(`${B}/payment-methods`, methodForm(f)).then((r) => r.data),
  updateMethod: (id: string, f: { label: string; details: string; qr?: File | null; removeQr?: boolean }) =>
    api.patch<PaymentMethod>(`${B}/payment-methods/${seg(id)}`, methodForm(f)).then((r) => r.data),
  deleteMethod: (id: string) => api.delete(`${B}/payment-methods/${seg(id)}`).then(() => undefined),
  qr: (id: string) => api.get<Blob>(`${B}/payment-methods/${seg(id)}/qr`, { responseType: "blob" }).then((r) => r.data),
};
