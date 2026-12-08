// 数据源（PVE 主机）接口封装：密码只在写入那一刻出现，读取路径永远拿不到。
import { req } from "@/lib/client";

export type HostStatus = "connected" | "failed" | "unverified" | "disabled";

export interface HostRow {
  id: number;
  name: string;
  api_addr: string;
  port: number;
  realm: string;
  account: string;
  status: HostStatus;
  pve_version: string | null;
  last_sync_at: string | null;
  last_probe_at: string | null;
  last_error: string | null;
  vm_count: number;
  note: string | null;
}

export interface HostPayload {
  name: string;
  api_addr: string;
  port: number;
  realm: string;
  account: string;
  // 编辑时留空表示沿用库里的密文
  password: string;
  note: string | null;
}

export interface ProbeResult {
  ok: boolean;
  version: string | null;
  node_count: number;
  online_count: number;
  vm_count: number;
  error: string | null;
}

export const fetchHosts = () => req<HostRow[]>("/pve/hosts");
export const createHost = (body: HostPayload) =>
  req<HostRow>("/pve/hosts", { method: "POST", body: JSON.stringify(body) });
export const updateHost = (id: number, body: HostPayload) =>
  req<HostRow>(`/pve/hosts/${id}`, { method: "PUT", body: JSON.stringify(body) });
export const setHostEnabled = (id: number, enabled: boolean) =>
  req<HostRow>(`/pve/hosts/${id}`, { method: "PATCH", body: JSON.stringify({ enabled }) });
export const deleteHost = (id: number) =>
  req<{ ok: boolean; name: string }>(`/pve/hosts/${id}`, { method: "DELETE" });
// 已入库主机的真机探测：结论写回状态列，失败原因走 last_error
export const testHost = (id: number) => req<HostRow>(`/pve/hosts/${id}/test`, { method: "POST" });
// 保存前的即席测试：只回答通不通，不写库
export const probeHost = (body: Omit<HostPayload, "name" | "note">) =>
  req<ProbeResult>("/pve/hosts/probe", { method: "POST", body: JSON.stringify(body) });
