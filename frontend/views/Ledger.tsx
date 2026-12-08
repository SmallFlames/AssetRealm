import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useRouteQuery } from "@/lib/route-state";
import { listRouteState } from "@/lib/routes";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Checkbox } from "@/components/ui/checkbox";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Calendar } from "@/components/ui/calendar";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Separator } from "@/components/ui/separator";
import { Sheet, SheetContent, SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { ScrollArea } from "@/components/ui/scroll-area";
import { TooltipProvider } from "@/components/ui/tooltip";
import { AppSelect } from "@/components/app-select";
import { AppTooltip } from "@/components/app-tooltip";
import { NetworkHeading, NetworkSearch } from "@/components/network-ui";
import { LedgerPagination } from "@/components/ledger-pagination";
import "@/views/ledger.css";
import { IpHover } from "@/components/IpHover";
import {
  AssetBadge,
  EntityPicker,
  EnvBadge,
  FieldError,
  Gb,
  ImpBadge,
  LivenessChip,
  ToastHost,
  useToast,
  type PickerOption,
} from "@/components/bits";
import { Sweep, TableSkeleton } from "@/components/skeleton";
import { ApiError } from "@/lib/client";
import { chipStyle } from "@/lib/segColor";
import { powerLabel } from "@/lib/status";
import { loadSession } from "@/lib/auth";
import { fetchRecycleApplication, fetchRecyclePermissions, requestRecycle, type RecycleRow } from "@/lib/recycle";
import { fetchProjects, fetchTeams, fetchUsers, type ProjectRow, type TeamRow, type UserRow } from "@/lib/masterdata";
import {
  ASSET_STATUS,
  DEFAULT_IP_LABEL,
  ENV,
  ENV_UNKNOWN,
  IMPORTANCE,
  IP_LABELS,
  LONG_TERM,
  MAIN_IP_LABEL,
  MAX_IPS,
  OWNER_TYPE,
  PLAN_DURATIONS,
  createVm,
  deleteCredential,
  expiryOfDuration,
  fetchVmDetail,
  fetchVms,
  fieldLabel,
  valueLabel,
  revealPassword,
  saveCredential,
  syncVms,
  deleteVm,
  toggleVmStatus,
  updateVm,
  type ChangeLog,
  type VmCreatePayload,
  type VmDetail,
  type VmEditPayload,
  type VmRow,
} from "@/lib/ledger";
import {
  EMPTY_COLS,
  LEDGER_COLUMNS_KEY,
  type LedgerCols,
  fetchPreferences,
  parseLedgerCols,
  readCachedCols,
  savePreferences,
  subscribeCachedCols,
  writeCachedCols,
} from "@/lib/prefs";
import {
  CalendarDays,
  ChevronRight,
  Copy,
  Download,
  Grip,
  KeyRound,
  Loader2,
  SquarePen,
  Plus,
  RefreshCw,
  Recycle,
  Server,
  Trash2,
  X,
} from "lucide-react";
import { StatusActionIcon } from "@/components/status-action-icon";
import { cn } from "@/lib/utils";
import type { AssetStatus, Env, Importance } from "@/data/mock";

// 停用 = 冻结，与后端 ledger.STOPPED_EDIT_HINT 同一句口径：入口留在原地讲原因，
// 而不是做成一个点了才报 409 的按钮
const STOPPED_HINT = "停用的资产禁止编辑，请先点「启用」再修改";


// 地址那一栏三行共用一套栅格：地址输入自适应、标签列定宽、移除列定宽。
// 用栅格而不是 flex + 占位 span，是为了让主 IP 那格能横跨后两列，右边缘正好压在垃圾桶上
// （2026-10-14 用户："主IP的显示框应该再宽一些，和下面附加IP的删除列对齐"）。
// 标签列 6rem 放得下最长的「其他IP」这类四字档，再宽就是浪费横向空间
const IP_ROW = "grid grid-cols-[1fr_6rem_1.5rem] items-center gap-1";

// 确认框要说清真删了什么：地址数量按实际算，没登记过密码就不能写"密码一起清掉"，
// 一个地址都没有也不该承诺"网段占用释放"
function deleteScope(v: VmRow): string {
  const addrs = (v.ip ? 1 : 0) + v.extra_ips.length;
  const addrText = addrs === 0 ? null : addrs === 1 && v.ip ? "主 IP" : `${addrs} 个地址`;
  const parts = [addrText, v.has_credential ? "Root 密码" : null]
    .filter((s): s is string => s !== null);
  if (!parts.length) return "这条登记只有属性，没有地址也没有 Root 密码";
  return `连同 ${parts.join(" 与 ")}一起清掉${addrs > 0 ? "，网段占用随之释放" : ""}`;
}
const actionBtn = "h-7 px-2 text-xs";
const headCell = "text-[11px] font-semibold uppercase tracking-wide text-slate-500";
// Radix 的 Select Item 不接受空串作值，可选项的"没选"统一用这个哨兵，提交时再换回 null
const NONE = "__none__";

const ASSET_KEYS = Object.keys(ASSET_STATUS) as (keyof typeof ASSET_STATUS)[];
const ENV_KEYS = Object.keys(ENV) as (keyof typeof ENV)[];
const IMP_KEYS = Object.keys(IMPORTANCE) as (keyof typeof IMPORTANCE)[];

// 与后端 _TEXT_CAPS 同一组数字：栏位长度封顶在输入框上，不让人敲完提交才知道超了
// 计划使用时长不在这里——它只能从 PLAN_DURATIONS 档位里选，没有自由输入
const CAPS = { ownerObject: 64, purpose: 128, remark: 255 };
// 与后端 MAX_IPS 同一数字：一台机器最多 7 个地址（含主 IP），再多就是在粘整段地址
const MAX_EXTRA_IPS = MAX_IPS - 1;

// 电源状态的中文取自 lib/status.ts 那一份：台账徽标、筛选值、导出行、存活检测页必须同一句

function PowerBadge({ vm }: { vm: VmRow }) {
  // 已回收的机器在 PVE 上已经不存在，库里的电源值是回收前最后一次同步的快照，照着画就是过期读数
  if (vm.asset_status === "recycled") {
    return <span className="block w-20 text-slate-300">—</span>;
  }
  return (
    <span className="block w-20">
      <Badge
        variant="outline"
        className={cn(
          "text-[10px]",
          vm.power_state === "running"
            ? "border-emerald-200 bg-emerald-50 text-emerald-700"
            : "border-zinc-200 bg-zinc-100 text-zinc-600",
        )}
      >
        {powerLabel(vm.power_state)}
      </Badge>
    </span>
  );
}

// 数据源可见性：在册 = 最近一次同步在这台数据源的清单里看见了它；未见 = 清单里已经没有，行仍保留
// 手动登记的机器压根不在任何数据源里，说"在册"就是说谎——它走第三条中性措辞
function SeenBadge({ vm }: { vm: VmRow }) {
  // 已回收 = 归档的历史记录，不再参与同步，"在册/未见"对它不成立；放在最前面，手动登记的也一样
  if (vm.asset_status === "recycled") {
    return (
      <span className="block w-24">
        <Badge variant="outline" className="border-zinc-200 bg-zinc-100 text-[10px] text-zinc-500">
          已归档
        </Badge>
      </span>
    );
  }
  // 同 VMID 又出现了另一台机器，这行是原机器的遗留：异常，要让人一眼看出它已经不是现在那台
  if (vm.superseded_at) {
    return (
      <span className="block w-24">
        <Badge variant="outline" className="border-rose-200 bg-rose-50 text-[10px] text-rose-700">
          已被取代
        </Badge>
      </span>
    );
  }
  if (vm.record_source === "manual") {
    return (
      <span className="block w-24">
        <Badge variant="outline" className="border-zinc-200 bg-zinc-100 text-[10px] text-zinc-500">
          手动录入
        </Badge>
      </span>
    );
  }
  const missing = !!vm.missing_since;
  return (
    <span className="block w-24">
      <Badge
        variant="outline"
        className={cn(
          "text-[10px]",
          missing ? "border-rose-200 bg-rose-50 text-rose-700" : "border-sky-200 bg-sky-50 text-sky-700",
        )}
      >
        {missing ? "数据源未见" : "数据源在册"}
      </Badge>
    </span>
  );
}

// 「没有到期日」有两种成因：选了长期是事实，没登记才是缺项——列表那一格得说成两句
function ExpiryText({ date, term }: { date: string | null; term?: string | null }) {
  if (!date) {
    return term === LONG_TERM
      ? <span className="text-slate-600">长期</span>
      : <span className="text-slate-300">-</span>;
  }
  const days = Math.ceil((new Date(date + "T00:00:00").getTime() - Date.now()) / 86400000);
  const cls = days < 0 ? "text-rose-600" : days <= 30 ? "text-amber-600" : "text-slate-600";
  return (
    <span className={cn("flex flex-col", cls)}>
      <span className="leading-4">{date}</span>
      <span className="text-[10px] leading-[12px] text-slate-400">{days < 0 ? `已过期 ${-days} 天` : `${days} 天后`}</span>
    </span>
  );
}

function dash(v: string | number | null | undefined) {
  return v === null || v === undefined || v === "" ? <span className="text-slate-300">-</span> : <>{v}</>;
}

// PVE 对没挂数据盘的虚拟机不返回 maxdisk，取不到就是 0——0 是"没这个数"，不是"容量为 0"
function SpecCell({ value, unit }: { value: number; unit: React.ReactNode }) {
  if (value <= 0) return <span className="text-slate-300">-</span>;
  return <>{unit}</>;
}

function Spec({ vm }: { vm: VmRow }) {
  return (
    <span className="whitespace-nowrap text-slate-600">
      <SpecCell value={vm.cpu} unit={`${vm.cpu}C`} /> /{" "}
      <SpecCell value={vm.memory_mb} unit={<Gb mb={vm.memory_mb} />} /> /{" "}
      <SpecCell value={vm.disk_gb} unit={`${vm.disk_gb} GB`} />
    </span>
  );
}

// 一台机器多网卡是常态：列表只把主 IP 摊开，附加地址收成一个数字，悬停看全量
function IpCell({ vm }: { vm: VmRow }) {
  const extra = vm.extra_ips.length;
  return (
    <IpHover vm={vm}>
      <span className="flex items-center gap-1 text-slate-600">
        {dash(vm.ip)}
        {extra > 0 && (
          <span className="rounded bg-slate-100 px-1 text-[10px] text-slate-500">+{extra}</span>
        )}
      </span>
    </IpHover>
  );
}

// Root 密码存在 vm_credentials（Fernet 密文）。台账接口只带"有没有登记 + 账户名"，
// 所以列表这一列零额外请求，明文则只能走 reveal 被复制走、从不在页面上渲染
function PwdCell({ vm }: { vm: VmRow }) {
  return (
    <span className="block w-20">
      <Badge
        variant="outline"
        className={cn(
          "text-[10px]",
          vm.has_credential
            ? "border-emerald-200 bg-emerald-50 text-emerald-700"
            : "border-zinc-200 bg-zinc-100 text-zinc-500",
        )}
      >
        {vm.has_credential ? "已登记" : "未登记"}
      </Badge>
    </span>
  );
}

// 网络归属拿主 IP 与网段规划现算（库里没这栏，改了 IP 归属跟着变）。
// 只有真命中某条规划的可分配范围才涂那条的配色，与网段规划页用同一只 chipStyle——
// 两处同色，用户才看得出说的是同一件事。判不出属于哪个网络的两档（在段里没占池子、压根不在任何
// 已登记网段里）由后端统一给"未知网络"、画中性灰：不拿段名也不拿候选标签去凑一个看起来有用的答案，
// 为什么判不出写在悬停里。没登记地址与地址填错的仍是一个杠，成因写在悬停提示里，不另起一行小字。
function NetCell({ vm }: { vm: VmRow }) {
  if (!vm.net_label) {
    return <span className="text-slate-300" title={vm.net_note ?? undefined}>-</span>;
  }
  return (
    <Badge
      variant="outline"
      className={cn("text-xs font-semibold whitespace-nowrap",
        vm.net_kind !== "pool" && "border-slate-200 text-slate-500")}
      style={vm.net_kind === "pool" ? chipStyle(vm.net_color) : undefined}
      title={vm.net_note ?? undefined}
    >
      {vm.net_label}
    </Badge>
  );
}

// 台账的列在这一处定义：表头、行内单元格与「显示列」面板都从它渲染。
// 两处手写列表是列显隐的天敌——少一栏的错位在最满的一屏里最难看出来。
// key 是存进用户偏好的内部 id，不是中文栏名：栏名以后要改名（本项目有先例），
// 已存的勾选不该跟着清零。locked 的两栏不给关：名称是这一行的身份，序号跟着名称走；
// 「操作」是入口本身，它的表头另有去处。
// defaultHidden 的栏反过来：默认不收进视图，用户勾了才进 shown。

/**
 * 横向滚动时钉在两端的那三栏：序号 + 名称在左、操作在右。
 * `left-*` 的偏移量不会自己跟着列宽走，它必须等于序号栏**实际渲染出来**的宽度，
 * 差 1px 就会露出一道滚动内容的缝——所以宽度要钉死，不能交给表格自己算。
 * 这里用的是 `min-w` 而不是 `w`：自动表格布局把 `width` 当"建议值"，
 * 现场实测序号栏写了 `w-12` 却渲染成 38.6px（内容宽），名称栏的 `left-12` 就比它宽出 9px 的缝；
 * `min-w` 是硬下限，布局只能加不能减，而这三栏的内容都比下限窄，于是宽度就等于下限：
 * 序号 48（`min-w-12`，两个汉字加 `px-2` 才 38.6）、名称 144（`min-w-36`，扣掉内边距正好是
 * 那格 `max-w-32` 的截断宽度；2026-10-16 第三十六轮从 224 收到 144——这一栏放一半多的名字
 * 足够认机器，完整名在悬停提示与详情抽屉里都有，不该为它让整屏的列一起变窄）。
 * 操作那栏不用这么费事：它钉在右边缘（`right-0`），不依赖任何偏移量，宽度由里头那三枚图标
 * 自己撑出来就行，所以只有左两栏写 `min-w`。
 * 底色必须是实色：sticky 那几格会盖在滚过去的格子之上，透明就等于让内容从底下透出来。
 * 这里**不画分隔线**：常挂一道竖线会在"根本没在滚"的静止视图里凭空切出两栏，
 * 冻结的分界改用下面那两枚 `EDGE_*` 阴影，只在真有内容滚到它底下时才出现。
 */
const FREEZE_SEQ_HEAD = "sticky left-0 z-30 min-w-12 w-12 px-2 bg-slate-50";
const FREEZE_NAME_HEAD = "sticky left-12 z-30 min-w-36 w-36 px-2 bg-slate-50";
const FREEZE_ACT_HEAD = "sticky right-0 z-30 px-2 bg-slate-50";
const FREEZE_SEQ = "sticky left-0 z-20 min-w-12 w-12 px-2 bg-white group-hover:bg-slate-50";
const FREEZE_NAME = "sticky left-12 z-20 min-w-36 w-36 px-2 bg-white group-hover:bg-slate-50";
const FREEZE_ACT = "sticky right-0 z-20 px-2 bg-white group-hover:bg-slate-50";

/**
 * 冻结区的外边缘：一道 12px 的柔光，比竖线轻，且只在滚动方向上还有内容时才挂上去
 * （判据在 `edge` 那段 effect 里：`scrollLeft > 0` 才给左边那组，右边同理）。
 * `spread` 收 -8px 把阴影缩回格子内侧，所以只有朝外的那一条边会露出来，上下不描边。
 */
const EDGE_LEFT = "shadow-[8px_0_12px_-8px_rgba(15,23,42,0.14)]";
const EDGE_RIGHT = "shadow-[-8px_0_12px_-8px_rgba(15,23,42,0.14)]";

type ColKey =
  | "seq" | "name" | "source" | "power" | "liveness" | "ip" | "mac" | "network" | "pwd"
  | "owner_object" | "owner_user" | "env" | "importance" | "expiry" | "asset_status" | "seen";

const COLUMNS: {
  key: ColKey;
  label: string;
  locked?: boolean;
  defaultHidden?: boolean;
  headCls?: string;
  cls?: string;
  cell: (v: VmRow, i: number) => React.ReactNode;
}[] = [
  {
    key: "seq",
    label: "序号",
    locked: true,
    headCls: FREEZE_SEQ_HEAD,
    cls: `${FREEZE_SEQ} text-slate-400`,
    cell: (_v, i) => i + 1,
  },
  {
    key: "name",
    label: "名称",
    locked: true,
    headCls: FREEZE_NAME_HEAD,
    cls: `${FREEZE_NAME} font-medium text-slate-900`,
    cell: (v) => <AppTooltip content={v.name}><span tabIndex={0} className="block max-w-32 truncate">{v.name}</span></AppTooltip>,
  },
  { key: "source", label: "数据源", cls: "text-slate-600", cell: (v) => dash(v.source_host) },
  { key: "power", label: "电源状态", cell: (v) => <PowerBadge vm={v} /> },
  { key: "liveness", label: "存活状态", cell: (v) => <LivenessChip k={v.liveness} label={v.liveness_label} /> },
  { key: "ip", label: "IP", cell: (v) => <IpCell vm={v} /> },
  {
    key: "mac",
    label: "MAC 地址",
    defaultHidden: true,
    cell: (v) => <span className="whitespace-nowrap text-slate-600">{dash(v.mac)}</span>,
  },
  {
    key: "network",
    label: "网络归属",
    defaultHidden: true,
    cell: (v) => <NetCell vm={v} />,
  },
  { key: "pwd", label: "Root 密码", cell: (v) => <PwdCell vm={v} /> },
  { key: "owner_object", label: "归属对象", cls: "text-slate-700", cell: (v) => dash(v.owner_object) },
  { key: "owner_user", label: "负责人", cls: "text-slate-700", cell: (v) => dash(v.owner_user) },
  {
    key: "env",
    label: "资产标签",
    cell: (v) => (v.env
      ? <EnvBadge env={ENV[v.env as keyof typeof ENV] as Env} />
      : <span className="text-slate-300">-</span>),
  },
  {
    key: "importance",
    label: "重要等级",
    cell: (v) => (v.importance
      ? <ImpBadge imp={IMPORTANCE[v.importance as keyof typeof IMPORTANCE] as Importance} />
      : <span className="text-slate-300">-</span>),
  },
  { key: "expiry", label: "到期日", headCls: "ledger-expiry", cls: "ledger-expiry", cell: (v) => <ExpiryText date={v.expiry_date} term={v.plan_duration} /> },
  { key: "asset_status", label: "资产状态", cell: (v) => <AssetBadge status={ASSET_STATUS[v.asset_status] as AssetStatus} /> },
  { key: "seen", label: "数据源可见性", cell: (v) => <SeenBadge vm={v} /> },
];

// 面板里能勾的就是这些；locked 的两栏连复选框都不出现，不给"把整张表勾空"这条路。
// 两份名单按默认可见性分工，对应偏好里的 hidden / shown 两栏
const HIDABLE = COLUMNS.filter((c) => !c.locked && !c.defaultHidden).map((c) => c.key);
const OPT_IN = COLUMNS.filter((c) => !c.locked && c.defaultHidden).map((c) => c.key);
const PANEL_COLUMNS = COLUMNS.filter((c) => !c.locked);

/**
 * 库里/缓存里读来的清单先跟当前真实存在的栏位求交集：
 * 已经不存在的内部名（如撤掉的「数据源可见性」）静默丢掉，
 * 一份坏偏好不该让台账报错，也不该把整张表弄空。
 */
const toCols = (v: LedgerCols): LedgerCols => ({
  hidden: v.hidden.filter((k) => (HIDABLE as string[]).includes(k)),
  shown: v.shown.filter((k) => (OPT_IN as string[]).includes(k)),
});

// 一栏此刻露不露：默认摊开的看它有没有被关掉，默认收着的看它有没有被打开
const isColShown = (key: ColKey, cols: LedgerCols) =>
  (OPT_IN as string[]).includes(key) ? cols.shown.includes(key) : !cols.hidden.includes(key);

function ColumnPicker({
  cols,
  onToggle,
  onReset,
}: {
  cols: LedgerCols;
  onToggle: (key: ColKey) => void;
  onReset: () => void;
}) {
  const [open, setOpen] = useState(false);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          aria-label="显示列"
          className={cn(
            "-mr-1 inline-flex h-5 w-5 shrink-0 items-center justify-center rounded text-slate-400 transition-colors hover:bg-slate-200/80 hover:text-slate-700",
            open && "bg-slate-200/80 text-slate-700",
          )}
        >
          <Grip className="h-3.5 w-3.5" />
        </button>
      </PopoverTrigger>
      <PopoverContent data-ui-surface="ledger" align="end" className="w-64 p-0">
        <div className="px-3 pb-1.5 pt-2.5 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
          显示列
        </div>
        <div className="grid grid-cols-2 gap-x-2 gap-y-0.5 px-1.5 pb-2.5">
          {PANEL_COLUMNS.map((c) => (
            <label
              key={c.key}
              className="flex cursor-pointer items-center gap-2 rounded px-1.5 py-1 text-xs text-slate-700 transition-colors hover:bg-slate-100"
            >
              <Checkbox checked={isColShown(c.key, cols)} onCheckedChange={() => onToggle(c.key)} />
              <span className="truncate">{c.label}</span>
            </label>
          ))}
        </div>
        <button
          type="button"
          onClick={onReset}
          className="w-full border-t border-slate-100 px-3 py-2 text-left text-xs text-slate-500 transition-colors hover:bg-slate-50 hover:text-slate-800"
        >
          恢复默认
        </button>
      </PopoverContent>
    </Popover>
  );
}

