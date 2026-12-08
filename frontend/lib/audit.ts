// 审计日志接口封装。库里的 event_type 记的是「谁动的手」，页面四档记的是「发生了什么事」，
// 归类只在后端一处完成（app/audit.py 的 _TYPE_CASE），这里不抄第二份判据。
import { req } from "@/lib/client";

// 一条留痕。字段名沿用后端下发的对外形状，时间已经是 "YYYY-MM-DD HH:MM:SS"
export interface AuditEvent {
  id: number;
  time: string;
  // 类型文字由接口下发，新增一档不改这里
  type: string;
  // 密码访问这类动作型留痕才有；形如「查看明文」「复制到剪贴板」
  action: string | null;
  // 变更当时台账上的主 IP，不是这台机器的现值
  ip: string;
  // 地址为空的原因：已注销 / 登记时未填，两种空是两回事
  ip_note: string | null;
  name: string;
  node: string;
  vmid: number | null;
  field: string;
  from: string | null;
  to: string | null;
  operator: string;
  role: string | null;
  // 台账行已注销（vm_id 已置空），快照之外再无出处
  gone: boolean;
  // 新版审计接口会逐步补齐这些派生字段；保留 optional 以兼容仍在升级中的服务端。
  category?: "access" | "operation" | "asset" | "system";
  category_label?: string;
  event_name?: string;
  summary?: string | null;
  source?: string | null;
  source_label?: string | null;
  result?: string | null;
  result_label?: string | null;
  operator_ip?: string | null;
  client?: string | null;
  target?: {
    kind?: string;
    kind_label?: string;
    title?: string | null;
    node?: string | null;
    vmid?: number | null;
    ip?: string;
  };
  task?: {
    job_key?: string | null;
    run_id?: string | null;
    fired_by?: string | null;
    started_at?: string | null;
    finished_at?: string | null;
    duration_ms?: number | null;
    rows_written?: number | null;
    error?: string | null;
  } | null;
}

export interface AuditEvents {
  total: number;
  items: AuditEvent[];
  stats?: { total: number; categories: { key: string; label: string; count: number }[] };
  kpi: {
    total: number;
    types: Record<string, number>;
    first_at: string | null;
    last_at: string | null;
  };
  facets: { types: string[]; cards: string[]; operators: string[]; types_by_category?: Record<string, { type: string; count: number }[]> };
}

export interface AuditGroup {
  // 一行一台机器：数据源 + 节点 + VMID 才是那把钥匙，手动登记的机器没有数据源（null）
  source_host_id: number | null;
  vmid: number | null;
  node: string | null;
  count: number;
  last: string;
  ip: string;
  // 整组留痕都没有地址时的成因，和单条事件同一套措辞
  ip_note: string | null;
  types: string[];
  name: string;
  last_event: AuditEvent | null;
}

// 页面上那排筛选的共用入参：时间精确到秒，两端都可以不给（不给 = 那一侧不限）
export interface AuditFilter {
  categories?: string[];
  source?: string;
  result?: string;
  target_kind?: string;
  types?: string[];
  operator?: string;
  q?: string;
  from?: string;
  to?: string;
  limit?: number;
  offset?: number;
}

const filterParams = (f: AuditFilter) => {
  const p = new URLSearchParams();
  if (f.categories?.length) p.set("categories", f.categories.join(","));
  if (f.source) p.set("source", f.source);
  if (f.result) p.set("result", f.result);
  if (f.target_kind) p.set("target_kind", f.target_kind);
  if (f.types && f.types.length) p.set("types", f.types.join(","));
  if (f.operator) p.set("operator", f.operator);
  if (f.q) p.set("q", f.q);
  if (f.from) p.set("from", f.from);
  if (f.to) p.set("to", f.to);
  p.set("limit", String(f.limit ?? 40));
  p.set("offset", String(f.offset ?? 0));
  return p;
};

export const fetchEvents = (f: AuditFilter) =>
  req<AuditEvents>(`/audit/events?${filterParams(f)}`);

// 聚合那一页没有「操作者」这一维（接口也不收），所以入参形状上就把它排除掉
export const fetchByVm = (f: Omit<AuditFilter, "operator">) =>
  req<{ total: number; groups: AuditGroup[] }>(`/audit/by-vm?${filterParams(f)}`);

// 导出走纯文本下载，不在这里解析：from/to 精确到秒，档位不给就是全部
export const exportLog = (f: { from: string; to: string; types?: string[] }) => {
  const p = new URLSearchParams({ from: f.from, to: f.to });
  if (f.types && f.types.length) p.set("types", f.types.join(","));
  return p.toString();
};
