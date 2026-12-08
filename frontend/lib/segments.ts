// 网段规划接口封装：占用数由后端按台账 vms.ip 实时算，前端不自己数
import { req } from "@/lib/client";

export interface SegmentRow {
  id: number;
  cidr: string;
  mask: string;
  vlan_id: number | null;
  gateway: string | null;
  alloc_start: string | null;
  alloc_end: string | null;
  purpose: string | null;
  color: string | null;
  node_hint: string | null;
  status: number;
  note: string | null;
  allocatable: number;
  used: number;
  free: number;
  // 特殊 IP 两份清单：补录在可分配范围之外、移除在范围之内。清单短，列表接口一起给
  added_ips: string[];
  removed_ips: string[];
}

export interface SegmentPayload {
  cidr: string;
  vlan_id: number | null;
  gateway: string | null;
  alloc_start: string | null;
  alloc_end: string | null;
  purpose: string | null;
  color: string | null;
  node_hint: string | null;
  note: string | null;
}

export const fetchSegments = () => req<SegmentRow[]>("/segments");
export const createSegment = (body: SegmentPayload) =>
  req<SegmentRow>("/segments", { method: "POST", body: JSON.stringify(body) });
export const updateSegment = (id: number, body: SegmentPayload) =>
  req<SegmentRow>(`/segments/${id}`, { method: "PUT", body: JSON.stringify(body) });
export const setSegmentEnabled = (id: number, enabled: boolean) =>
  req<SegmentRow>(`/segments/${id}`, { method: "PATCH", body: JSON.stringify({ enabled }) });
export const deleteSegment = (id: number) =>
  req<{ ok: boolean; cidr: string; scan_rows: number }>(`/segments/${id}`, { method: "DELETE" });

// 特殊 IP 整份替换：小弹窗只提交这两份清单，不跟着主表单把 CIDR、标签重发一遍
export const saveIpOverrides = (id: number, addedIps: string[], removedIps: string[]) =>
  req<SegmentRow>(`/segments/${id}/ip-overrides`, {
    method: "PUT",
    body: JSON.stringify({ added_ips: addedIps, removed_ips: removedIps }),
  });

// 地址探测页的数据源：可用 IP 池与网段概览，allocatable/used/free 与上面的 SegmentRow 同源
export interface PoolRow {
  id: number;
  cidr: string;
  mask: string;
  vlan_id: number | null;
  gateway: string | null;
  purpose: string | null;
  color: string | null;
  node_hint: string | null;
  alloc_start: string | null;
  alloc_end: string | null;
  enabled: boolean;
  allocatable: number;
  used: number;
  free_total: number;
  free_ips: string[];
  truncated: boolean;
}

export const fetchPools = () => req<PoolRow[]>("/segments/pools");

// "复制全部"专用：这条不设上限，池卡仅展示少量预览地址
export interface PoolFreeIps {
  id: number;
  cidr: string;
  purpose: string | null;
  alloc_start: string | null;
  alloc_end: string | null;
  total: number;
  ips: string[];
}

export const fetchPoolFreeIps = (id: number) => req<PoolFreeIps>(`/segments/${id}/free-ips`);
