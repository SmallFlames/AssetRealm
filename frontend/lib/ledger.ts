// 虚拟机台账接口封装。台账的中文口径只在这里翻译一次，页面拿到的枚举键与后端 vms 表一致。
import { req } from "@/lib/client";
import type { LivenessKey } from "@/lib/liveness";

// 一条附加地址：地址 + 它是干什么用的。主 IP 不走这个结构（它固定显示「主IP」，不给选）
export interface IpEntry {
  ip: string;
  label: string | null;
}

// 地址标签的可选值与后端 IP_LABELS 同一组文字；一台机器最多 MAX_IPS 个地址（含主 IP）
export const IP_LABELS = ["业务IP", "管理IP", "存储IP", "日志IP", "心跳IP", "带外IP", "其他IP"];
// 附加地址的标签没有"未设置"这一态：新加的一行与库里的空标签都按「其他IP」这条口径摆
export const DEFAULT_IP_LABEL = "其他IP";
export const MAIN_IP_LABEL = "主IP";
export const MAX_IPS = 7;

export interface VmRow {
  id: number;
  vmid: number;
  node: string;
  source_host_id: number | null;
  source_host: string | null;
  // 建档来源：sync=同步从数据源带回，manual=人工手动登记一台不在任何数据源里的机器。
  // 手动行没有数据源、VMID 恒为 0，也不参与同步的节点+VMID 认领
  record_source: "sync" | "manual";
  name: string;
  cpu: number;
  memory_mb: number;
  disk_gb: number;
  power_state: "running" | "stopped";
  ip: string | null;
  // 主网卡 MAC：同步逐台读虚拟机配置得到，读不到就是空，人工编辑碰不到这一栏
  mac: string | null;
  // 网络归属：后端拿主 IP 与网段规划现算的，库里没有这一栏（改了 IP 归属就得跟着变）。
  // pool = 命中某条规划的可分配范围，label 是那条的标签分类、color 是那条的配色；
  // cidr（在这段地址里却没占池子）与 outside（不在任何已登记网段）都判不出属于哪个网络，
  // label 统一是"未知网络"、color 留空，为什么判不出写在 note 里；empty/invalid 没有可判的地址，label 为 null
  net_kind: "pool" | "cidr" | "outside" | "empty" | "invalid";
  net_label: string | null;
  net_color: string | null;
  net_note: string | null;
  // 主 IP 之外的附加网卡地址，一条一个、各带一个地址标签；列表页默认只显示主 IP
  extra_ips: IpEntry[];
  ip_source: string | null;
  created_at_pve: string | null;
  owner_type: string | null;
  owner_object: string | null;
  owner_user_id: number | null;
  owner_user: string | null;
  env: string | null;
  importance: string | null;
  purpose: string | null;
  remark: string | null;
  plan_duration: string | null;
  expiry_date: string | null;
  asset_status: AssetStatusKey;
  // 待补录还缺哪几项，由后端九项判据算：主IP / Root 账户 / Root 密码 / 资产类型 / 归属对象 /
  // 负责人 / 重要等级 / 用途 / 计划使用时长。空数组就是齐了。到期日期不在判据里
  missing_fields: string[];
  registrar_id: number | null;
  registrar: string | null;
  has_credential: boolean;
  root_user: string | null;
  // 存活结论：判据与中文名都在后端 `liveness.liveness_of` / `LIVENESS_LABEL` 一处，
  // 台账只是把它画出来——同一台机器在台账和存活检测页必须显示同一档。
  // 探测的原始结论（pwd_check）不在这里下发，它已经并进 liveness。
  liveness: LivenessKey;
  liveness_label: string;
  pwd_checked_at: string | null;
  first_seen_sync_at: string | null;
  missing_since: string | null;
  // 同 VMID 出现了另一台机器、这行被封存的时间。非空 = 原机器异常：它已不在了，
  // 台账上的 IP、口令、归属都是旧机器的，不能再当成现在这个 VMID 上的那台
  superseded_at: string | null;
  last_seen_sync_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export type AssetStatusKey = "pending" | "in_use" | "stopped" | "to_recycle" | "recycled";
export type EnvKey = "prod" | "test" | "dev" | "demo";
export type ImportanceKey = "core" | "important" | "normal";

// 枚举键 → 中文显示名（与 sql/01_schema.sql 的 ENUM 定义一一对应）
export const ASSET_STATUS: Record<AssetStatusKey, string> = {
  pending: "待补录",
  in_use: "在用",
  stopped: "停用",
  to_recycle: "待回收",
  recycled: "已回收",
};
// 这一栏页面上叫「资产标签」，列名 env 是接口契约；四个键里 dmz 已在迁移 0021 改名 demo
// （第二十三轮），显示名「演示」从头到尾没变过，后端 ENVS 同一组文字
export const ENV: Record<EnvKey, string> = {
  prod: "生产",
  test: "测试",
  dev: "开发",
  demo: "演示",
};
// 空值在这一栏读作「未知」而不是「未设置」：标签没有"没填"这个态，只有"没认出来"这个态
export const ENV_UNKNOWN = "未知";
export const IMPORTANCE: Record<ImportanceKey, string> = {
  core: "核心",
  important: "重要",
  normal: "一般",
};
// 资产类型的键是接口契约（team/personal/project），中文名只在界面与审计里出现；
// 与后端 ledger.OWNER_TYPES 逐字一致。project（第一百一十轮）没有自己的归属清单——
// 项目建立在团队之上，选它时「归属对象」仍然从团队里挑
export const OWNER_TYPE: Record<string, string> = { team: "团队", personal: "个人", project: "项目" };

// 计划使用时长没有自由输入这一档：只能从下面这几个档位里选，文字与后端 PLAN_DURATIONS 一致
export const PLAN_DURATIONS = ["1周", "2周", "3周", "1个月", "3个月", "6个月", "1年", "2年", "3年", "长期"];
export const LONG_TERM = "长期";

// 改名之前落库的审计行仍写着旧栏名。审计表只插入不改写，所以读的时候按现名呈现
const FIELD_ALIAS: Record<string, string> = { 归属类型: "资产类型", 环境: "资产标签" };
export const fieldLabel = (f: string) => FIELD_ALIAS[f] ?? f;

// 同上：Root 密码的取用动作从"点眼睛看明文"变成"只有复制"，旧行的措辞在显示层归一
const VALUE_ALIAS: Record<string, string> = { 已查看明文: "已复制到剪贴板", DMZ: "演示" };
export const valueLabel = (v: string | null) => (v ? VALUE_ALIAS[v] ?? v : v);

// 档位 → 到期日：以"今天"为起点推算，档位与时长的对应只有这一处。
// 周档按天数走（一周就是 7 天），月/年档走日历月份，避免 31 天 ×3 那种漂移
const WEEKS_OF: Record<string, number> = { "1周": 1, "2周": 2, "3周": 3 };
const MONTHS_OF: Record<string, number> = {
  "1个月": 1, "3个月": 3, "6个月": 6, "1年": 12, "2年": 24, "3年": 36,
};

const isoDay = (d: Date) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;

export function expiryOfDuration(duration: string, from = new Date()): string | null {
  const weeks = WEEKS_OF[duration];
  if (weeks) return isoDay(new Date(from.getTime() + weeks * 7 * 86400000));
  const months = MONTHS_OF[duration];
  if (!months) return null;
  const d = new Date(from.getTime());
  d.setMonth(d.getMonth() + months);
  return isoDay(d);
}

export interface ChangeLog {
  event_type: string;
  field: string;
  old_value: string | null;
  new_value: string | null;
  operator: string;
  occurred_at: string | null;
}

export interface VmDetail {
  vm: VmRow;
  logs: ChangeLog[];
}

export interface HostSyncResult {
  host_id: number;
  host_name: string;
  ok: boolean;
  pve_version: string | null;
  vm_count: number;
  created: number;
  changed: number;
  missing: number;
  error: string | null;
}

export interface SyncReport {
  at: string;
  hosts: HostSyncResult[];
  created: number;
  changed: number;
  missing: number;
  ledger_rows: number;
}

// 人工登记的业务字段。技术字段（名称/规格/电源）不在这里——那些由同步从数据源带回来；
// 资产状态也不在这里，它只走下面 toggleVmStatus 那一条路（在用 ↔ 停用）
export interface VmEditPayload {
  ip: string | null;
  extra_ips: IpEntry[];
  owner_type: string | null;
  owner_object: string | null;
  owner_user_id: number | null;
  env: string | null;
  importance: string | null;
  purpose: string | null;
  remark: string | null;
  plan_duration: string | null;
  expiry_date: string | null;
}

// 手动登记一台不在任何数据源里的机器：业务字段与编辑同一套，这里多三栏身份与规格。
// VMID 不在表单里——那个号是 PVE 发的，手动行库里恒为 0，页面按「手动录入」呈现；
// MAC、PVE 创建时间也不给填，那两栏是数据源的读数，人工写等于拿猜测冒充读数。
// 规格三栏允许留空串：后端把空收成 0，页面那一格本来就把 0 读作"没这个数"
export interface VmCreatePayload extends VmEditPayload {
  name: string;
  node: string;
  power_state: string;
  cpu: string | number;
  memory_mb: string | number;
  disk_gb: string | number;
}

export const fetchVms = () => req<VmRow[]>("/vms");
export const fetchVmDetail = (id: number) => req<VmDetail>(`/vms/${id}`);
export const updateVm = (id: number, body: VmEditPayload) =>
  req<VmRow>(`/vms/${id}`, { method: "PUT", body: JSON.stringify(body) });
// 手动建档：Root 密码不在这个请求里（它走自己的接口与留痕），所以前端拿到 id 再补一发
export const createVm = (body: VmCreatePayload) =>
  req<VmRow>("/vms", { method: "POST", body: JSON.stringify(body) });
// 启停：后端只接受 in_use / stopped，其余三态（待补录、待回收、已回收）由流程写，409 挡住
export const toggleVmStatus = (id: number, status: "in_use" | "stopped") =>
  req<VmRow>(`/vms/${id}`, { method: "PATCH", body: JSON.stringify({ asset_status: status }) });
// 删除台账记录：唯一的前置是「在用」要先停用（409 挡这一态），其余状态直接可删；
// 级联掉附加地址与 Root 凭据，变更史留在库里（vm_change_logs 的外键是 SET NULL）
export interface VmDeleted {
  deleted_id: number;
  name: string;
  node: string;
  vmid: number;
  logs_kept: number;
}
export const deleteVm = (id: number) =>
  req<VmDeleted>(`/vms/${id}`, { method: "DELETE" });
// 同步是逐数据源外呼 PVE，几秒到几十秒不等；不做定时，触发方式还没接设置页
export const syncVms = () => req<SyncReport>("/vms/sync", { method: "POST" });

// Root 凭据：登记状态可以随便看，明文只走 reveal 一条路，且服务端每次都留一条 pwd_access
export interface VmCredential {
  vm_id: number;
  registered: boolean;
  root_user: string | null;
  pwd_check: string;
  pwd_check_label: string;
  pwd_checked_at: string | null;
  updated_at: string | null;
}

export interface RevealedPassword {
  vm_id: number;
  root_user: string;
  password: string;
}

export const fetchCredential = (id: number) => req<VmCredential>(`/vms/${id}/credential`);
export const saveCredential = (id: number, body: { root_user: string; password: string }) =>
  req<VmCredential>(`/vms/${id}/credential`, { method: "PUT", body: JSON.stringify(body) });
export const revealPassword = (id: number) =>
  req<RevealedPassword>(`/vms/${id}/credential/reveal`, { method: "POST" });
export const deleteCredential = (id: number) =>
  req<VmCredential>(`/vms/${id}/credential`, { method: "DELETE" });