function IconBtn(props: { onClick: () => void; disabled?: boolean; title: string; children: React.ReactNode; danger?: boolean }) {
  return (
    <AppTooltip content={props.title}><button
      type="button"
      aria-label={props.title}
      disabled={props.disabled}
      onClick={props.onClick}
      className={cn(
        "grid h-6 w-6 place-items-center rounded-md text-slate-400 transition hover:bg-slate-100 disabled:opacity-40",
        props.danger && "hover:bg-rose-50 hover:text-rose-600",
      )}
    >
      {props.children}
    </button></AppTooltip>
  );
}

// 抽屉里的 Root 密码格：页面上永远只有定宽掩码——密码长度不受控，显形一次就能把这张格顶破。
// 要看明文只剩「复制」这一条路，复制照样走 reveal，服务端一次一条 pwd_access 审计
function RootCredCell({ vm, canEdit, frozen, onChanged, show }: {
  vm: VmRow;
  canEdit: boolean;
  // 停用的资产不许动笔，但复制照旧——清理一台停用的机器正需要它当时的密码
  frozen?: boolean;
  onChanged: () => void;
  show: (kind: "ok" | "err", text: string) => void;
}) {
  const [busy, setBusy] = useState("");
  const [confirming, setConfirming] = useState(false);

  const errText = (e: unknown, fallback: string) => (e instanceof ApiError ? e.message : fallback);

  async function onCopy() {
    setBusy("copy");
    try {
      // 明文只在这次调用里活着，既不进 state 也不渲染到 DOM
      const { password } = await revealPassword(vm.id);
      // 变更史里要立刻看到这条 pwd_access，否则"看过"这件事在页面上等于没发生
      onChanged();
      try {
        await navigator.clipboard.writeText(password);
        show("ok", `${vm.name} 的 Root 密码已复制到剪贴板`);
      } catch {
        show("err", "当前浏览器不允许写入剪贴板，请换 Chrome 或 Edge 再试");
      }
    } catch (e) {
      show("err", errText(e, "复制失败，请稍后重试"));
    } finally {
      setBusy("");
    }
  }

  async function onDelete() {
    setBusy("del");
    try {
      await deleteCredential(vm.id);
      setConfirming(false);
      onChanged();
      show("ok", `已清除 ${vm.name} 的 Root 密码`);
    } catch (e) {
      show("err", errText(e, "清除失败，请稍后重试"));
    } finally {
      setBusy("");
    }
  }

  if (!vm.has_credential) {
    return <span className="text-xs text-slate-400">未登记</span>;
  }
  return (
    <div className="flex items-center gap-1">
      <span className="w-20 shrink-0 tracking-[0.3em] text-sm font-medium text-slate-500">••••••••</span>
      <IconBtn title="复制到剪贴板" disabled={!!busy} onClick={onCopy}>
        {busy === "copy" ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Copy className="h-3.5 w-3.5" />}
      </IconBtn>
      {canEdit && (
        // 冻结态的按钮收不到 hover，提示挂外层
        <span title={frozen ? STOPPED_HINT : undefined}>
          <IconBtn title="清除已登记密码" disabled={!!busy || frozen} danger onClick={() => setConfirming(true)}>
            <Trash2 className="h-3.5 w-3.5" />
          </IconBtn>
        </span>
      )}
      <AlertDialog open={confirming} onOpenChange={(o) => !o && !busy && setConfirming(false)}>
        <AlertDialogContent data-ui-surface="ledger" className="sm:max-w-md">
          <AlertDialogHeader>
            <AlertDialogTitle className="text-sm">清除 {vm.name} 的 Root 密码？</AlertDialogTitle>
            <AlertDialogDescription className="text-xs">
              只删除库里的密文，台账与变更历史不动；这台机器重装后要重新登记。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel className="h-8 text-xs">取消</AlertDialogCancel>
            <AlertDialogAction
              className="h-8 bg-rose-600 text-xs text-white hover:bg-rose-700"
              disabled={busy === "del"}
              onClick={(e) => {
                e.preventDefault();
                onDelete();
              }}
            >
              清除
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}

// 浏览器原生 <input type=date> 是系统皮肤，和这套浅灰界面不搭；换成项目自己的日历弹层
function isoOf(d: Date) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function DateField({ label, value, disabled, error, onChange }: {
  label: string;
  value: string;
  disabled?: boolean;
  error?: string;
  onChange: (v: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const selected = value ? new Date(`${value}T00:00:00`) : undefined;
  return (
    <div className="space-y-1.5">
      <Label className="text-xs">{label}</Label>
      <Popover open={open} onOpenChange={(o) => setOpen(disabled ? false : o)}>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={disabled}
            className={cn(
              "h-8 w-full justify-start px-2.5 text-xs font-normal",
              error && "border-rose-400",
              !value && "text-slate-400",
            )}
          >
            <CalendarDays className="mr-1.5 h-3.5 w-3.5 text-slate-400" />
            {value || "未设置"}
          </Button>
        </PopoverTrigger>
        <PopoverContent data-ui-surface="ledger" align="start" className="w-auto p-0">
          <Calendar
            mode="single"
            captionLayout="dropdown"
            selected={selected}
            defaultMonth={selected}
            onSelect={(d?: Date) => {
              onChange(d ? isoOf(d) : "");
              setOpen(false);
            }}
          />
          <div className="flex justify-end border-t border-slate-100 px-2 py-1.5">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-2 text-[11px] text-slate-500"
              disabled={!value}
              onClick={() => {
                onChange("");
                setOpen(false);
              }}
            >
              清除日期
            </Button>
          </div>
        </PopoverContent>
      </Popover>
      <FieldError msg={error} />
    </div>
  );
}

function Info({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="rounded-md border border-slate-200 bg-white p-2.5">
      <div className="text-xs text-slate-500">{label}</div>
      <div className="mt-0.5 text-sm font-medium">{value}</div>
    </div>
  );
}

// 人工登记的表单状态。除地址标签以外，Select 的"没选"用 NONE 哨兵，提交时换回 null
// 资产状态不在这里：待补录/待回收/已回收 由流程写，在用与停用走操作列的启停按钮
// 附加地址在表单里 label 恒有值（库里为空时按「其他IP」摆，见 formOf），主 IP 单独一栏、不给选
// 附加地址在表单里 label 恒有值（库里为空时按「其他IP」摆，见 formOf），主 IP 单独一栏、不给选
// 电源状态没有"未设置"这一档（库里 ENUM 只有两态），所以手动登记时那一格留空串、只显占位文字，
// 不静默替用户断言这台机器是关着的
type EditForm = {
  name: string;
  node: string;
  powerState: string;
  cpu: string;
  memoryMb: string;
  diskGb: string;
  ip: string;
  extraIps: { ip: string; label: string }[];
  ownerType: string;
  ownerObject: string;
  ownerUserId: string;
  env: string;
  importance: string;
  purpose: string;
  planDuration: string;
  expiryDate: string;
  remark: string;
};

// 弹窗每次打开都会用 formOf 覆盖一遍，这份初值只是为了让 state 有合法的形状
// 手动登记用的就是这份空值：名称、节点、电源状态都留空，等登记者自己写
const EMPTY_FORM: EditForm = {
  name: "",
  node: "",
  powerState: "",
  cpu: "",
  memoryMb: "",
  diskGb: "",
  ip: "",
  extraIps: [],
  ownerType: NONE,
  ownerObject: "",
  ownerUserId: NONE,
  env: NONE,
  importance: NONE,
  purpose: "",
  planDuration: NONE,
  expiryDate: "",
  remark: "",
};

function formOf(v: VmRow): EditForm {
  return {
    // 身份与规格三栏只在手动登记弹窗里出现，编辑弹窗不渲染它们——同步行的这两组数是数据源的事实
    name: v.name,
    node: v.node,
    powerState: v.power_state,
    cpu: v.cpu > 0 ? String(v.cpu) : "",
    memoryMb: v.memory_mb > 0 ? String(v.memory_mb) : "",
    diskGb: v.disk_gb > 0 ? String(v.disk_gb) : "",
    ip: v.ip ?? "",
    extraIps: v.extra_ips.map((e) => ({ ip: e.ip, label: e.label ?? DEFAULT_IP_LABEL })),
    ownerType: v.owner_type ?? NONE,
    ownerObject: v.owner_object ?? "",
    ownerUserId: v.owner_user_id == null ? NONE : String(v.owner_user_id),
    env: v.env ?? NONE,
    importance: v.importance ?? NONE,
    purpose: v.purpose ?? "",
    planDuration: v.plan_duration ?? NONE,
    expiryDate: v.expiry_date ?? "",
    remark: v.remark ?? "",
  };
}

function payloadOf(f: EditForm): VmEditPayload {
  const text = (s: string) => s.trim() || null;
  const sel = (s: string) => (s === NONE ? null : s);
  return {
    ip: text(f.ip),
    // 空白行是还没敲完的那一格，提交前丢掉；顺序按界面上看到的存
    // 空地址行不提交：只填了标签没填地址的那一行是半成品，不是"要登记一个空地址"
    extra_ips: f.extraIps
      .map((e) => ({ ip: e.ip.trim(), label: e.label }))
      .filter((e) => e.ip),
    owner_type: sel(f.ownerType),
    owner_object: text(f.ownerObject),
    owner_user_id: f.ownerUserId === NONE ? null : Number(f.ownerUserId),
    env: sel(f.env),
    importance: sel(f.importance),
    purpose: text(f.purpose),
    remark: text(f.remark),
    plan_duration: sel(f.planDuration),
    expiry_date: sel(f.expiryDate),
  };
}

// 手动登记的请求体：业务字段与编辑同一条转换，前面多三栏身份与规格。
// 规格原样把字符串交给后端——空串它会收成 0，敲了非整数它会点名"CPU 核数要填整数"，
// 前端先 Number() 一次反而把这句话吞成了 NaN，错误落不回栏位
function createPayloadOf(f: EditForm): VmCreatePayload {
  return {
    ...payloadOf(f),
    name: f.name.trim(),
    node: f.node.trim(),
    power_state: f.powerState,
    cpu: f.cpu.trim(),
    memory_mb: f.memoryMb.trim(),
    disk_gb: f.diskGb.trim(),
  };
}

// 后端一句中文已经指名了出错栏位，能对上就落回栏位，对不上只留顶部提示条
function fieldOfError(msg: string): keyof EditForm | null {
  if (/附加 IP/.test(msg)) return "extraIps";
  if (/IP 地址/.test(msg)) return "ip";
  if (/到期日期/.test(msg)) return "expiryDate";
  if (/人员/.test(msg)) return "ownerUserId";
  if (/归属对象/.test(msg)) return "ownerObject";
  if (/资产类型|归属类型/.test(msg)) return "ownerType";
  if (/重要等级/.test(msg)) return "importance";
  // 这一栏现在叫「资产标签」，但报错可能来自旧措辞的历史文案，两个名字都认
  if (/资产标签|环境/.test(msg)) return "env";
  if (/用途/.test(msg)) return "purpose";
  if (/备注/.test(msg)) return "remark";
  if (/时长/.test(msg)) return "planDuration";
  // 手动登记那三栏：报错措辞与后端 _CREATE_CAPS / _POWERS / _CREATE_SPECS 的栏名同源
  if (/名称/.test(msg)) return "name";
  if (/节点/.test(msg)) return "node";
  if (/电源/.test(msg)) return "powerState";
  if (/CPU/.test(msg)) return "cpu";
  if (/内存/.test(msg)) return "memoryMb";
  if (/磁盘/.test(msg)) return "diskGb";
  return null;
}

const CSV_HEADER = [
  "名称", "数据源", "节点", "VMID", "存活状态", "电源", "IP", "MAC", "网络归属", "附加 IP",
  "CPU 核数", "内存 MB", "磁盘 GB",
  "资产类型", "归属对象", "负责人", "资产标签", "重要等级", "用途", "计划使用时长", "到期日",
  "资产状态", "录入责任人", "首次发现", "最近可见", "数据源未见时间",
];

function toCsvRow(v: VmRow) {
  // 与页面同源：数据源没返回的规格同步成 0，导出成 0 会被当成"容量为 0"的真实数字
  const spec = (n: number) => (n > 0 ? n : "");
  return [
    // 存活结论与页面同一档文字：导出的一列要和屏幕上那一格说同一句话
    v.name, v.source_host ?? "", v.node, v.vmid, v.liveness_label, v.asset_status === "recycled" ? "—" : powerLabel(v.power_state), v.ip ?? "",
    v.mac ?? "",
    // 与页面同源：命中池子给的是标签分类，只落在段里给的是段名，两种"归属"都照实导出，
    // 没登记地址就是空——导出是给下游对账的完整事实，不是屏幕快照
    v.net_label ?? "",
    // 附加地址在台账里是一条一行，导出用一个空格分隔：Excel 里 split 一次就能还原。
    // 标签不进这一栏——它说的是"这条地址干什么用"，不是地址的一部分
    v.extra_ips.map((e) => e.ip).join(" "), spec(v.cpu), spec(v.memory_mb),
    spec(v.disk_gb), v.owner_type ? OWNER_TYPE[v.owner_type] ?? v.owner_type : "",
    v.owner_object ?? "", v.owner_user ?? "", v.env ? ENV[v.env as keyof typeof ENV] ?? v.env : "",
    v.importance ? IMPORTANCE[v.importance as keyof typeof IMPORTANCE] ?? v.importance : "",
    v.purpose ?? "", v.plan_duration ?? "", v.expiry_date ?? "", ASSET_STATUS[v.asset_status],
    v.registrar ?? "", v.first_seen_sync_at ?? "", v.last_seen_sync_at ?? "", v.missing_since ?? "",
  ]
    .map((c) => `"${String(c).replace(/"/g, '""')}"`)
    .join(",");
}

function downloadCsv(rows: VmRow[]) {
  const csv = "\uFEFF" + [CSV_HEADER.join(","), ...rows.map(toCsvRow)].join("\r\n");
  const url = URL.createObjectURL(new Blob([csv], { type: "text/csv;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = `虚拟机台账_${new Date().toISOString().slice(0, 10)}.csv`;
  a.click();
  URL.revokeObjectURL(url);
}

// 上一次读回的台账留在模块里：再进这页先把缓存摊出来，后台静默刷新——
// 数据已经在手就不该再摆骨架扫一遍光
let vmsCache: VmRow[] | null = null;

export default function Ledger() {
  const role = loadSession()?.role;
  const isAdmin = role === "admin";
  // 审计查看者是只读角色：不给编辑入口，后端也会挡 403
  const canEdit = role === "admin" || role === "editor";
  const [canApplyRecycle, setCanApplyRecycle] = useState(canEdit);
  useEffect(() => { let active = true; fetchRecyclePermissions().then((p) => { if (active) setCanApplyRecycle(p.can_apply); }).catch(() => { if (active) setCanApplyRecycle(false); }); return () => { active = false; }; }, []);
  // 首帧缓存认账号，不认浏览器——换个人登录就不该看到上一个人藏掉的列
  const who = loadSession()?.username ?? "";
  const [vms, setVms] = useState<VmRow[]>(vmsCache ?? []);
  const [loading, setLoading] = useState(vmsCache === null);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [syncing, setSyncing] = useState(false);
  const { params, update: updateRoute } = useRouteQuery();
  const query = params.get("q") ?? "";
  const sourceFilter = params.get("source") || "all";
  const powerFilter = ["running", "stopped"].includes(params.get("power") ?? "") ? params.get("power")! : "all";
  const assetFilter = ASSET_KEYS.includes(params.get("status") as typeof ASSET_KEYS[number]) ? params.get("status")! : "all";
  const setQuery = (value: string) => updateRoute({ q: value, page: null });
  const setSourceFilter = (value: string) => updateRoute({ source: value === "all" ? null : value, page: null });
  const setPowerFilter = (value: string) => updateRoute({ power: value === "all" ? null : value, page: null });
  const setAssetFilter = (value: string) => updateRoute({ status: value === "all" ? null : value, page: null });
  const [detail, setDetail] = useState<VmDetail | null>(null);
  const [detailErr, setDetailErr] = useState<string | null>(null);
  const [editing, setEditing] = useState<VmRow | null>(null);
  // 手动登记弹窗没有"正在改的那一行"，所以它不是一个 VmRow，只是一个开关
  const [creating, setCreating] = useState(false);
  const [form, setForm] = useState<EditForm>(EMPTY_FORM);
  const [errs, setErrs] = useState<Partial<Record<keyof EditForm, string>>>({});
  const [saving, setSaving] = useState(false);
  // 启停按行锁定：一台机器在切换时不该把整张表的按钮一起灰掉，看着像整页刷新
  const [statusBusy, setStatusBusy] = useState<number | null>(null);
  // 删除走确认框：deleting 是"正在被确认的那一行"，deleteBusy 只锁那一行的垃圾桶
  const [deleting, setDeleting] = useState<VmRow | null>(null);
  const [recyclePreview, setRecyclePreview] = useState<VmRow | null>(null);
  const [recycleReason, setRecycleReason] = useState("");
  const [recycleBusy, setRecycleBusy] = useState(false);
  const [recycleError, setRecycleError] = useState<string | null>(null);
  const [recycleApplication, setRecycleApplication] = useState<RecycleRow | null>(null);
  const [recycleLoadedVmId, setRecycleLoadedVmId] = useState<number | null>(null);
  const [recycleLoadingId, setRecycleLoadingId] = useState<number | null>(null);
  const recycleRequest = useRef(0);
  const [deleteBusy, setDeleteBusy] = useState<number | null>(null);
  // Root 凭据与业务字段各走各的接口：密码只在点保存时提交一次，提交完立刻从 state 里丢掉
  const [credUser, setCredUser] = useState("root");
  const [credPwd, setCredPwd] = useState("");
  // 清除是一次性动作：确认即删，不存在"标记了但还没保存"的中间态
  const [credConfirm, setCredConfirm] = useState(false);
  const [credDeleting, setCredDeleting] = useState(false);
  const [credErr, setCredErr] = useState<string | null>(null);
  const [teams, setTeams] = useState<TeamRow[]>([]);
  const [users, setUsers] = useState<UserRow[]>([]);
  const [projects, setProjects] = useState<ProjectRow[]>([]);
  // 显示哪些列：初值直接取 localStorage 里那一份，不等接口——首屏就把列摆成上次的样子，
  // 用户不该看见"先摊满再收窄"那一下。库里的值回来后才说了算（接口失败就沿用这份缓存）
  const [cols, setCols] = useState<LedgerCols>(() => toCols(readCachedCols(who) ?? EMPTY_COLS));
  // 连点两栏时 React 还没重渲染，闭包里的 cols 是旧的，第二下会按第一下之前的值算——
  // 实测就是这样丢了「数据源」。ref 才是当下真值，三处写入口（勾选、接口回读、别的标签页）都认它
  const colsRef = useRef<LedgerCols>(cols);
  // 用户在 GET 回来之前自己动手勾过，就以他的为准，别让一个迟到的旧值把他刚改的盖回去
  const colsTouched = useRef(false);
  // 落库只保证"最终那一份一定到库"：在飞的时候新值先记着，回来补发，
  // 否则两次 PUT 后发先至，屏幕上藏着两栏、库里只记了一栏，刷新就漏回去
  const saveInflight = useRef(false);
  const savePending = useRef<LedgerCols | null>(null);
  const [peopleLoaded, setPeopleLoaded] = useState(false);
  const [peopleErr, setPeopleErr] = useState<string | null>(null);
  const { items: toasts, show, dismiss } = useToast();
  async function openRecycleApplication(vm: VmRow) {
    const requestId = ++recycleRequest.current;
    setRecycleLoadingId(vm.id);
    try {
      const application = await fetchRecycleApplication(vm.id);
      if (requestId !== recycleRequest.current) return;
      setRecycleReason(application?.application_reason ?? "");
      setRecycleError(null);
      setRecycleApplication(application);
      setRecycleLoadedVmId(vm.id);
      setRecyclePreview(vm);
    } catch (e) {
      if (requestId === recycleRequest.current) show("err", e instanceof Error ? e.message : "回收申请读取失败，请重试");
    } finally {
      if (requestId === recycleRequest.current) setRecycleLoadingId(null);
    }
  }


  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const data = await fetchVms();
      vmsCache = data;
      setVms(data);
      if (!silent) setLoadErr(null);
    } catch (e) {
      if (silent) throw e;
      setLoadErr(e instanceof ApiError ? e.message : "台账加载失败");
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    // 缓存已经在手上：先摊缓存，这一轮只做静默刷新（失败不打扰，下次进页再试）
    load(vmsCache !== null).catch(() => undefined);
  }, [load]);

  // 三个写入口合成一只：ref、state、缓存一定同步更新，落库只在本人动手时才补一发
  const applyCols = (next: LedgerCols, persist: boolean) => {
    colsRef.current = next;
    setCols(next);
    writeCachedCols(next, who);
    if (!persist) return;
    colsTouched.current = true;
    savePending.current = next;
    flushColumns();
  };

  function flushColumns() {
    if (saveInflight.current || savePending.current === null) return;
    const next = savePending.current;
    savePending.current = null;
    saveInflight.current = true;
    savePreferences({ [LEDGER_COLUMNS_KEY]: next })
      .catch((e) => show("err", e instanceof ApiError ? e.message : "列显示偏好保存失败，本次仍然生效"))
      .finally(() => {
        saveInflight.current = false;
        flushColumns();
      });
  }

  // 库是唯一真相：接口回来就以库里的为准（换台电脑、换个浏览器都跟着账号走）。
  // 读失败不弹错——本地那份照样能用，为了一个界面偏好打扰用户不值得
  useEffect(() => {
    let alive = true;
    fetchPreferences()
      .then((p) => {
        if (!alive || colsTouched.current) return;
        applyCols(toCols(parseLedgerCols(p[LEDGER_COLUMNS_KEY]) ?? EMPTY_COLS), false);
      })
      .catch(() => undefined);
    return () => { alive = false; };
  }, []);

  // 同一个账号在另一个标签页改过列，这一页跟着改：值已经由那一页落库了，这里只跟显示，不再发一次 PUT
  useEffect(() => subscribeCachedCols(who, (c) => {
    colsTouched.current = true;
    applyCols(toCols(c), false);
  }), []);

  // 勾一栏 = 把它挪进对应的那份清单：默认摊开的栏记进 hidden，默认收着的栏记进 shown。
  // 两栏互斥，所以同一栏不会被同时记成"关掉"和"打开"
  const toggleColumn = (key: ColKey) => {
    const prev = colsRef.current;
    if ((OPT_IN as string[]).includes(key)) {
      const shown = prev.shown.includes(key) ? prev.shown.filter((k) => k !== key) : [...prev.shown, key];
      applyCols({ hidden: prev.hidden, shown }, true);
      return;
    }
    const hidden = prev.hidden.includes(key) ? prev.hidden.filter((k) => k !== key) : [...prev.hidden, key];
    applyCols({ hidden, shown: prev.shown }, true);
  };

  const shownColumns = useMemo(
    () => COLUMNS.filter((c) => isColShown(c.key, cols)),
    [cols],
  );

  // 冻结区两端的柔光只在"确实有内容滚到它底下"时才挂，静止的那一屏一道线都不画
  // （2026-10-16 第三十六轮：常挂的竖线在没在滚的视图里凭空切出两栏，用户圈出来说视觉难受）。
  // 判据只能量滚动容器本身——`Table` 组件里那只 `overflow-x-auto`，不是这张 `<table>`。
  // 列增减会让 scrollWidth 变而容器尺寸不变（ResizeObserver 不触发），所以列集合、数据、
  // 加载态任一变化都重测一次。
  const tableRef = useRef<HTMLTableElement | null>(null);
  const [edge, setEdge] = useState({ left: false, right: false });
  const measureEdge = useCallback(() => {
    const sc = tableRef.current?.closest<HTMLElement>('[data-slot="table-container"]');
    if (!sc) return;
    const slack = sc.scrollWidth - sc.clientWidth;
    const next = { left: sc.scrollLeft > 0, right: sc.scrollLeft < slack - 1 };
    setEdge((p) => (p.left === next.left && p.right === next.right ? p : next));
  }, []);
  useEffect(() => {
    measureEdge();
    const sc = tableRef.current?.closest<HTMLElement>('[data-slot="table-container"]');
    if (!sc) return;
    sc.addEventListener("scroll", measureEdge, { passive: true });
    const ro = new ResizeObserver(measureEdge);
    ro.observe(sc);
    return () => {
      sc.removeEventListener("scroll", measureEdge);
      ro.disconnect();
    };
  }, [measureEdge, shownColumns.length, vms.length, loading]);
  const edgeName = edge.left ? EDGE_LEFT : undefined;
  const edgeAct = edge.right ? EDGE_RIGHT : undefined;

  // 数据源名来自真实清单而不是固定的 7 台，同步进来的是什么就筛什么。
  // 节点筛选已撤掉（2026-10-14 用户："根据节点筛选的这个去掉，因为我们前端已经不展示节点了"）：
  // 表里没有节点这一栏，留一个筛不看得见东西的下拉只会让人以为漏了一列。
  const sources = useMemo(
    () => [...new Set(vms.map((v) => v.source_host).filter((s): s is string => !!s))],
    [vms],
  );

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return vms.filter((v) => {
      if (sourceFilter !== "all" && (v.source_host ?? "") !== sourceFilter) return false;
      // 已回收的行电源列划杠，筛"运行中/已关机"时也不该被它过期的快照值捞进来
      if (powerFilter !== "all" && (v.asset_status === "recycled" || v.power_state !== powerFilter)) return false;
      if (assetFilter !== "all" && v.asset_status !== assetFilter) return false;
      if (!q) return true;
      return (
        v.name.toLowerCase().includes(q) ||
        (v.ip ?? "").toLowerCase().includes(q) ||
        // 附加地址也要搜得到：拿第二块网卡的地址找这台机器，是很常见的动作
        v.extra_ips.some((e) => e.ip.toLowerCase().includes(q)) ||
        (v.source_host ?? "").toLowerCase().includes(q) ||
        // 负责人是台账里唯一"人拿着名字来找机器"的入口，中文名与登录名都要能命中
        (v.owner_user ?? "").toLowerCase().includes(q)
      );
    });
  }, [vms, query, sourceFilter, powerFilter, assetFilter]);

  const routePage = listRouteState(params, filtered.length);
  const ledgerPage = { ...routePage, rows: filtered.slice((routePage.page - 1) * routePage.size, routePage.page * routePage.size),
    setPage: (page: number) => updateRoute({ page: page === 1 ? null : String(page) }, false),
    setSize: (size: number) => updateRoute({ pageSize: size === 50 ? null : String(size), page: null }),
  };
  const resetTableScroll = () => {
    const container = tableRef.current?.closest<HTMLElement>('[data-slot="table-container"]');
    if (container) container.scrollTop = 0;
  };
  const changePage = (page: number) => { ledgerPage.setPage(page); resetTableScroll(); };
  const changePageSize = (size: number) => { ledgerPage.setSize(size); resetTableScroll(); };
  useEffect(() => { resetTableScroll(); }, [query, sourceFilter, powerFilter, assetFilter, ledgerPage.page, ledgerPage.size]);
  useEffect(() => { measureEdge(); }, [measureEdge, ledgerPage.page, ledgerPage.size, filtered.length]);

  // 出现条件看"有没有栏被筛过"而不是命中条数变没变少：只有一个数据源时筛完仍是全量，按命中数判断就没有回退入口
  const activeFilters = [
    sourceFilter !== "all" && { label: "数据源", value: sourceFilter, clear: () => setSourceFilter("all") },
    powerFilter !== "all" && { label: "电源状态", value: powerLabel(powerFilter), clear: () => setPowerFilter("all") },
    assetFilter !== "all" && { label: "资产状态", value: ASSET_STATUS[assetFilter as (typeof ASSET_KEYS)[number]], clear: () => setAssetFilter("all") },
    query.trim() && { label: "搜索", value: query.trim(), clear: () => setQuery("") },
  ].filter(Boolean) as { label: string; value: string; clear: () => void }[];

  const clearAll = () => {
    updateRoute({ source: null, power: null, status: null, q: null, page: null });
  };

  async function onSync() {
    setSyncing(true);
    try {
      const rep = await syncVms();
      const failed = rep.hosts.filter((h) => !h.ok);
      // 一次同步只给一条结论：成功条会把错误条顶掉，两个都 show 等于把失败说没了
      if (failed.length) {
        show("err", `${failed.map((h) => `${h.host_name}：${h.error ?? "同步失败"}`).join("；")}`);
      } else {
        show("ok", `同步完成：台账 ${rep.ledger_rows} 台，新增 ${rep.created}，变更 ${rep.changed}，数据源未见 ${rep.missing}`);
      }
      await load(true);
    } catch (e) {
      show("err", e instanceof ApiError ? e.message : "同步失败，请稍后重试");
    } finally {
      setSyncing(false);
    }
  }

  async function openDetail(vm: VmRow) {
    setDetailErr(null);
    // 先把行本身铺出来，变更史随后到达：详情里字段太多，等两个请求会让人觉得点错了
    setDetail({ vm, logs: [] });
    try {
      setDetail(await fetchVmDetail(vm.id));
    } catch (e) {
      setDetailErr(e instanceof ApiError ? e.message : "变更历史加载失败");
    }
  }

  // 归属对象与负责人的候选来自「用户管理」那三张清单，只有弹窗用得上：等真要编辑时再拉，台账首屏不多三个请求
  async function loadPeople() {
    if (peopleLoaded) return;
    try {
      const [t, u, p] = await Promise.all([fetchTeams(), fetchUsers(), fetchProjects()]);
      setTeams(t);
      setUsers(u);
      setProjects(p);
      setPeopleLoaded(true);
      setPeopleErr(null);
    } catch (e) {
      setPeopleErr(e instanceof ApiError ? e.message : "人员、团队与项目清单读取失败，候选可能为空");
    }
  }

  function setField<K extends keyof EditForm>(key: K, value: EditForm[K]) {
    setForm((f) => ({ ...f, [key]: value }));
    setErrs((e) => (e[key] ? { ...e, [key]: undefined } : e));
  }

  // 选了档位就按今天把到期日推算一遍，用户要改随时能手改；长期不存在到期日
  function setDuration(v: string) {
    setForm((f) => ({
      ...f,
      planDuration: v,
      expiryDate: v === LONG_TERM ? "" : v === NONE ? f.expiryDate : expiryOfDuration(v) ?? f.expiryDate,
    }));
    setErrs((e) => ({ ...e, planDuration: undefined, expiryDate: undefined }));
  }

  function setExtraIp(i: number, patch: Partial<{ ip: string; label: string }>) {
    setForm((f) => ({
      ...f,
      extraIps: f.extraIps.map((e, k) => (k === i ? { ...e, ...patch } : e)),
    }));
    setErrs((e) => ({ ...e, extraIps: undefined }));
  }

  function addExtraIp() {
    setForm((f) => ({ ...f, extraIps: [...f.extraIps, { ip: "", label: DEFAULT_IP_LABEL }] }));
    setErrs((e) => ({ ...e, extraIps: undefined }));
  }

  function removeExtraIp(i: number) {
    setForm((f) => ({ ...f, extraIps: f.extraIps.filter((_, k) => k !== i) }));
    setErrs((e) => ({ ...e, extraIps: undefined }));
  }

  async function openEdit(vm: VmRow) {
    setErrs({});
    setForm(formOf(vm));
    setCredUser(vm.root_user ?? "root");
    setCredPwd("");
    setCredConfirm(false);
    setCredErr(null);
    setEditing(vm);
    await loadPeople();
  }

  // 抽屉正开着这一台时，字段、凭据状态和变更史都要跟着刷新，不然编辑完看到的还是旧值
  async function refreshDetail(vmId: number) {
    if (detail?.vm.id !== vmId) return;
    try {
      setDetail(await fetchVmDetail(vmId));
    } catch (e) {
      setDetailErr(e instanceof ApiError ? e.message : "变更历史加载失败");
    }
  }

  // 凭据一改，台账列表那一列和开着的抽屉都要跟着变，否则"已登记"会赖在原地说谎
  async function afterCredChange(vmId: number) {
    await Promise.all([load(true).catch(() => undefined), refreshDetail(vmId)]);
  }

  // 清除密码不等保存：确认完直接删，删完这一行立刻回到"未登记"，不给反复点的余地
  async function clearCredNow() {
    if (!editing) return;
    setCredDeleting(true);
    try {
      await deleteCredential(editing.id);
      const name = editing.name;
      setEditing({ ...editing, has_credential: false, root_user: null });
      setCredPwd("");
      setCredUser("root");
      setCredConfirm(false);
      await afterCredChange(editing.id);
      show("ok", `已清除 ${name} 的 Root 密码`);
    } catch (e) {
      show("err", e instanceof ApiError ? e.message : "清除失败，请稍后重试");
    } finally {
      setCredDeleting(false);
    }
  }

  async function saveEdit() {
    if (!editing) return;
    const bizChanged = JSON.stringify(payloadOf(form)) !== JSON.stringify(payloadOf(formOf(editing)));
    const pwdWritten = credPwd.length > 0;
    // 一栏没改就不发请求：后端本来也会原样返回，但点"保存登记"该有个如实的回应
    if (!bizChanged && !pwdWritten) {
      setEditing(null);
      show("ok", `${editing.name} 没有需要保存的修改`);
      return;
    }
    setSaving(true);
    setCredErr(null);
    try {
      let savedName = editing.name;
      if (bizChanged) {
        const row = await updateVm(editing.id, payloadOf(form));
        savedName = row.name;
      }
      if (pwdWritten) {
        await saveCredential(editing.id, { root_user: credUser.trim() || "root", password: credPwd });
      }
      const wasRegistered = editing.has_credential;
      setEditing(null);
      setCredPwd("");
      await load(true);
      show("ok", bizChanged
        ? `已保存 ${savedName} 的登记信息${pwdWritten ? (wasRegistered ? "，Root 密码已更新" : "，Root 密码已登记") : ""}`
        : `${savedName} 的 Root 密码${wasRegistered ? "已更新" : "已登记"}`);
      await refreshDetail(editing.id);
    } catch (e) {
      const msg = e instanceof ApiError ? e.message : "保存失败，请稍后重试";
      show("err", msg);
      if (e instanceof ApiError && e.status === 422) {
        const key = fieldOfError(msg);
        if (key) setErrs({ [key]: msg });
        else if (/Root/.test(msg)) setCredErr(msg);
      }
    } finally {
      setSaving(false);
    }
  }

  function closeCreate() {
    setCreating(false);
    setForm(EMPTY_FORM);
    setErrs({});
    setCredUser("root");
    setCredPwd("");
    setCredErr(null);
  }

  async function openCreate() {
    closeCreate();
    setCreating(true);
    await loadPeople();
  }

  // 手动登记：台账先建档，Root 密码紧接着走它自己的接口（POST /vms 不碰密文）
  async function saveCreate() {
    setSaving(true);
    setCredErr(null);
    let created: VmRow | null = null;
    const pwdWritten = credPwd.length > 0;
    try {
      created = await createVm(createPayloadOf(form));
      if (pwdWritten) {
        await saveCredential(created.id, { root_user: credUser.trim() || "root", password: credPwd });
      }
      const name = created.name;
      closeCreate();
      await load(true).catch(() => undefined);
      show("ok", `已登记 ${name} 的台账${pwdWritten ? "与 Root 密码" : ""}`);
    } catch (e) {
      const msg = e instanceof ApiError ? e.message : "登记失败，请稍后重试";
      // 档已经建了，就不能把弹窗停在原地等重试——再点一次就是第二条记录
      if (created) {
        closeCreate();
        await load(true).catch(() => undefined);
        show("err", `${created.name} 的台账已建好，Root 密码没写进去：${msg}`);
        return;
      }
      show("err", msg);
      if (e instanceof ApiError && e.status === 422) {
        const key = fieldOfError(msg);
        if (key) setErrs({ [key]: msg });
        else if (/Root/.test(msg)) setCredErr(msg);
      }
    } finally {
      setSaving(false);
    }
  }

  // 启停：只有 在用↔停用 两态能由这个按钮切，其余状态后端会返 409，页面也不给入口
  async function onToggleStatus(v: VmRow) {
    const next: "in_use" | "stopped" = v.asset_status === "in_use" ? "stopped" : "in_use";
    setStatusBusy(v.id);
    try {
      await toggleVmStatus(v.id, next);
      await Promise.all([load(true).catch(() => undefined), refreshDetail(v.id)]);
      show("ok", `${v.name} 已切换为${ASSET_STATUS[next]}`);
    } catch (e) {
      show("err", e instanceof ApiError ? e.message : "状态切换失败，请稍后重试");
    } finally {
      setStatusBusy(null);
    }
  }

  // 删除是一次动作：确认即生效，不等"保存"，成功后这一行从表里消失、开着的抽屉一起关掉
  async function confirmDelete() {
    if (!deleting) return;
    const target = deleting;
    setDeleteBusy(target.id);
    try {
      const r = await deleteVm(target.id);
      setDeleting(null);
      if (detail?.vm.id === target.id) setDetail(null);
      if (editing?.id === target.id) setEditing(null);
      await load(true).catch(() => undefined);
      show("ok", `已删除 ${r.name} 的台账记录（变更历史保留 ${r.logs_kept} 条）`);
    } catch (e) {
      show("err", e instanceof ApiError ? e.message : "删除失败，请稍后重试");
    } finally {
      setDeleteBusy(null);
    }
  }

  const nameOf = (u: UserRow) => u.display_name || u.username;

  // 负责人档案的显示口径与后端 COALESCE 一致：有中文名用中文名，否则退回登录名
  const ownerUserOptions = useMemo<PickerOption[]>(
    () => [
      { value: NONE, label: "暂不指定", keywords: "none 无 清空 暂不指定" },
      ...users.map((u) => ({ value: String(u.id), label: nameOf(u), sub: u.username, hint: u.team_name ?? undefined })),
    ],
    [users],
  );

  // 归属对象存的是名字而不是外键，候选跟着资产类型走；台账里的原值不在清单上时也要留得住。
  // 「项目」这一档的候选来自项目管理那张清单（第一百一十二轮），所以三档三种来源，不再是两档
  const objectKind = form.ownerType === "personal" ? "人员" : form.ownerType === "project" ? "项目" : "团队";
  // 停用的项目不进候选：这一栏存的是名字，将来按名字对账时停用项认不出，摆出来就是假入口
  const liveProjects = useMemo(() => projects.filter((p) => p.status === 1), [projects]);
  const ownerOptions = useMemo<PickerOption[]>(() => {
    const base: PickerOption[] =
      objectKind === "人员"
        ? users.map((u) => ({ value: nameOf(u), label: nameOf(u), sub: u.username, hint: u.team_name ?? undefined }))
        : objectKind === "项目"
          ? liveProjects.map((p) => ({ value: p.name, label: p.name, hint: `${p.members} 人` }))
          : teams.map((t) => ({ value: t.name, label: t.name, hint: `${t.members} 人` }));
    const cur = form.ownerObject.trim();
    if (cur && !base.some((o) => o.value === cur)) {
      return [{ value: cur, label: cur, sub: "沿用台账里的原值" }, ...base];
    }
    return base;
  }, [objectKind, form.ownerObject, teams, users, liveProjects]);

  // 台账里可能还存着旧版自由文本写的时长，档位下拉得容得下它——原值排在最前，不改就不丢
  const durationOptions = useMemo(() => {
    const cur = form.planDuration;
    return cur && cur !== NONE && !PLAN_DURATIONS.includes(cur) ? [cur, ...PLAN_DURATIONS] : PLAN_DURATIONS;
  }, [form.planDuration]);

  // 候选来自另一次请求：还在读、读到了但没匹配上、压根没登记过，是三回事，不能一律写成"没有匹配"
  const emptyCandidates = (kind: "团队" | "人员" | "项目") => {
    if (peopleErr) return `清单没读到，${kind}名称可直接填写`;
    if (!peopleLoaded) return "正在读取人员、团队与项目…";
    const count = kind === "团队" ? teams.length : kind === "项目" ? liveProjects.length : users.length;
    if (count) return `没有匹配的${kind}`;
    if (kind === "项目" && projects.length) return "这些项目都已停用，先到「用户管理 → 项目管理」启用";
    return `还没有${kind}，先到${kind === "项目" ? "「用户管理 → 项目管理」新增" : "「人员与团队」登记"}`;
  };

  // 手动登记模式下库里还没有这一行，也就没有"已登记的密码"可说，placeholder 与清除入口都跟着变
  const credRegistered = !!editing?.has_credential;

  return (
    // 整页一个 TooltipProvider：IP 格子的悬停提示要用，不必每格挂一个
    <TooltipProvider delayDuration={200}>
    <div data-ui-surface="ledger" className="ledger-page">
      <ToastHost items={toasts} onClose={dismiss} />


      {loadErr && (
        <div className="flex items-center justify-between rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
          <span>{loadErr}</span>
          <Button variant="outline" size="sm" className={actionBtn} onClick={() => load()}>
            重试
          </Button>
        </div>
      )}

      <Card className={cn("ledger-panel", loading && !vms.length && "relative overflow-hidden")}>
        <NetworkHeading title="台账清单" icon={Server}>
          <div className="ledger-actions">
            <Button variant="outline" size="sm" className={actionBtn} onClick={() => load()} disabled={loading}>
              <RefreshCw className={cn("mr-1 h-3 w-3", loading && "animate-spin")} /> 刷新
            </Button>
            <Button
              variant="outline"
              size="sm"
              className={actionBtn}
              onClick={() => downloadCsv(filtered)}
              disabled={filtered.length === 0}
            >
              <Download className="mr-1 h-3 w-3" /> 导出 CSV
            </Button>
            {canEdit && (
              // 手动登记是同步之外的第二条建档路子：数据源里没有的机器也能进台账
              <Button variant="outline" size="sm" className={actionBtn} onClick={openCreate}>
                <Plus className="mr-1 h-3 w-3" /> 手动登记
              </Button>
            )}
            {isAdmin && (
              <Button size="sm" className={actionBtn} onClick={onSync} disabled={syncing}>
                {syncing ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : <Server className="mr-1 h-3 w-3" />}
                {syncing ? "同步中" : "从数据源同步"}
              </Button>
            )}
          </div>
        </NetworkHeading>
        <CardContent className="ledger-filters">
          <div className="ledger-filter-row">
            <NetworkSearch value={query} onChange={setQuery} placeholder="搜索名称、IP、数据源或负责人" />
            {/* 下拉默认项直接叫维度名（数据源 / 电源状态 / 资产状态），不再写"全部 XX"：
                没筛的时候这四个字是噪声，筛了以后触发器显示的就是选中值本身 */}
            <AppSelect label="数据源" value={sourceFilter} onChange={setSourceFilter} options={[{ value: "all", label: "数据源" }, ...sources.map(value => ({ value, label: value }))]} />
            <AppSelect label="电源状态" value={powerFilter} onChange={setPowerFilter} options={[{ value: "all", label: "电源状态" }, { value: "running", label: "运行中" }, { value: "stopped", label: "已关机" }]} />
            <AppSelect label="资产状态" value={assetFilter} onChange={setAssetFilter} options={[{ value: "all", label: "资产状态" }, ...ASSET_KEYS.map(value => ({ value, label: ASSET_STATUS[value] }))]} />
            <span className="ledger-total">{filtered.length.toLocaleString()} / {vms.length.toLocaleString()} 台</span>
          </div>
          {activeFilters.length > 0 && <div className="ledger-active-filters">
              {/* 生效中的筛选摊成 chips：一眼看清按哪几栏筛的，每片能单独撤，不必整组重来 */}
              {activeFilters.map((f) => (
                <AppTooltip key={f.label} content={`取消按${f.label}筛选`}><button
                  onClick={f.clear}
                  aria-label={`取消按${f.label}筛选`}
                  className="flex h-7 max-w-[220px] items-center gap-1 rounded-full border border-slate-200 bg-slate-50 py-0 pl-2.5 pr-2 text-xs text-slate-600 transition-colors hover:border-slate-300 hover:bg-slate-100"
                >
                  <span className="text-slate-400">{f.label}</span>
                  <span className="truncate text-slate-900">{f.value}</span>
                  <X className="h-3 w-3 shrink-0 text-slate-400" />
                </button></AppTooltip>
              ))}
              {activeFilters.length > 0 && (
                <Button
                  variant="outline"
                  size="sm"
                  onClick={clearAll}
                  className="h-7 gap-1 border-slate-200 px-2 text-xs text-slate-600 hover:bg-slate-50 hover:text-slate-900"
                >
                  <X className="h-3.5 w-3.5" />
                  清除筛选
                </Button>
              )}
          </div>}
        </CardContent>
        <CardContent className="ledger-table-body">
          <Table ref={tableRef} className="ledger-table">
            <TableHeader>
              <TableRow className="bg-slate-50">
                {shownColumns.map((c) => (
                  <TableHead key={c.key} className={cn(headCell, c.headCls, c.key === "name" && edgeName)}>{c.label}</TableHead>
                ))}
                {/* 「显示列」的入口放在操作表头里，不另起一列：多一列就多一处列宽，
                    而这个动作既不属于某一行也不是操作按钮。审计查看者今天没有操作列，
                    但挑看不看哪几栏是阅读需求、和编辑权无关，所以这一格照样给他渲染，
                    只是不写「操作」两字——底下没有按钮，挂着个栏名反而像漏了东西 */}
                <TableHead className={cn(headCell, FREEZE_ACT_HEAD, "text-right", edgeAct, canEdit || canApplyRecycle ? "w-36" : "w-9")}>
                  <span className="flex items-center justify-end gap-1">
                    {(canEdit || canApplyRecycle) && "操作"}
                    <ColumnPicker
                      cols={cols}
                      onToggle={toggleColumn}
                      onReset={() => applyCols(EMPTY_COLS, true)}
                    />
                  </span>
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {loading && vms.length === 0 ? (
                <TableSkeleton rows={8} cols={shownColumns.length + 1} actions="icons" />
              ) : vms.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={shownColumns.length + 1}>
                    <div className="flex flex-col items-center gap-2 py-10 text-center">
                      <Server className="h-6 w-6 text-slate-300" />
                      <div className="text-xs text-slate-500">
                        台账还是空的。{isAdmin ? "点右上角「从数据源同步」拉取 PVE 清单。" : "等管理员同步后即可看到虚拟机清单。"}
                      </div>
                    </div>
                  </TableCell>
                </TableRow>
              ) : filtered.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={shownColumns.length + 1}>
                    <div className="py-8 text-center text-xs text-slate-500">没有符合筛选条件的记录。</div>
                  </TableCell>
                </TableRow>
              ) : (
                ledgerPage.rows.map((v, i) => (
                  <TableRow
                    // 台账内部 id 才是每行唯一的：手动登记的行没有数据源、VMID 恒为 0，
                    // 按「数据源-节点-VMID」做键会把两台手动机器认成同一行
                    key={v.id}
                    className="group cursor-pointer hover:bg-slate-50"
                    onClick={() => openDetail(v)}
                  >
                    {shownColumns.map((c) => (
                      <TableCell key={c.key} className={cn(c.cls, c.key === "name" && edgeName)}>{c.cell(v, (ledgerPage.page - 1) * ledgerPage.size + i)}</TableCell>
                    ))}
                    {/* 这一格和上面那个表头配对，永远渲染：审计查看者没有按钮，
                        但少一个格子就少一段行底边框，表尾会短掉一截 */}
                    <TableCell className={cn("text-right", FREEZE_ACT, edgeAct,
                      canEdit || canApplyRecycle ? "w-36" : "w-9")}>
                      {/* 宽度写死成最满的一行（编辑 + 启停 + 删除三枚图标）：列宽跟着某一行的按钮数走，
                          第一次停用一台机器时整张表都会移位 */}
                      {(canEdit || canApplyRecycle) && (
                        <div className="ml-auto flex w-36 items-center justify-end gap-1">
                          {canEdit && <>
                          {/* 停用行保留禁用的编辑入口，统一提示挂在外层以支持 hover。 */}
                          <AppTooltip content="编辑"><span className="shrink-0" tabIndex={v.asset_status === "stopped" ? 0 : undefined}>
                            <Button
                              variant="ghost"
                              size="sm"
                              className="h-7 w-7 p-0 text-slate-500 hover:text-slate-900 disabled:text-slate-300 disabled:hover:text-slate-300"
                              aria-label="编辑"
                              disabled={v.asset_status === "stopped"}
                              onClick={(e) => {
                                e.stopPropagation();
                                openEdit(v);
                              }}
                            >
                              <SquarePen className="h-3.5 w-3.5" />
                            </Button>
                          </span></AppTooltip>
                          {/* 启停只处理在用↔停用：其余三态各有自己的流程，页面上不给入口，后端也会挡。
                              图标与配色统一：绿色播放=启用，琥珀色斜杠=停用 */}
                          {(v.asset_status === "in_use" || v.asset_status === "stopped") && (
                            <AppTooltip content={v.asset_status === "in_use" ? "停用" : "启用"}><Button
                              variant="ghost"
                              size="sm"
                              className="h-7 w-7 shrink-0 p-0"
                              aria-label={v.asset_status === "in_use" ? "停用" : "启用"}
                              disabled={statusBusy === v.id}
                              onClick={(e) => {
                                e.stopPropagation();
                                onToggleStatus(v);
                              }}
                            >
                              <StatusActionIcon enabled={v.asset_status === "in_use"} busy={statusBusy === v.id} />
                            </Button></AppTooltip>
                          )}
                          </>}
                          {canApplyRecycle && <AppTooltip content={v.asset_status === "in_use" ? "请先停用资产，再申请回收" : "申请回收"}><span className="shrink-0" tabIndex={v.asset_status === "in_use" ? 0 : undefined}><Button variant="ghost" size="sm" className="h-7 w-7 shrink-0 p-0 text-slate-500 hover:text-[var(--brand)]" aria-label={`申请回收 ${v.name}`} disabled={v.asset_status === "in_use" || v.asset_status === "recycled" || recycleLoadingId === v.id} onClick={(e) => { e.stopPropagation(); void openRecycleApplication(v); }}>{recycleLoadingId === v.id ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Recycle className="h-3.5 w-3.5" />}</Button></span></AppTooltip>}
                          {/* 在用行保留禁用入口，统一提示挂在外层以支持 hover。 */}
                          {canEdit && <AppTooltip content="删除台账"><span className="shrink-0" tabIndex={v.asset_status === "in_use" ? 0 : undefined}>
                            <Button
                              variant="ghost"
                              size="sm"
                              className="h-7 w-7 shrink-0 p-0 text-slate-500 hover:text-rose-600 disabled:text-slate-300 disabled:hover:text-slate-300"
                              aria-label="删除"
                              disabled={v.asset_status === "in_use" || deleteBusy === v.id}
                              onClick={(e) => {
                                e.stopPropagation();
                                setDeleting(v);
                              }}
                            >
                              {deleteBusy === v.id
                                ? <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                : <Trash2 className="h-3.5 w-3.5" />}
                            </Button>
                          </span></AppTooltip>}
                        </div>
                      )}
                    </TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>

        </CardContent>
        <LedgerPagination {...ledgerPage} setPage={changePage} setSize={changePageSize} />
        {loading && vms.length === 0 && <Sweep />}
      </Card>

      {/* 删除要说清"删的是什么、留的是什么"：台账行连同它的附加地址与密文一起走，
          变更历史留在库里；这台机器在 PVE 上不受影响，下次同步还能不能再见到它取决于数据源 */}
      <AlertDialog open={!!deleting} onOpenChange={(o) => !o && deleteBusy === null && setDeleting(null)}>
        <AlertDialogContent data-ui-surface="ledger" className="sm:max-w-md">
          <AlertDialogHeader>
            <AlertDialogTitle className="text-sm">
              删除 {deleting?.name} 的台账记录？
            </AlertDialogTitle>
            <AlertDialogDescription className="text-xs leading-5">
              删的是资界里的这条登记：{deleting?.source_host ?? "无数据源"} / {deleting?.node} /
              VMID {deleting?.vmid}，{deleting ? deleteScope(deleting) : ""}。
              变更历史保留，谁登过什么还在时间线上。
              PVE 那边什么都不动——这台机器若仍在数据源里，下次同步会按新记录重新纳管。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel className="h-8 text-xs">取消</AlertDialogCancel>
            <AlertDialogAction
              className="h-8 bg-rose-600 text-xs text-white hover:bg-rose-700"
              disabled={deleteBusy === deleting?.id}
              onClick={(e) => {
                e.preventDefault();
                confirmDelete();
              }}
            >
              {deleteBusy === deleting?.id && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}
              确认删除
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {detail && (
        <Sheet open onOpenChange={(o) => !o && setDetail(null)}>
          <SheetContent data-ui-surface="ledger" side="right" className="w-[min(90vw,640px)] overflow-hidden">
            <ScrollArea className="h-full">
              <SheetHeader className="pb-4">
                <SheetTitle className="flex items-center gap-2">
                  <span className="text-lg">{detail.vm.name}</span>
                  <Badge variant="outline" className="border-sky-200 bg-sky-50 text-sky-700">VMID {detail.vm.vmid}</Badge>
                </SheetTitle>
                <SheetDescription className="text-sm text-slate-500">
                  {detail.vm.source_host ?? "无数据源"} · {detail.vm.node} · <Spec vm={detail.vm} />
                </SheetDescription>
              </SheetHeader>

              <div className="space-y-4 px-4 pb-6">
                <div className="grid grid-cols-2 gap-3">
                  <Info label="存活状态" value={<LivenessChip k={detail.vm.liveness} label={detail.vm.liveness_label} />} />
                  <Info label="电源状态" value={<PowerBadge vm={detail.vm} />} />
                  <Info label="资产类型" value={detail.vm.owner_type ? OWNER_TYPE[detail.vm.owner_type] ?? detail.vm.owner_type : <span className="text-xs text-slate-400">未设置</span>} />
                  <Info label="归属对象" value={dash(detail.vm.owner_object)} />
                  <Info label="负责人" value={dash(detail.vm.owner_user)} />
                  <Info label="资产标签" value={detail.vm.env ? <EnvBadge env={ENV[detail.vm.env as keyof typeof ENV] as Env} /> : <span className="text-xs text-slate-400">{ENV_UNKNOWN}</span>} />
                  <Info label="重要等级" value={detail.vm.importance ? <ImpBadge imp={IMPORTANCE[detail.vm.importance as keyof typeof IMPORTANCE] as Importance} /> : <span className="text-xs text-slate-400">未设置</span>} />
                  <Info label="计划使用时长" value={dash(detail.vm.plan_duration)} />
                  <Info label="到期日期" value={<ExpiryText date={detail.vm.expiry_date} />} />
                  <Info label="资产状态" value={<AssetBadge status={ASSET_STATUS[detail.vm.asset_status] as AssetStatus} />} />
                  <Info
                    label="IP 地址"
                    // 与台账表格同一只单元格：主 IP 摊开、附加地址收成 +N 角标、悬停看全量
                    value={<IpCell vm={detail.vm} />}
                  />
                  {/* 主网卡 MAC 是同步逐台读虚拟机配置填的；空只可能是那一次没读到，不是这台机器没有网卡 */}
                  <Info
                    label="MAC 地址"
                    value={detail.vm.mac ?? <span className="text-xs text-slate-400">数据源未读到</span>}
                  />
                  <Info label="IP 来源" value={dash(detail.vm.ip_source)} />
                  <Info label="Root 账户" value={detail.vm.has_credential ? dash(detail.vm.root_user) : <span className="text-xs text-slate-400">未登记</span>} />
                  <Info
                    label="Root 密码"
                    value={
                      <RootCredCell
                        vm={detail.vm}
                        canEdit={canEdit}
                        frozen={detail.vm.asset_status === "stopped"}
                        onChanged={() => afterCredChange(detail.vm.id)}
                        show={show}
                      />
                    }
                  />
                  <Info label="用途说明" value={dash(detail.vm.purpose)} />
                  <Info label="备注" value={dash(detail.vm.remark)} />
                  {/* PVE 侧的创建时间只有较新版本建的机器才带，读不到就是数据源没记，不拿纳管时间冒充 */}
                  <Info
                    label="PVE 创建时间"
                    value={detail.vm.created_at_pve ?? <span className="text-xs text-slate-400">数据源未记录</span>}
                  />
                  <Info label="最近变更" value={dash(detail.vm.updated_at)} />
                  <Info label="录入责任人" value={dash(detail.vm.registrar)} />
                </div>

                <Separator />

                <div>
                  <h3 className="mb-2 text-sm font-semibold tracking-tight">证据链</h3>
                  <div className="grid grid-cols-2 gap-3">
                    <Info label="数据源" value={dash(detail.vm.source_host)} />
                    <Info label="集群内节点" value={detail.vm.node} />
                    <Info label="首次同步发现" value={dash(detail.vm.first_seen_sync_at)} />
                    <Info label="最近一次确认存在" value={dash(detail.vm.last_seen_sync_at)} />
                    <Info label="数据源未见起始" value={dash(detail.vm.missing_since)} />
                    {detail.vm.superseded_at && (
                      <Info
                        label="被同号新机器取代于"
                        value={<span className="text-rose-700">{detail.vm.superseded_at}</span>}
                      />
                    )}
                    <Info label="台账登记时间" value={dash(detail.vm.created_at)} />
                  </div>
                </div>

                <Separator />

                <div>
                  <h3 className="mb-2 text-sm font-semibold tracking-tight">变更历史</h3>
                  {detailErr && (
                    <div className="mb-2 rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                      {detailErr}
                    </div>
                  )}
                  {!detailErr && detail.logs.length === 0 && (
                    <div className="py-4 text-center text-xs text-slate-500">还没有变更记录。</div>
                  )}
                  <div className="space-y-2">
                    {detail.logs.map((h: ChangeLog, i: number) => (
                      <div key={`${h.occurred_at}-${i}`} className="rounded-md border border-slate-200 bg-white p-2.5 text-sm">
                        <div className="flex items-center justify-between">
                          <span className="font-medium">{fieldLabel(h.field)}</span>
                          <span className="text-xs text-slate-500">{h.occurred_at}</span>
                        </div>
                        <div className="mt-1 text-xs text-slate-600">
                          {/* 密码访问没有"旧值 → 新值"可言，只写这一次做了什么，与审计页同一口径 */}
                          {h.event_type === "pwd_access" ? (
                            <span className="font-medium">{valueLabel(h.new_value) ?? "-"}</span>
                          ) : (
                            <>
                              <span className="text-slate-400 line-through decoration-slate-300">{h.old_value ?? "-"}</span>
                              <span className="mx-1 text-slate-400">→</span>
                              <span className="font-medium">{valueLabel(h.new_value) ?? "-"}</span>
                            </>
                          )}
                          <span className="text-slate-400"> by {h.operator}</span>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              </div>

              <SheetFooter className="mt-6 flex-row items-center justify-end gap-2 border-t border-slate-200 pt-4">
                <Button variant="outline" size="sm" onClick={() => setDetail(null)}>关闭</Button>
                {canApplyRecycle && <AppTooltip content={detail.vm.asset_status === "in_use" ? "请先停用资产，再申请回收" : "申请回收"}><span tabIndex={detail.vm.asset_status === "in_use" ? 0 : undefined}><Button variant="outline" size="sm" disabled={detail.vm.asset_status === "in_use" || detail.vm.asset_status === "recycled" || recycleLoadingId === detail.vm.id} onClick={() => { void openRecycleApplication(detail.vm); }}>{recycleLoadingId === detail.vm.id ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : <Recycle className="mr-1 h-3 w-3" />}申请回收</Button></span></AppTooltip>}
                {/* 停用的机器在抽屉里也只有这两条路：启用（回到行内按钮）与删除，动笔的入口一律不给。
                    删除按钮到处都给，只在「在用」这一态原地禁用——它得先由人按下停用 */}
                {canEdit && (
                  <AppTooltip content="删除台账"><span>
                    <Button
                      variant="outline"
                      size="sm"
                      className="border-rose-200 text-rose-600 hover:bg-rose-50 hover:text-rose-700 disabled:border-slate-200 disabled:text-slate-300 disabled:hover:bg-transparent"
                      disabled={detail.vm.asset_status === "in_use"}
                      onClick={() => setDeleting(detail.vm)}
                    >
                      <Trash2 className="mr-1 h-3 w-3" /> 删除记录
                    </Button>
                  </span></AppTooltip>
                )}
                {canEdit && (
                  <AppTooltip content="编辑"><span>
                    <Button
                      size="sm"
                      disabled={detail.vm.asset_status === "stopped"}
                      onClick={() => openEdit(detail.vm)}
                    >
                      <SquarePen className="mr-1 h-3 w-3" /> 编辑属性
                    </Button>
                  </span></AppTooltip>
                )}
              </SheetFooter>
            </ScrollArea>
          </SheetContent>
        </Sheet>
      )}

      <Dialog open={!!recyclePreview} onOpenChange={(open) => { if (!open) setRecyclePreview(null); }}>
        <DialogContent data-ui-surface="ledger" className="sm:max-w-lg">
          <DialogHeader><DialogTitle>申请回收</DialogTitle><DialogDescription>为资产发起回收申请，交由系统管理组核实和处置。</DialogDescription></DialogHeader>
          <div className="space-y-4">
            <div className="grid grid-cols-2 gap-x-4 gap-y-3 rounded-lg border border-slate-200 bg-slate-50/70 p-4 text-xs">
              <div><div className="text-slate-500">资产名称</div><div className="mt-1 break-words font-medium text-slate-800">{recyclePreview?.name ?? "—"}</div></div>
              <div><div className="text-slate-500">IP 地址</div><div className="mt-1 break-all font-medium text-slate-800">{recyclePreview?.ip ?? "未登记"}</div></div>
              <div><div className="text-slate-500">资产负责人</div><div className="mt-1 font-medium text-slate-800">{recyclePreview?.owner_user ?? "未登记"}</div></div>
              <div><div className="text-slate-500">数据源 / VMID</div><div className="mt-1 break-words font-medium text-slate-800">{recyclePreview?.source_host ?? "未登记"} / {recyclePreview?.vmid ?? "—"}</div></div>
            </div>
            <div className="space-y-2"><Label htmlFor="recycle-preview-reason">回收原因 <span className="text-rose-600">*</span></Label><textarea id="recycle-preview-reason" value={recycleLoadedVmId === recyclePreview?.id ? recycleReason : ""} onChange={(e) => setRecycleReason(e.target.value)} disabled={!!recycleApplication} maxLength={200} rows={3} placeholder={recycleLoadedVmId !== recyclePreview?.id ? "正在读取回收申请…" : "例如：用户反馈不再使用，申请回收"} className="w-full resize-y rounded-md border border-slate-200 bg-background px-3 py-2 text-sm outline-none focus:ring-2 focus:ring-[var(--brand-ring)] disabled:cursor-not-allowed disabled:border-slate-200 disabled:bg-slate-100 disabled:text-slate-500 disabled:opacity-100" /><p className="text-right text-[11px] text-slate-400">{recycleLoadedVmId === recyclePreview?.id ? recycleReason.length : 0} / 200</p></div>
            <div className="rounded-lg bg-slate-50 p-3 text-xs text-slate-500">
              <span className="font-medium text-slate-700">回收申请流程</span>
              <ol className="mt-3 flex flex-col gap-2 sm:flex-row sm:items-stretch sm:gap-0" aria-label="申请回收后的流程">
                {[{ title: "提交申请", note: "记录回收原因" }, { title: "管理组核实", note: "确认回收需求" }, { title: "实际处置", note: "人工操作处置" }, { title: "确认闭环", note: "记录处置说明" }].map((step, index, steps) => <li key={step.title} className="flex min-w-0 flex-1 items-stretch"><div aria-current={recycleApplication && index === ({ management_review: 1, physical_disposal: 2, closed: 3 }[recycleApplication.workflow_stage ?? "management_review"]) ? "step" : undefined} className={cn("flex min-w-0 flex-1 flex-col justify-center rounded-[var(--radius)] border border-[var(--brand-border)] bg-[var(--card)] px-2 py-2.5 text-center shadow-sm", recycleApplication && index === ({ management_review: 1, physical_disposal: 2, closed: 3 }[recycleApplication.workflow_stage ?? "management_review"]) && "border-[var(--brand)] bg-[var(--brand-soft)] ring-2 ring-[var(--brand-ring)]")}><span className="text-xs font-semibold text-[var(--brand)]">{step.title}</span><span className="mt-1 text-[11px] leading-4 text-[var(--muted-foreground)]">{step.note}</span></div>{index < steps.length - 1 && <span aria-hidden="true" className="hidden w-4 shrink-0 items-center justify-center text-[var(--brand)] sm:flex"><ChevronRight className="h-4 w-4" /></span>}</li>)}
              </ol>
            </div>
          </div>
          {recycleError && <p role="alert" className="text-xs text-rose-600">{recycleError}</p>}
          <DialogFooter><Button variant="outline" size="sm" disabled={recycleBusy} onClick={() => setRecyclePreview(null)}>取消</Button><Button size="sm" disabled={recycleBusy || !!recycleApplication || recycleLoadedVmId !== recyclePreview?.id || !recycleReason.trim()} onClick={async () => { if (!recyclePreview || recycleBusy || recycleApplication || recycleLoadedVmId !== recyclePreview.id) return; setRecycleBusy(true); try { await requestRecycle(recyclePreview.id, recycleReason.trim()); show("ok", `已为「${recyclePreview.name}」提交回收申请`); setRecyclePreview(null); } catch (e) { setRecycleError(e instanceof Error ? e.message : "提交失败，请稍后重试"); } finally { setRecycleBusy(false); } }}>{recycleBusy && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}提交申请</Button></DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 编辑与手动登记共用这一只弹窗：字段区一模一样，只是登记模式多一段身份与规格、
          少一条已经存在的台账。抄一份 markup 就会有两套要对齐的规矩 */}
      {(editing || creating) && (
        <Dialog open onOpenChange={(o) => { if (!o) (editing ? setEditing(null) : closeCreate()); }}>
          <DialogContent data-ui-surface="ledger" className="scroll-slim max-h-[calc(100vh-4rem)] overflow-y-auto sm:max-w-xl">
            <DialogHeader>
              <DialogTitle>{editing ? "编辑登记信息" : "手动登记虚拟机"}</DialogTitle>
              {editing && (
                <DialogDescription className="text-xs">
                  {editing.name} · {editing.source_host ?? "无数据源"} · {editing.node} · VMID {editing.vmid}
                </DialogDescription>
              )}
            </DialogHeader>

            {creating && (
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1.5">
                  <Label className="text-xs">名称</Label>
                  <Input
                    placeholder="这台机器叫什么"
                    className={`h-8 text-xs ${errs.name ? "border-rose-400" : ""}`}
                    maxLength={128}
                    value={form.name}
                    onChange={(e) => setField("name", e.target.value)}
                  />
                  <FieldError msg={errs.name} />
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs">节点</Label>
                  <Input
                    placeholder="它所在的来源，如 阿里云 / 自管机房"
                    className={`h-8 text-xs ${errs.node ? "border-rose-400" : ""}`}
                    maxLength={64}
                    value={form.node}
                    onChange={(e) => setField("node", e.target.value)}
                  />
                  <FieldError msg={errs.node} />
                </div>

                {/* 电源状态库里只有两态，没有"未知"可存，所以这一栏必须自己挑，不给默认值 */}
                <div className="space-y-1.5">
                  <Label className="text-xs">电源状态</Label>
                  <Select value={form.powerState} onValueChange={(v) => setField("powerState", v)}>
                    <SelectTrigger className={`h-8 w-full text-xs ${errs.powerState ? "border-rose-400" : ""}`}>
                      <SelectValue placeholder="选择电源状态" />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="running">运行中</SelectItem>
                      <SelectItem value="stopped">已关机</SelectItem>
                    </SelectContent>
                  </Select>
                  <FieldError msg={errs.powerState} />
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs">CPU 核数</Label>
                  <Input
                    placeholder="留空即不登记"
                    className={`h-8 text-xs ${errs.cpu ? "border-rose-400" : ""}`}
                    value={form.cpu}
                    onChange={(e) => setField("cpu", e.target.value)}
                  />
                  <FieldError msg={errs.cpu} />
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs">内存 MB</Label>
                  <Input
                    placeholder="留空即不登记"
                    className={`h-8 text-xs ${errs.memoryMb ? "border-rose-400" : ""}`}
                    value={form.memoryMb}
                    onChange={(e) => setField("memoryMb", e.target.value)}
                  />
                  <FieldError msg={errs.memoryMb} />
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs">磁盘 GB</Label>
                  <Input
                    placeholder="留空即不登记"
                    className={`h-8 text-xs ${errs.diskGb ? "border-rose-400" : ""}`}
                    value={form.diskGb}
                    onChange={(e) => setField("diskGb", e.target.value)}
                  />
                  <FieldError msg={errs.diskGb} />
                </div>
              </div>
            )}

            <div className="grid grid-cols-2 gap-3">
              {peopleErr && (
                <div className="col-span-2 rounded-md border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-[11px] text-amber-700">
                  {peopleErr}，归属对象可先直接填写文字
                </div>
              )}

              <div className="col-span-2 space-y-1.5">
                <Label className="text-xs">IP 地址</Label>
                {/* 一台机器最多 7 个地址：主 IP 固定叫「主IP」不给选，其余每条自己挑一个用途标签。
                    三列栅格让主 IP 那一格横跨标签列+移除列，右边缘和下面的垃圾桶对齐 */}
                <div className={IP_ROW}>
                  <Input
                    placeholder="主地址，如 192.0.2.80"
                    className={`h-8 text-xs ${errs.ip ? "border-rose-400" : ""}`}
                    value={form.ip}
                    onChange={(e) => setField("ip", e.target.value)}
                  />
                  <span className="col-span-2 grid h-8 place-items-center rounded-md border border-slate-200 bg-slate-50 text-xs text-slate-500">
                    {MAIN_IP_LABEL}
                  </span>
                </div>
                <FieldError msg={errs.ip} />
                {/* 多网卡就一条一个：附加地址单独存，网段占用与地址探测才会把它们也算成已用 */}
                {form.extraIps.map((entry, i) => (
                  <div key={i} className={IP_ROW}>
                    <Input
                      placeholder={`附加地址 ${i + 1}`}
                      // 后端点名了是哪个地址出错，就只红那一格，不把整列一起标错
                      className={`h-8 text-xs ${errs.extraIps && entry.ip.trim() && errs.extraIps.includes(entry.ip.trim()) ? "border-rose-400" : ""}`}
                      value={entry.ip}
                      onChange={(e) => setExtraIp(i, { ip: e.target.value })}
                    />
                    <Select value={entry.label} onValueChange={(v) => setExtraIp(i, { label: v })}>
                      <SelectTrigger className="h-8 w-full text-xs">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {IP_LABELS.map((l) => <SelectItem key={l} value={l}>{l}</SelectItem>)}
                      </SelectContent>
                    </Select>
                    <IconBtn title={`移除附加地址 ${entry.ip || i + 1}`} danger onClick={() => removeExtraIp(i)}>
                      <Trash2 className="h-3.5 w-3.5" />
                    </IconBtn>
                  </div>
                ))}
                {form.extraIps.length < MAX_EXTRA_IPS && (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-7 px-2 text-xs text-slate-500 hover:text-slate-900"
                    onClick={addExtraIp}
                  >
                    <Plus className="mr-1 h-3 w-3" /> 添加附加 IP
                  </Button>
                )}
                <FieldError msg={errs.extraIps} />
              </div>

              <div className="space-y-1.5">
                <Label className="text-xs">Root 账户</Label>
                <Input
                  placeholder="root"
                  className="h-8 text-xs"
                  maxLength={64}
                  disabled={credDeleting}
                  value={credUser}
                  onChange={(e) => setCredUser(e.target.value)}
                />
              </div>

              <div className="space-y-1.5">
                <Label className="text-xs flex items-center gap-1">
                  <KeyRound className="h-3 w-3 text-slate-400" /> Root 密码
                </Label>
                <div className="flex items-center gap-1">
                  <Input
                    type="password"
                    autoComplete="off"
                    placeholder={credRegistered ? "已登记，留空即不修改" : "登记这台机器的 Root 密码"}
                    className={`h-8 flex-1 text-xs ${credErr ? "border-rose-400" : ""}`}
                    disabled={credDeleting}
                    value={credPwd}
                    onChange={(e) => { setCredPwd(e.target.value); setCredErr(null); }}
                  />
                  {credRegistered && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      className="h-8 shrink-0 px-2 text-[11px] text-slate-500 hover:text-rose-600"
                      // 填了新密码就没法同时"再清除"，两个动作互斥；清除本身正在跑也要锁住
                      disabled={!!credPwd || credDeleting}
                      onClick={() => setCredConfirm(true)}
                    >
                      {credDeleting ? <Loader2 className="h-3 w-3 animate-spin" /> : "清除密码"}
                    </Button>
                  )}
                </div>
                <FieldError msg={credErr ?? undefined} />
              </div>

              <div className="space-y-1.5">
                <Label className="text-xs">资产类型</Label>
                <Select value={form.ownerType} onValueChange={(v) => setField("ownerType", v)}>
                  <SelectTrigger className="h-8 w-full text-xs"><SelectValue placeholder="未设置" /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value={NONE}>未设置</SelectItem>
                    <SelectItem value="team">团队</SelectItem>
                    <SelectItem value="personal">个人</SelectItem>
                    <SelectItem value="project">项目</SelectItem>
                  </SelectContent>
                </Select>
                <FieldError msg={errs.ownerType} />
              </div>

              <div className="space-y-1.5">
                <Label className="text-xs">归属对象</Label>
                {form.ownerType === NONE ? (
                  // 没定资产类型就不知道候选是团队、人员还是项目，这一栏不给直接填：
                  // 自由文本既进不了候选清单，也让下游按名字对账时认不出是谁（2026-10-14 第二十一轮）
                  <span title="先选资产类型，再选归属对象">
                    <Input
                      placeholder="请先选择资产类型"
                      className="h-8 text-xs"
                      value={form.ownerObject}
                      readOnly
                      disabled
                    />
                  </span>
                ) : (
                  <EntityPicker
                    options={ownerOptions}
                    value={form.ownerObject}
                    onChange={(v) => setField("ownerObject", v)}
                    placeholder={`选择${objectKind}`}
                    searchPlaceholder="搜索名称"
                    emptyText={emptyCandidates(objectKind)}
                  />
                )}
                <FieldError msg={errs.ownerObject} />
              </div>

              <div className="space-y-1.5">
                <Label className="text-xs">负责人</Label>
                <EntityPicker
                  options={ownerUserOptions}
                  value={form.ownerUserId}
                  onChange={(v) => setField("ownerUserId", v)}
                  placeholder="选择人员"
                  searchPlaceholder="搜索姓名或登录名"
                  emptyText={emptyCandidates("人员")}
                />
                <FieldError msg={errs.ownerUserId} />
              </div>

              <div className="space-y-1.5">
                <Label className="text-xs">资产标签</Label>
                {form.ownerType === NONE ? (
                  // 这一栏要先定资产类型才给选，与归属对象同一套规矩
                  <span title="先选资产类型，再选资产标签">
                    <Input
                      placeholder="请先选择资产类型"
                      className="h-8 text-xs"
                      value={form.env === NONE ? "" : ENV[form.env as keyof typeof ENV] ?? form.env}
                      readOnly
                      disabled
                    />
                  </span>
                ) : (
                  // 团队与个人共用这一只下拉：五档就是全部口径，没有自由文本，也没有按类型分叉
                  <Select value={form.env} onValueChange={(v) => setField("env", v)}>
                    <SelectTrigger className="h-8 w-full text-xs"><SelectValue placeholder={ENV_UNKNOWN} /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value={NONE}>{ENV_UNKNOWN}</SelectItem>
                      {ENV_KEYS.map((k) => (<SelectItem key={k} value={k}>{ENV[k]}</SelectItem>))}
                    </SelectContent>
                  </Select>
                )}
                <FieldError msg={errs.env} />
              </div>

              {/* 等级 / 时长 / 到期是同一条"什么时候到期"的线索，摊在一行三等分，
                  不再让到期日期单独占一行留个空槽（2026-10-14 第二十轮） */}
              <div className="col-span-2 grid grid-cols-3 gap-3">
                <div className="space-y-1.5">
                  <Label className="text-xs">重要等级</Label>
                  <Select value={form.importance} onValueChange={(v) => setField("importance", v)}>
                    <SelectTrigger className="h-8 w-full text-xs"><SelectValue placeholder="未设置" /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value={NONE}>未设置</SelectItem>
                      {IMP_KEYS.map((k) => (<SelectItem key={k} value={k}>{IMPORTANCE[k]}</SelectItem>))}
                    </SelectContent>
                  </Select>
                  <FieldError msg={errs.importance} />
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs">计划使用时长</Label>
                  <Select value={form.planDuration} onValueChange={setDuration}>
                    <SelectTrigger className="h-8 w-full text-xs"><SelectValue placeholder="未设置" /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value={NONE}>未设置</SelectItem>
                      {durationOptions.map((d) => (<SelectItem key={d} value={d}>{d}</SelectItem>))}
                    </SelectContent>
                  </Select>
                  <FieldError msg={errs.planDuration} />
                </div>

                <DateField
                  label="到期日期"
                  value={form.expiryDate}
                  disabled={form.planDuration === LONG_TERM}
                  error={errs.expiryDate}
                  onChange={(v) => setField("expiryDate", v)}
                />
              </div>

              <div className="col-span-2 space-y-1.5">
                <Label className="text-xs">用途</Label>
                <Input
                  placeholder="这台虚拟机承担什么"
                  className={`h-8 text-xs ${errs.purpose ? "border-rose-400" : ""}`}
                  maxLength={CAPS.purpose}
                  value={form.purpose}
                  onChange={(e) => setField("purpose", e.target.value)}
                />
                <FieldError msg={errs.purpose} />
              </div>

              <div className="col-span-2 space-y-1.5">
                <Label className="text-xs">备注</Label>
                <Input
                  placeholder="交接、依赖、注意事项等"
                  className={`h-8 text-xs ${errs.remark ? "border-rose-400" : ""}`}
                  maxLength={CAPS.remark}
                  value={form.remark}
                  onChange={(e) => setField("remark", e.target.value)}
                />
                <FieldError msg={errs.remark} />
              </div>
            </div>

            <DialogFooter>
              <Button variant="outline" size="sm" className={actionBtn}
                      onClick={() => (editing ? setEditing(null) : closeCreate())}>
                取消
              </Button>
              <Button size="sm" className={actionBtn} disabled={saving}
                      onClick={editing ? saveEdit : saveCreate}>
                {saving ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : null}
                {editing ? "保存登记" : "登记"}
              </Button>
            </DialogFooter>

            {/* 清除密码只对已经存在的台账有意义：手动登记那台还没有密文可清 */}
            {editing && (
              <AlertDialog open={credConfirm} onOpenChange={(o) => !o && !credDeleting && setCredConfirm(false)}>
                <AlertDialogContent data-ui-surface="ledger" className="sm:max-w-md">
                  <AlertDialogHeader>
                    <AlertDialogTitle className="text-sm">清除 {editing.name} 的 Root 密码？</AlertDialogTitle>
                    <AlertDialogDescription className="text-xs">
                      确认即删除库里的密文，不用等保存；台账与变更历史不动，这台机器重装后要重新登记。
                    </AlertDialogDescription>
                  </AlertDialogHeader>
                  <AlertDialogFooter>
                    <AlertDialogCancel className="h-8 text-xs">取消</AlertDialogCancel>
                    <AlertDialogAction
                      className="h-8 bg-rose-600 text-xs text-white hover:bg-rose-700"
                      disabled={credDeleting}
                      onClick={(e) => {
                        e.preventDefault();
                        clearCredNow();
                      }}
                    >
                      {credDeleting ? "清除中" : "确认清除"}
                    </AlertDialogAction>
                  </AlertDialogFooter>
                </AlertDialogContent>
              </AlertDialog>
            )}
          </DialogContent>
        </Dialog>
      )}
    </div>
    </TooltipProvider>
  );
}
