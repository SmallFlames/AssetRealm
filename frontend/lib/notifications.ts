import { req } from "@/lib/client";

export type NotifyKind = "alert" | "due" | "recycle" | "todo";
export type NotifyState = "open" | "claimed" | "resolved" | "closed";
export type EmailStatus = "queued" | "sending" | "sent" | "failed" | "blocked" | "skipped";

export interface NotifyItem {
  id: number;
  kind: NotifyKind;
  kind_label: string;
  severity: "critical" | "high" | "medium" | "low";
  title: string;
  detail: string | null;
  target: string | null;
  vm_id: number | null;
  occurred_at: string | null;
  state: NotifyState;
  origin: "live" | "cutover";
  read: boolean;
  claimed_by: string | null;
  claimed_at: string | null;
  email_status: EmailStatus | null;
}

export interface NotifyCounts {
  total: number;
  unread: number;
  by_kind: Record<NotifyKind, number>;
  by_state: Record<NotifyState, number>;
  email_by_status: Record<EmailStatus, number>;
}

export interface NotifyPagination { offset: number; limit: number; total: number; has_more: boolean; }
// station_enabled 为 false 时，counts/items 都是后端刻意清空的空态——不是"没有通知"，
// 是"站内通知开关关了，这一页没在给你算"。邮件渠道走独立判据，不受这枚开关影响。
export interface NotifyPage { counts: NotifyCounts; pagination: NotifyPagination; items: NotifyItem[]; station_enabled: boolean; can_manage: boolean; }

export interface NotifyRecipient {
  name: string;
  email: string | null;
  role: "system_group" | "owner";
  is_current_owner?: boolean | null;
  read_at: string | null;
  acknowledged_at: string | null;
  email_status: EmailStatus | null;
  email_error: string | null;
  email_deliveries: NotifyEmailDelivery[];
}

export interface NotifyEmailDelivery {
  purpose: "initial" | "reminder";
  status: EmailStatus;
  error: string | null;
  batch_id: string | null;
  attempts: number;
  sent_at: string | null;
  created_at: string | null;
  remind_cycle: number | null;
  remind_sequence: number | null;
}

export interface NotifyAction {
  action: "created" | "read" | "acknowledged" | "claimed" | "resolved" | "closed" | "comment" | "reminded" | "condition_cleared" | "unclaimed" | "recipient_synced" | "manual_delivery";
  actor: string;
  note: string | null;
  at: string;
}

export interface NotifyDetail { item: NotifyItem; can_manage: boolean; can_acknowledge: boolean; can_close: boolean; recipients: NotifyRecipient[]; actions: NotifyAction[]; }

export interface NotifySummary {
  unread: number;
  unread_by_kind: Record<NotifyKind, number>;
  station_enabled: boolean;
  email_ready: boolean;
}

export interface NotifyQuery { kind?: NotifyKind; unread?: boolean; state?: NotifyState; offset?: number; }

function queryString(query: NotifyQuery) {
  const params = new URLSearchParams();
  if (query.kind) params.set("kind", query.kind);
  if (query.unread !== undefined) params.set("unread", String(query.unread));
  if (query.state) params.set("state", query.state);
  if (query.offset) params.set("offset", String(query.offset));
  const text = params.toString();
  return text ? `?${text}` : "";
}

export const fetchNotifications = (query: NotifyQuery = {}) => req<NotifyPage>(`/notifications${queryString(query)}`);
export const fetchNotifySummary = () => req<NotifySummary>("/notifications/summary");
export const fetchNotificationDetail = (id: number) => req<NotifyDetail>(`/notifications/${id}`);
export const manualDeliverNotify = (id: number) => req<{ ok: boolean; recipient_count: number }>(`/notifications/${id}/manual-delivery`, { method: "POST" });

type NotifyChanged = () => void;
const listeners = new Set<NotifyChanged>();

export const onNotifyChanged = (cb: NotifyChanged) => {
  listeners.add(cb);
  return () => void listeners.delete(cb);
};

function changed() { listeners.forEach(cb => cb()); }

export const markNotifyRead = async (id: number) => {
  const value = await req<{ ok: boolean }>(`/notifications/${id}/read`, { method: "POST" });
  changed();
  return value;
};

export const acknowledgeNotify = async (id: number, note?: string) => {
  const value = await req<{ ok: boolean }>(`/notifications/${id}/acknowledge`, { method: "POST", body: JSON.stringify({ note }) });
  changed();
  return value;
};

export const claimNotify = async (id: number, note?: string) => {
  const value = await req<{ ok: boolean }>(`/notifications/${id}/claim`, { method: "POST", body: JSON.stringify({ note }) });
  changed();
  return value;
};

export const closeNotify = async (id: number, note: string) => {
  const value = await req<{ ok: boolean }>(`/notifications/${id}/close`, { method: "POST", body: JSON.stringify({ note }) });
  changed();
  return value;
};

export const commentNotify = async (id: number, note: string) => {
  const value = await req<{ ok: boolean }>(`/notifications/${id}/comments`, { method: "POST", body: JSON.stringify({ note }) });
  changed();
  return value;
};
