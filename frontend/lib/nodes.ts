// 物理机面板接口封装：一台机器 = 一个数据源里的一个节点，节点名跨集群会重复，
// 所以身份是 (source_host_id, node) 这一对。数值为 null 表示这一轮没读到，
// 不是 0——把没采到画成 0% 使用率比留白更容易骗人。
import { req } from "@/lib/client";

export interface StoragePool {
  name: string;
  stype: string;
  content: string;
  total_bytes: number;
  used_bytes: number;
  avail_bytes: number;
  active: boolean;
  enabled: boolean;
}

export interface NicPort {
  iface: string;
  ntype: string;
  active: boolean;
}

// 物理网口的链路结论，来自 SSH 读 /sys/class/net/<口>/speed（PVE API 不给这一项）。
// speed_mbps 为 null = 这个口读不出速率，现场几乎都是没插线（down）。
export interface HwNic {
  iface: string;
  up: boolean;
  speed_mbps: number | null;
}

export interface NodeRow {
  source_host_id: number;
  source_host_name: string;
  api_addr: string;
  host_status: "connected" | "failed" | "unverified" | "disabled";
  from_cache: boolean;
  collected_at: string;
  node: string | null;
  node_status: string;
  pve_version: string | null;
  kernel: string | null;
  cpu_model: string | null;
  cpu_sockets: number | null;
  cpu_cores: number | null;
  cpu_threads: number | null;
  cpu_mhz: string | null;
  cpu_pct: number | null;
  loadavg: [number, number, number] | null;
  mem_used: number | null;
  mem_total: number | null;
  swap_used: number | null;
  swap_total: number | null;
  rootfs_used: number | null;
  rootfs_total: number | null;
  uptime_sec: number | null;
  netin_bps: number | null;
  netout_bps: number | null;
  cpu_history: number[];
  storages: StoragePool[];
  nics: NicPort[];
  rrd_time: number | null;
  error: string | null;
  // 这三项来自 SSH 读 sysfs，不走 PVE 接口；hw_error 与上面的 error 是两条独立通道，
  // SSH 读不到不会让这一台被顶部聚合剔除
  hw_model: string | null;
  hw_links: HwNic[];
  hw_error: string | null;
}

// refresh=true 绕开后端 60 秒缓存，重连管理口现读一遍
export const fetchNodes = (refresh = false) =>
  req<NodeRow[]>(`/nodes${refresh ? "?refresh=1" : ""}`);

// 一台机器的稳定标识：数据源 id + 节点名（读不到节点清单时用地址顶上）
export const nodeKey = (n: NodeRow) => `${n.source_host_id}/${n.node ?? n.api_addr}`;

// 「关注存储」清单：全站共用一份，住在 node_storage_focus 而不是浏览器里
// （后端 app/nodes.py，键 `<数据源 id>/<节点名>` 与上面 nodeKey 同一对值）。
// 键不在结果里 = 自动选择；空数组 = 明确一个都不关注。
export const fetchStorageFocus = () => req<Record<string, string[]>>("/nodes/storage-focus");
export const saveStorageFocus = (sourceHostId: number, node: string, storages: string[] | null) =>
  req<Record<string, string[]>>("/nodes/storage-focus", {
    method: "PUT", body: JSON.stringify({ source_host_id: sourceHostId, node, storages }),
  });

const _GIB = 1024 ** 3;
const _TIB = 1024 ** 4;

/** 字节 → 人类可读；没读到就返回破折号，不返回 "0 GB"。 */
export function humanBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return "—";
  if (bytes >= _TIB) return `${(bytes / _TIB).toFixed(1)} TB`;
  if (bytes >= _GIB) return `${Math.round(bytes / _GIB)} GB`;
  return `${Math.round(bytes / (1024 * 1024))} MB`;
}

/** 百分比：分母为 0 或缺值都算未知，返回 null 让界面写"数据源未读到"。 */
export function ratioPct(used: number | null, total: number | null): number | null {
  if (!total || used === null || used === undefined) return null;
  return Math.round((used / total) * 1000) / 10;
}

/** 采样时刻：后端给的是本次快照的服务器时间字符串，界面只取到秒。 */
export function clockOf(iso: string): string {
  const m = /\d{2}:\d{2}:\d{2}$/.exec(iso || "");
  return m ? m[0] : iso || "—";
}
