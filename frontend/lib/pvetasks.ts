// 数据源操作流接口封装：读的是 PVE 管理口上的任务记录，一条都不落库。
// 与 lib/audit.ts 是两条独立证据链（那边记平台账号改台账，这边记 PVE 账号动手），
// 所以筛选参数各走各的，不共用同一份。
import { req } from "@/lib/client";

export interface PveTaskRow {
  source_host_id: number;
  source_host_name: string;
  node: string | null;
  upid: string;
  type_key: string | null;
  // 「说明」的人话名由后端一处给（app/pvetasks.py 的 _TYPE_LABELS），这里不抄第二份
  type_label: string | null;
  vmid: number | null;
  // 台账按 (数据源, VMID) 现配的名字；配不上是 null，页面写「台账未登记」。
  // 这里没有 IP：PVE 的任务只带 VMID，台账主 IP 是现值不是任务当时的地址
  vm_name: string | null;
  pve_user: string | null;
  status: string | null;
  // ok / failed / running 三档：running 是 PVE 既没给 status 也没给 endtime 的那一条
  state: "ok" | "failed" | "running";
  ok: boolean;
  started_at: string | null;
  ended_at: string | null;
  duration_sec: number | null;
}

export interface PveSource {
  source_host_id: number;
  source_host_name: string;
  node: string | null;
  ok: boolean;
  error: string | null;
  count: number;
}

export interface PveTaskPage {
  rows: PveTaskRow[];
  total: number;
  scanned: number;
  truncated: boolean;
  collected_at: string;
  from_cache: boolean;
  sources: PveSource[];
  facets: { types: { key: string; label: string; count: number }[] };
}

export interface PveTaskFilter {
  types?: string[];
  sources?: number[];
  state?: string;
  q?: string;
  from?: string;
  to?: string;
  limit?: number;
  offset?: number;
  refresh?: boolean;
}

const paramsOf = (f: PveTaskFilter) => {
  const p = new URLSearchParams();
  if (f.types && f.types.length) p.set("types", f.types.join(","));
  if (f.sources && f.sources.length) p.set("source", f.sources.join(","));
  if (f.state && f.state !== "all") p.set("state", f.state);
  if (f.q) p.set("q", f.q);
  if (f.from) p.set("from", f.from);
  if (f.to) p.set("to", f.to);
  p.set("limit", String(f.limit ?? 40));
  p.set("offset", String(f.offset ?? 0));
  if (f.refresh) p.set("refresh", "1");
  return p;
};

export const fetchPveTasks = (f: PveTaskFilter) =>
  req<PveTaskPage>(`/pve-tasks?${paramsOf(f)}`);
