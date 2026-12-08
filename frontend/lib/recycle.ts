// 回收清单接口封装。
// 「凭哪条判据进清单」与「超期天数」都在后端一处（backend/app/recycle.py），
// 这里只翻显示，不自己数天数——页面写的超期天数和库里判的要同源。
import { req } from "@/lib/client";
import type { LivenessKey } from "@/lib/liveness";

// 任务书口径：进清单只有两条路——人工标记、已到期（无主资产不进清单）
export type OriginKey = "manual" | "expired";
export type DisposeKey = "pending" | "disposed" | "cancelled";

export interface RecycleRow {
  // null = 这一行由判据现算（已到期），库里还没有对应条目
  id: number | null;
  vm_id: number | null;
  // 台账记录还在不在：注销过的机器只剩条目自身与快照
  live: boolean;
  name: string | null;
  node: string | null;
  vmid: number | null;
  ip: string | null;
  asset_status: string | null;
  asset_status_label: string | null;
  // 存活结论与台账、存活检测页同一只判据（backend/app/liveness.py::liveness_of）
  liveness: LivenessKey | null;
  liveness_label: string;
  origin: OriginKey;
  origin_label: string;
  application_reason: string | null;
  workflow_stage: "management_review" | "physical_disposal" | "closed" | null;
  ownerless: boolean;
  owner_object: string | null;
  owner_name: string | null;
  env_label: string | null;
  expiry_date: string | null;
  // 只为了「长期」那一档的空到期日措辞，与台账同一句
  plan_duration: string | null;
  // 只在真过了期时给天数；没到期是 null，页面画「—」
  overdue_days: number | null;
  marked_by_name: string | null;
  marked_at: string | null;
  deadline: string | null;
  overdue_deadline: boolean;
  dispose_state: DisposeKey | null;
  dispose_state_label: string | null;
  disposed_by_name: string | null;
  disposed_at: string | null;
  dispose_note: string | null;
}

export interface RecycleSummary {
  total: number;
  pending: number;
  disposed: number;
  cancelled: number;
  expired: number;
  ownerless: number;
  manual: number;
}

export interface RecyclePage {
  can_manage: boolean;
  summary: RecycleSummary;
  items: RecycleRow[];
  // 处置期限天数读自系统设置；null 就是没配
  deadline_days: number | null;
  today: string;
}

export interface ExtendResult {
  ok: boolean;
  // 新日期仍早于今天时这台机器还留在清单上（仍算到期）；晚于今天则自动退出
  stays: boolean;
  expiry_date: string;
}

export interface BatchItemResult {
  vm_id: number;
  ok: boolean;
  error: string | null;
}

export interface BatchDisposeResult {
  total: number;
  succeeded: number;
  failed: number;
  results: BatchItemResult[];
}

// 备注上限与后端 _NOTE_MAX 一致：输入框直接封住，别等提交才告诉用户超了
export const NOTE_MAX = 200;

export const fetchRecycle = () => req<RecyclePage>("/recycle");
export const fetchRecyclePermissions = () => req<{can_apply: boolean; can_manage: boolean}>("/recycle/permissions");
export const fetchRecycleApplication = (vmId: number) => req<RecycleRow | null>(`/recycle/vms/${vmId}/application`);
export const requestRecycle = (vm_id: number, note: string) => req<RecycleRow>("/recycle/items", { method: "POST", body: JSON.stringify({ vm_id, note }) });
// 判据现算那一档没有落库条目，确认已处置时当场补一条
export const disposeDerived = (vm_id: number, note?: string | null) =>
  req<RecycleRow>("/recycle/dispose", {
    method: "POST",
    body: JSON.stringify({ vm_id, note: note || null }),
  });
// 待处置条目的两个出口：确认已处置（台账置已回收）、取消申请（台账不动）
const actItem = (id: number, action: "dispose" | "cancel", note?: string | null) =>
  req<RecycleRow>(`/recycle/items/${id}`, {
    method: "PATCH",
    body: JSON.stringify({ action, note: note || null }),
  });

export const disposeItem = (id: number, note?: string | null) => actItem(id, "dispose", note);
export const cancelItem = (id: number, note?: string | null) => actItem(id, "cancel", note);
// 延期：改台账的到期日期。新日期早于今天仍留在清单（仍算到期），晚于今天自动退出；
// 人工标记的待处置条目在退出时取消（申请作废），台账资产状态不动
export const extendItem = (vm_id: number, expiry_date: string) =>
  req<ExtendResult>("/recycle/extend", {
    method: "POST",
    body: JSON.stringify({ vm_id, expiry_date }),
  });
// 批量确认已处置：逐台独立事务，部分失败逐台报，不把失败的机器标成已闭环
export const batchDispose = (vm_ids: number[], note?: string | null) =>
  req<BatchDisposeResult>("/recycle/batch-dispose", {
    method: "POST",
    body: JSON.stringify({ vm_ids, note: note || null }),
  });
