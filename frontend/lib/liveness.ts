// 存活检测接口封装。
// 「这台机器此刻算什么」只有一份判据，在后端 `backend/app/liveness.py::liveness_of`——
// 这里既不重算也不补一档，页面只把后端下发的 key 与 label 涂色。
import { req } from "@/lib/client";

export type LivenessKey =
  | "login_ok"
  | "auth_failed"
  | "unreachable"
  | "key_changed"
  | "auth_timeout"
  | "powered_off"
  | "unprobed"
  | "unregistered"
  | "no_ledger"
  // 已回收：只在台账那一列出现，探测早已停止，不画结论
  | "recycled";

export interface LivenessKpi {
  total: number;
  login_ok: number;
  offline: number;
  unregistered: number;
  auth_failed: number;
  unreachable: number;
  key_changed: number;
  auth_timeout: number;
  powered_off: number;
  unprobed: number;
  provable: number;
}

export interface LivenessRow {
  id: number;
  vmid: number;
  // 后端 `node: str` / `power_state: str` 非空列，台账行必有值——别在这里放宽成 null，
  // 放宽了页面就得给一个压根不存在的空档写分支
  node: string;
  name: string | null;
  source_host: string | null;
  ip: string | null;
  power_state: string;
  liveness: LivenessKey;
  liveness_label: string;
  // 只有拆出来的那两档（密钥变更 / 认证超时）后端才给成因，其余为空
  reason: string | null;
  pwd_checked_at: string | null;
}

export interface LivenessPage {
  kpi: LivenessKpi;
  // 只含有登记口令的那些；没口令的那些在第四张卡上计数，一个字不少
  rows: LivenessRow[];
  checked_at: string | null;
  synced_at: string | null;
  probed_at: string | null;
}

export interface HistoryRow {
  id: number;
  vm_id: number;
  vm_name: string | null;
  node: string | null;
  vmid: number;
  ip: string | null;
  status: string;
  reason: string | null;
  message: string | null;
  pve_power: string | null;
  prev_check: string | null;
  baseline: boolean;
  elapsed_ms: number | null;
  checked_at: string | null;
}

export interface HistoryPage {
  rows: HistoryRow[];
  total: number;
}

export const fetchLiveness = () => req<LivenessPage>("/liveness");

export const fetchHistory = (vm_id?: number | null) =>
  req<HistoryPage>(`/liveness/history${vm_id ? `?vm_id=${vm_id}` : ""}`);
