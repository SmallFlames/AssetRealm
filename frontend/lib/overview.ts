// 总览页接口层。判据全在后端一处（backend/app/overview.py），这里只翻显示、不再数一遍：
// 地址那几格来自 `app/segments` 的池子算式，规模曲线由审计留痕回推，节点按（数据源, 节点）成组。
// 所以这一页的「已登记 IP」与网段规划页必然同数，「纳管虚拟机」与台账页的行数必然同数。
import { req } from "@/lib/client";

export interface NodeRow {
  source_host_id: number | null;
  source_host_name: string | null;
  node: string;
  vms: number;
  // 最近一次被同步确认存在的时刻；null = 台账上这个节点的机器从没同步见过
  last_seen_at: string | null;
  // 「在线」的真实判据是「最近两个同步周期内同步仍读到」，库里没有节点心跳
  seen: boolean;
}

export interface NodeSummary {
  total: number;
  seen: number;
  sources: number;
  connected: number;
  last_sync_at: string | null;
  period_minutes: number;
  items: NodeRow[];
  note: string;
}

export interface PowerSummary {
  total: number;
  running: number;
  stopped: number;
  // 数据源上已读不到：这一档的电源值是最后一次同步留下的，不算当前状态
  unseen: number;
  unseen_note: string;
}

export interface EnvRow {
  // null = 台账上还没登记资产标签
  key: string | null;
  label: string;
  count: number;
}

export interface AddressGroup {
  name: string;
  segments: number;
  planned: number;
  registered: number;
}

export interface AddressSummary {
  segments: number;
  disabled_segments: number;
  planned: number;
  registered: number;
  free: number;
  // 台账上有、但不落在任何启用中规划范围内的地址数
  off_plan: number;
  groups: AddressGroup[];
}

export interface GrowthPoint {
  day: string;
  // null = 那一天早于留痕覆盖起点，无从还原，曲线就不画这个点
  total: number | null;
  added: number;
  removed: number;
}

export interface GrowthSummary {
  days: GrowthPoint[];
  added: number;
  removed: number;
  net: number;
  start_total: number | null;
  end_total: number;
  covered_from: string | null;
  window_days: number;
}

export interface Overview {
  sampled_at: string;
  assets: number;
  nodes: NodeSummary;
  power: PowerSummary;
  environments: EnvRow[];
  addresses: AddressSummary;
  growth: GrowthSummary;
  // 「资源运行态势」本轮没接真数——这句话由接口说，页面不自己判，否则两处措辞会分家
  resources_ready: boolean;
  resources_note: string;
}

export function fetchOverview(): Promise<Overview> {
  return req<Overview>("/overview");
}
