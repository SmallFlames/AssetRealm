// 地址探测接口封装：探测由后端发 ICMP。目标可以是用户敲的 CIDR（不局限于已登记的规划），
// 也可以是页面上点选的网段标签（那条规划自己的可分配范围）
import { req } from "@/lib/client";

export type ScanState = "occupied" | "conflict" | "zombie" | "free";
export type SegVerdict = "ok" | "unreachable" | "unproven";

export interface NetVerdict {
  cidr: string;
  purpose: string | null;
  // 这条网段是不是库里登记过的规划：没登记过的本轮结论只在这一次的响应里，库里没有留档位置
  registered: boolean;
  range_text: string;
  verdict: SegVerdict;
  addresses: number;
  stored: number;
  witnesses: string[];
  counts: Record<ScanState, number>;
  inconclusive: number;
  note: string;
}

export interface AssetRef {
  name: string;
  // 键是台账的契约值（team/personal），中文用 lib/ledger.ts 的 OWNER_TYPE 映射，这里不另存一份
  owner_type: string | null;
  owner: string | null;
  purpose: string | null;
}

export interface ScanRow {
  ip: string;
  state: ScanState;
  mac: string | null;
  // 空清单 = 台账没登记这枚地址；多于一台就逐行列，不塞进一格
  assets: AssetRef[];
  last_seen_at: string | null;
  row_batch_id: string;
}

export interface ScanResults {
  scanned_at: string | null;
  batch_id: string | null;
  total: number;
  counts: Record<ScanState, number>;
  stale: number;
  rows: ScanRow[];
}

export interface ScanResult {
  batch_id: string;
  started_at: string;
  elapsed_sec: number;
  verdicts: NetVerdict[];
  totals: Record<ScanState, number> & { addresses: number; inconclusive: number };
  // 本轮这一条（或几条）网段的行，由这次探测直接算出来：自由网段在库里可能没有留档位置，
  // 让页面再回 GET /scan/results 读一次就会读到空表，等于把刚测出来的结果丢掉
  results: ScanResults;
}

export interface ScanSummary {
  scanned: boolean;
  scanned_at: string | null;
  batch_id: string | null;
  segments: SummarySeg[];
  totals: Record<ScanState, number>;
}

export interface SummarySeg {
  id: number;
  cidr: string;
  purpose: string | null;
  color: string | null;
  scanned_at: string | null;
  batch_id: string | null;
  addresses: number;
  counts: Record<ScanState, number>;
}

export interface ScanSchedule {
  configured: boolean;
  enabled: boolean;
  // 频率是 crontab 五段表达式，键与语义都由后端 `app/cron.py` 定，这里不解释它
  cron: string | null;
  // 接下来三次的时刻，后端按本机时区算好下发：前端不许自己推
  next_runs: string[];
  // 定时扫哪几条规划——网段规划里的内部编号，空清单 = 全部启用网段；页面认的是它们的标签分类
  segment_ids: number[];
  // 与 segment_ids 同序的标签，由后端现读：库里不存副本，标签改了名这里跟着改，不会报旧名
  labels: string[];
  updated_by: string | null;
  updated_at: string | null;
}

// 探测目标有三种，可以并存：点选的规划条目（各扫自己的可分配范围）、自己敲的 CIDR（整段，
// 不要求登记过）、两者都不给 = 全部启用规划。留空串就是"没填"，不是"一条读不出来的网段"
export const runScan = (t: { cidr: string | null; segment_ids: number[] }) =>
  req<ScanResult>("/scan", { method: "POST", body: JSON.stringify(t) });

// 库里读到的历史：只有落在已登记规划范围内的地址有档，没登记过的网段这里读回来是空的，
// 刚扫完那一轮用的是 POST /scan 响应里的同一份行，不回这里读
export const fetchScanResults = (cidr: string | null, limit = 2000) =>
  req<ScanResults>(
    `/scan/results?limit=${limit}${cidr ? `&cidr=${encodeURIComponent(cidr)}` : ""}`
  );

export const fetchScanSummary = () => req<ScanSummary>("/scan/summary");

// 顶部两张风险卡的一手数：判据是「有应答却没登记 = 冲突风险、登了记却叫不应 = 僵尸 IP」。
// 台账按今天这份现算，所以他在台账里补完登记这个数当场就降，不必再扫一轮
export interface ScanRisk {
  // 库里一条实扫结论都没有：页面画「—」并写「尚未实扫」，不许用 0 冒充"没有冲突"
  scanned: boolean;
  scanned_at: string | null;
  // 按地址去重后有结论的枚数——同一条 CIDR 挂着两条规划也不会数两遍
  addresses: number;
  conflict: number;
  zombie: number;
}

export const fetchScanRisk = () => req<ScanRisk>("/scan/risk");

// 定时扫描配置：这一版仍然只把配置存下来
export const fetchSchedule = () => req<ScanSchedule>("/scan/schedule");

export const saveSchedule = (s: {
  enabled: boolean;
  cron: string;
  segment_ids: number[];
}) => req<ScanSchedule>("/scan/schedule", { method: "PUT", body: JSON.stringify(s) });

export const STATE_LABEL: Record<ScanState, string> = {
  occupied: "在用",
  conflict: "未登记占用",
  zombie: "登记但未响应",
  free: "空闲",
};

// 一段本轮的判定：ok 才落库；unreachable/unproven 一行都不写，页面必须把话说清
export const VERDICT_LABEL: Record<SegVerdict, string> = {
  ok: "已实扫",
  unreachable: "本轮测不出",
  unproven: "无从判断",
};

// 「测不出」是这一轮最要紧的一条信息，画得比「已实扫」醒目，不许和绿档混成一片
export const verdictChip = (v: SegVerdict) =>
  v === "ok"
    ? "border-emerald-200 bg-emerald-50 text-emerald-700"
    : "border-amber-300 bg-amber-50 text-amber-800";

export const stateChip = (s: ScanState) =>
  s === "occupied"
    ? "border-emerald-200 bg-emerald-50 text-emerald-700"
    : s === "conflict"
      ? "border-rose-200 bg-rose-50 text-rose-700"
      : s === "zombie"
        ? "border-orange-200 bg-orange-50 text-orange-700"
        : "border-sky-200 bg-sky-50 text-sky-700";
