import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ComponentProps } from "react";
import { cn } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Calendar } from "@/components/ui/calendar";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ActionBar, Divider, EntityPicker, FieldError, KpiCard, ToastHost, useToast } from "@/components/bits";
import { KpiSkeleton, Sweep, TableSkeleton } from "@/components/skeleton";
import { ApiError, downloadBlob } from "@/lib/client";
import { exportLog, fetchByVm, fetchEvents, type AuditEvent, type AuditGroup, type AuditEvents } from "@/lib/audit";
import { fetchPveTasks, type PveTaskPage, type PveTaskRow } from "@/lib/pvetasks";
import { AlertTriangle, CalendarDays, ChevronLeft, ChevronRight, ChevronsLeft, ChevronsRight, Clock, Eye, FileDown, Loader2, RefreshCw, Search, X } from "lucide-react";
import { Month as RdpMonth, MonthCaption as RdpMonthCaption, getDefaultClassNames, type DateRange } from "react-day-picker";

// 配色按档位给，新增的档位落到中性色——候选由接口下发，这里不维护第二份类型清单
const TYPE_STYLE: Record<string, string> = {
  采集变更: "border-sky-200 bg-sky-50 text-sky-700",
  人工登记: "border-violet-200 bg-violet-50 text-violet-700",
  状态跃迁: "border-amber-200 bg-amber-50 text-amber-700",
  密码访问: "border-rose-200 bg-rose-50 text-rose-700",
};
const TYPE_FALLBACK = "border-slate-200 bg-slate-50 text-slate-600";

function TypeBadge({ type }: { type: string }) {
  return <Badge variant="outline" className={cn("font-medium", TYPE_STYLE[type] ?? TYPE_FALLBACK)}>{type}</Badge>;
}

const dash = (v: string | null) => (v === null || v === "" ? "-" : v);

function DiffCell({ e }: { e: AuditEvent }) {
  return (
    <span className="text-slate-700">
      {e.action && <span className="mr-1 text-slate-500">[{e.action}]</span>}
      {e.field}：<span className="text-slate-400 line-through decoration-slate-300">{dash(e.from)}</span>
      <span className="mx-1 text-slate-400">→</span>
      <span className="font-medium">{dash(e.to)}</span>
    </span>
  );
}

// 地址是变更当时的快照；读不到就按成因说清是哪一种空，不拿 - 或 0 冒充
function IpCell({ ip, note }: { ip: string; note: string | null }) {
  if (ip) return <span className="font-medium tabular-nums">{ip}</span>;
  return <span className="text-xs italic text-slate-400">{note}</span>;
}

const PAGE = 40;

// 数据源操作流的三档：成功 / 失败 / 还没结束。配色沿用本页的中性—琥珀—玫红那一套
const STATE_STYLE: Record<string, string> = {
  ok: "border-emerald-200 bg-emerald-50 text-emerald-700",
  failed: "border-rose-200 bg-rose-50 text-rose-700",
  running: "border-sky-200 bg-sky-50 text-sky-700",
};
const STATE_TEXT: Record<string, string> = { ok: "成功", failed: "失败", running: "进行中" };

function TaskStateCell({ row }: { row: PveTaskRow }) {
  return (
    <div className="flex items-center gap-2">
      <Badge variant="outline" className={cn("shrink-0 font-medium", STATE_STYLE[row.state])}>
        {STATE_TEXT[row.state]}
      </Badge>
      {/* 失败原因是 PVE 的原文，一个字都不改写：截断给悬停看全量 */}
      {row.state === "failed" && row.status && (
        <span title={row.status} className="max-w-64 truncate text-xs text-slate-500">{row.status}</span>
      )}
    </div>
  );
}

// 对象那一栏只说配得上什么：VMID 配到台账就报资产名，配不上就说没登记，
// 主机级任务本来没有对象——三种都各写各的，不并成一句「未知」。
// 这里不跟台账主 IP：PVE 的任务只带 VMID，IP 是台账现值而非任务当时的地址，
// 摆在这一列就等于拿今天的地址给几个月前那条记录签名。
function TaskObjectCell({ row }: { row: PveTaskRow }) {
  if (row.vmid === null) return <span className="text-xs text-slate-400">节点级操作</span>;
  if (!row.vm_name) {
    return (
      <div className="flex items-baseline gap-2">
        <span className="tabular-nums text-slate-600">VMID {row.vmid}</span>
        <span className="text-xs italic text-slate-400">台账未登记</span>
      </div>
    );
  }
  return <span>{row.vm_name}</span>;
}

// PVE 给的是整秒差；一小时以上的任务在这个面板里是极少数，按 分秒 说得清就够
const durationText = (sec: number | null) => {
  if (sec === null) return <span className="text-slate-400">—</span>;
  if (sec < 60) return `${sec} 秒`;
  return `${Math.floor(sec / 60)} 分 ${sec % 60} 秒`;
};

function isoOf(d: Date) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

type Punct = { day: string; hour: string; min: string; sec: string };

// 一段时间窗。两端各自可以不给，不给就是那一侧不限——筛选的空态是有语义的一档，不是没填完。
type Range = { from: Punct | null; to: Punct | null };

const NO_RANGE: Range = { from: null, to: null };

const toText = (p: Punct) => `${p.day} ${p.hour}:${p.min}:${p.sec}`;

const asPunct = (p: Punct | null) => (p?.day ? toText(p) : undefined);

// 不给的那一侧不发参数：窗口为空由后端的「全部」说了算，页面不在这里算第二遍
const windowOf = (r: Range) => ({ from: asPunct(r.from), to: asPunct(r.to) });

const dayStart = (day: string) => new Date(`${day}T00:00:00`);

const two = (n: number) => String(n).padStart(2, "0");

function punctOf(day: string, hour: number, minute: number, second: number): Punct {
  return { day, hour: two(hour), min: two(minute), sec: two(second) };
}

// 比到秒（库里 occurred_at 就是 DATETIME 到秒）：同一天里比时分秒，不同天比日子
const cmpPunct = (a: Punct, b: Punct) =>
  a.day === b.day
    ? (Number(a.hour) - Number(b.hour)) || (Number(a.min) - Number(b.min)) || Number(a.sec) - Number(b.sec)
    : a.day < b.day ? -1 : 1;

const range0 = (n: number) => Array.from({ length: n }, (_, i) => two(i));
const HOURS = range0(24);
const MINUTES = range0(60);
const SECONDS = range0(60);

const daysBack = (now: Date, n: number): Range => {
  const past = new Date(now);
  past.setDate(past.getDate() - n);
  return { from: punctOf(isoOf(past), 0, 0, 0), to: punctOf(isoOf(now), 23, 59, 59) };
};

const hoursBack = (now: Date, n: number): Range => {
  const past = new Date(now.getTime() - n * 60 * 60 * 1000);
  return {
    from: punctOf(isoOf(past), past.getHours(), past.getMinutes(), past.getSeconds()),
    to: punctOf(isoOf(now), now.getHours(), now.getMinutes(), now.getSeconds()),
  };
};

// 快捷档一点击落，按点下去的这一刻算整段窗口——挑常见范围不必碰日历
const PRESETS: { label: string; span: (now: Date) => Range }[] = [
  { label: "近 1 小时", span: (now) => hoursBack(now, 1) },
  { label: "近 3 小时", span: (now) => hoursBack(now, 3) },
  { label: "今天", span: (now) => ({ from: punctOf(isoOf(now), 0, 0, 0), to: punctOf(isoOf(now), 23, 59, 59) }) },
  { label: "近 3 天", span: (now) => daysBack(now, 2) },
  { label: "近 7 天", span: (now) => daysBack(now, 6) },
  { label: "近 30 天", span: (now) => daysBack(now, 29) },
];

// 三栏各自是一个可滚的值域：时 0-23、分秒 0-59，全是有限档，没有一处自由文本
const COLS: { key: "hour" | "min" | "sec"; unit: string; values: string[] }[] = [
  { key: "hour", unit: "时", values: HOURS },
  { key: "min", unit: "分", values: MINUTES },
  { key: "sec", unit: "秒", values: SECONDS },
];

const ROW = 28;

// 面板里摊两个月：起始那一侧的三栏盖住前一月，截止那一侧盖住后一月
const MONTH_COUNT = 2;

// 只覆写 components，不覆写 classNames——那一层是整条替换（共用 calendar.tsx 里 `...classNames` 展开在
// 最后），一覆写就把 `.rdp-month` 这些钩子连同共用组件的布局一起顶掉，monthBox 就永远量不到、三栏不画。
// 这里只借 getDefaultClassNames() 把 rdp 自己的钩子名带回月标题那一格（本项目从未 import rdp 样式表，纯钩子）。
const RDP = getDefaultClassNames();

function TimeColumn({ col, value, onPick }: {
  col: (typeof COLS)[number];
  value: string;
  onPick: (key: PunctKey, v: string) => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  // 只在挂载这一回把选中的那一格滚进视野，之后滚到哪由用户说了算
  useEffect(() => {
    const el = box.current;
    if (el) el.scrollTop = Math.max(0, (col.values.indexOf(value) - 2) * ROW);
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <div ref={box} className="scroll-slim h-full min-w-0 flex-1 overflow-y-auto">
      {col.values.map((v) => (
        <button
          key={v}
          type="button"
          aria-pressed={v === value}
          style={{ height: ROW }}
          onClick={() => onPick(col.key, v)}
          className={cn(
            "flex w-full items-center justify-center rounded text-xs tabular-nums transition-colors",
            v === value ? "bg-[#e2e8f0] font-medium text-slate-900" : "text-slate-600 hover:bg-slate-100",
          )}
        >
          {v}
          {v === value && <span className="ml-0.5 text-[10px] font-normal text-slate-500">{col.unit}</span>}
        </button>
      ))}
    </div>
  );
}

type PunctKey = (typeof COLS)[number]["key"];

// 三栏只盖住「这一侧」对应的那半个月：起始=左边（窄屏竖排时是上边），截止=右边（竖排时是下边）。
// 位置只能量出来——写死 left-1/2 在两月竖排那一档就盖错了，写死像素高度更是每台机器一个样。
// 量的是布局偏移（offsetTop 一路加到本层）而不是 getBoundingClientRect：浮层的入场动画会把
// 视觉矩形整体缩 0.95，拿它当 CSS 值用，三栏就会往左上偏出一截。
function monthBox(root: HTMLElement, side: "from" | "to") {
  const months = [...root.querySelectorAll<HTMLElement>(".rdp-month")];
  const el = side === "from" ? months[0] : months[months.length - 1];
  if (!el) return null;
  let top = 0;
  let left = 0;
  for (let n: HTMLElement | null = el; n && n !== root; n = n.offsetParent as HTMLElement | null) {
    top += n.offsetTop;
    left += n.offsetLeft;
  }
  return { el, top, left, width: el.offsetWidth, height: el.offsetHeight };
}

// 被盖住的那半个月要从 Tab 序里拿掉，不然键盘会走进看不见的日期格子。
// 只能让 React 写这个属性：日历每次重渲染都换掉那半块的 DOM 节点，手写上去的属性下一帧就没了。
// 月/年导航也在这里自己画（« ‹ 2026年10月 › »）：日历自带的导航只给一对前后箭头，
// 换年没有出口；换成月/年两只下拉框他又说太丑，而且要点两层——箭头一步到位，朝左是减、朝右是加。
const NAVS: { label: string; delta: number; Icon: typeof ChevronLeft }[] = [
  { label: "上一年", delta: -12, Icon: ChevronsLeft },
  { label: "上一月", delta: -1, Icon: ChevronLeft },
  { label: "下一月", delta: 1, Icon: ChevronRight },
  { label: "下一年", delta: 12, Icon: ChevronsRight },
];

function NavKey({ label, delta, Icon, onGo }: (typeof NAVS)[number] & { onGo: (delta: number) => void }) {
  return (
    <button type="button" aria-label={label} title={label} onClick={() => onGo(delta)}
      className="flex size-5 shrink-0 items-center justify-center rounded text-slate-400 transition-colors hover:bg-slate-100 hover:text-slate-700">
      <Icon className="size-3.5" />
    </button>
  );
}

function monthControls(coveredIndex: number | null, go: (delta: number) => void) {
  return {
    Month: (props: ComponentProps<typeof RdpMonth>) => (
      <RdpMonth {...props} inert={props.displayIndex === coveredIndex} />
    ),
    MonthCaption: ({ calendarMonth, displayIndex, ...rest }: ComponentProps<typeof RdpMonthCaption>) => (
      <div {...rest} className={cn(RDP.month_caption, "flex h-5 w-full shrink-0 items-center justify-between text-xs font-medium")}>
        {NAVS.slice(0, 2).map((n) => <NavKey key={n.label} {...n} onGo={go} />)}
        <span className="shrink-0 tabular-nums text-slate-700">
          {calendarMonth.date.getFullYear()}年{calendarMonth.date.getMonth() + 1}月
        </span>
        {NAVS.slice(2).map((n) => <NavKey key={n.label} {...n} onGo={go} />)}
      </div>
    ),
  };
}

// 面板底部的一栏：日子 + 时刻，左右两栏各管一头，靠位置分起止（不写「起始/截止」）。
// 点日子回到日历挑，点时刻把上面那块换成时/分/秒三栏——日子和时刻各占一段，不挤在同一屏里。
function SideCell({ side, m, active, onDay, onTime, onClear }: {
  side: "from" | "to";
  m: Punct | null;
  active: boolean;
  onDay: () => void;
  onTime: () => void;
  onClear?: () => void;
}) {
  return (
    <span className="flex min-w-0 flex-1 items-center gap-1.5">
      <button
        type="button"
        onClick={onDay}
        aria-label={side === "from" ? "改起始日子" : "改截止日子"}
        className="flex shrink-0 items-center gap-1 rounded px-1 py-0.5 transition-colors hover:bg-slate-200/70"
      >
        <CalendarDays className="h-3.5 w-3.5 shrink-0 text-slate-400" />
        <span className={cn("tabular-nums", m ? "text-slate-700" : "text-slate-400")}>{m?.day ?? "不限"}</span>
      </button>
      <Clock className="h-3.5 w-3.5 shrink-0 text-slate-400" />
      <button
        type="button"
        disabled={!m}
        onClick={onTime}
        aria-label={side === "from" ? "改起始时刻" : "改截止时刻"}
        aria-pressed={active}
        className={cn("shrink-0 rounded border px-1 py-0.5 tabular-nums transition-colors",
          !m && "cursor-not-allowed text-slate-400",
          m && active && "border-slate-400 bg-white font-medium text-slate-900",
          m && !active && "border-transparent text-slate-700 hover:bg-slate-200/70")}
      >
        {m ? `${m.hour}:${m.min}:${m.sec}` : "--:--:--"}
      </button>
      {onClear && m && (
        <Button type="button" variant="ghost" size="icon" className="h-5 w-5 shrink-0 text-slate-400 hover:text-slate-600"
          aria-label={side === "from" ? "清除起始" : "清除截止"} onClick={onClear}>
          <X className="h-3 w-3" />
        </Button>
      )}
    </span>
  );
}

// 一块面板里挑完起止：日历挑日子（起始默认 00:00:00、截止默认 23:59:59），
// 要精确到秒就点底部那一栏的时刻，日历那半块当场换成时/分/秒三栏滚着挑。
// allowEmpty=false 的那一侧（导出）必须两端齐了才落值。
function RangeField({ value, onChange, allowEmpty = true }: {
  value: Range;
  onChange: (r: Range) => void;
  allowEmpty?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState<Range>(value);
  // 面板上半块现在归谁：null = 日历，"from"/"to" = 那一侧的时/分/秒三栏
  const [editSide, setEditSide] = useState<"from" | "to" | null>(null);
  const cal = useRef<HTMLDivElement>(null);
  const [pane, setPane] = useState<ReturnType<typeof monthBox>>(null);
  // 面板摊着哪两个月由这里说了算（受控），箭头就改这一格
  const [viewMonth, setViewMonth] = useState(() => new Date());

  // 每次打开都从当前生效的窗口起，面板里敲到一半的选择不污染上一次的结果；
  // 视图对到起始月（只给了截止就用截止那个月），否则永远是今天这一月
  useEffect(() => {
    if (!open) return;
    setDraft(value);
    setEditSide(null);
    const anchor = value.from?.day ?? value.to?.day;
    setViewMonth(anchor ? dayStart(anchor) : new Date());
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

  const start = draft.from;
  const end = draft.to;
  // 框上显示的是已生效的窗口，面板里动的是一份草稿：敲到一半的选择不能改框上的数
  const shown = windowOf(value);
  const blank = !shown.from && !shown.to;
  const showClear = allowEmpty && !blank;
  const reversed = !!start && !!end && cmpPunct(start, end) > 0;
  const commitOk = !reversed && (allowEmpty || (!!start && !!end));

  // 换日子才把时刻打回默认，同一天里改来改去不该洗掉他挑过的时分秒
  const keepTime = (prev: Punct | null, day: string, hour: string, min: string, sec: string): Punct =>
    prev && prev.day === day ? prev : { day, hour, min, sec };

  const patch = (side: "from" | "to", next: Partial<Punct>) => setDraft((d) => (side === "from"
    ? { from: d.from ? { ...d.from, ...next } : null, to: d.to }
    : { from: d.from, to: d.to ? { ...d.to, ...next } : null }));

  // 日历点一天就把两端都落在那天，想要「只限起始」这样的半开区间得在面板里把一侧摘掉
  const clearSide = (side: "from" | "to") => {
    setDraft((d) => ({ ...d, [side]: null }));
    setEditSide((s) => (s === side ? null : s));
  };

  const apply = (r: Range) => { onChange(r); setOpen(false); };

  const selected: DateRange = { from: start ? dayStart(start.day) : undefined, to: end ? dayStart(end.day) : undefined };
  const editing = editSide === "from" ? start : end;

  // 三栏盖住哪半个月要量：开合、换侧、换日子、换月四种情况都可能让它挪位置（换月连高度都会变，
  // 五周的月和六周的月不是一格高）。
  useLayoutEffect(() => {
    const root = cal.current;
    setPane(open && editSide && editing && root ? monthBox(root, editSide) : null);
  }, [open, editSide, viewMonth, start?.day, end?.day]); // eslint-disable-line react-hooks/exhaustive-deps

  // 盖住的那半个月当场从 Tab 序里拿掉（月份换了就得跟着换）；
  // 判据与三栏「画不画」逐字一致——只认 editSide 会在日子被摘掉后留下一半月看不见却点不动。
  const covered = editSide && editing && pane ? editSide : null;
  const coveredIndex = covered === null ? null : covered === "from" ? 0 : MONTH_COUNT - 1;
  const go = useCallback((delta: number) => setViewMonth((m) => new Date(m.getFullYear(), m.getMonth() + delta, 1)), []);
  const calComponents = useMemo(() => monthControls(coveredIndex, go), [coveredIndex, go]);

  return (
    <div className="relative">
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          {/* 宽度跟着框上那串字走（w-fit），不再钉死一格：空着就只占「不限时间」那么宽，
              填上两端才自己撑开；max-w-full 兜住极端窄栏——真到装不下时让那串字截断，而不是把筛选栏挤爆。 */}
          <Button type="button" variant="outline" size="sm" className="h-8 w-fit max-w-full justify-start px-2.5 text-xs font-normal">
            <CalendarDays className="h-3.5 w-3.5 shrink-0 text-slate-400" />
            <span className={cn("min-w-0 flex-1 truncate pl-1.5 text-left tabular-nums", showClear ? "pr-7" : "pr-0", blank && "text-slate-400")}>
              {blank ? (allowEmpty ? "不限时间" : "选择时间范围")
                : `${shown.from ?? "不限"} ~ ${shown.to ?? "不限"}`}
            </span>
          </Button>
        </PopoverTrigger>
        <PopoverContent align="start" className="w-auto space-y-1 p-0">
          <div className="flex flex-wrap gap-1.5 px-3 pt-3">
            {PRESETS.map((p) => (
              <button
                key={p.label}
                type="button"
                onClick={() => apply(p.span(new Date()))}
                className="rounded-md border border-slate-200 bg-white px-2 py-1 text-xs text-slate-600 transition-colors hover:bg-slate-50"
              >
                {p.label}
              </button>
            ))}
          </div>
          {/* 三栏只叠在「这一侧」那半个月上，另一个月照常摊着也能点。
              区间中段的灰底是日历里唯一区分「选中」与「没选中」的色，主题默认的 #f5f5f5 在白底上几乎看不出来。
              面板尺寸由共用组件决定（格子 32px、月份随屏宽横排或竖排），这一页不再覆写 classNames。 */}
          <div ref={cal} className="relative">
            <Calendar
              mode="range"
              hideNavigation
              month={viewMonth}
              onMonthChange={setViewMonth}
              numberOfMonths={MONTH_COUNT}
              components={calComponents}
              selected={selected}
              onSelect={(r) => {
                if (!r?.from) { setDraft(NO_RANGE); return; }
                const from = keepTime(draft.from, isoOf(r.from), "00", "00", "00");
                const to = r.to ? keepTime(draft.to, isoOf(r.to), "23", "59", "59") : null;
                setDraft({ from, to });
              }}
              className="p-0 [--accent:#e2e8f0]"
            />
            {editSide && editing && pane && (
              <div className="absolute p-1"
                style={{ top: pane.top, left: pane.left, width: pane.width, height: pane.height }}>
                <div className="flex h-full flex-col gap-1 rounded-md border border-slate-200 bg-white p-1">
                  {/* 这块是盖在日历上的，出口就得画在这块里：他挑完时分秒抬眼看见的是三栏，
                      不是面板底下那行字。点它回到日历继续挑日子，另一侧那半个月照常在。 */}
                  <button type="button" title="回到日历改日子" onClick={() => setEditSide(null)}
                    className="flex h-6 shrink-0 items-center gap-1 self-start rounded border border-slate-200 px-1.5 text-xs text-slate-600 transition-colors hover:bg-slate-100">
                    <CalendarDays className="h-3.5 w-3.5 text-slate-400" />
                    改日子
                  </button>
                  <div className="flex min-h-0 flex-1 gap-1">
                    {/* key 挂在这一侧：从「起始」切到「截止」时三栏重挂，各自滚回当下选中的那一格 */}
                    {COLS.map((c) => (
                      <TimeColumn key={`${editSide}-${c.key}`} col={c} value={editing[c.key]}
                        onPick={(k, v) => patch(editSide, { [k]: v } as Partial<Punct>)} />
                    ))}
                  </div>
                </div>
              </div>
            )}
          </div>
          <div className="space-y-1 border-t border-slate-100 bg-slate-50/70 px-3 pb-2.5 pt-2">
            <div className="flex items-center gap-2 text-xs text-slate-500">
              <SideCell side="from" m={start} active={editSide === "from"}
                onDay={() => setEditSide(null)} onTime={() => setEditSide(editSide === "from" ? null : "from")}
                onClear={allowEmpty ? () => clearSide("from") : undefined} />
              <span className="h-6 w-px shrink-0 bg-slate-200" />
              <SideCell side="to" m={end} active={editSide === "to"}
                onDay={() => setEditSide(null)} onTime={() => setEditSide(editSide === "to" ? null : "to")}
                onClear={allowEmpty ? () => clearSide("to") : undefined} />
            </div>
            <div className="flex items-center">
              <FieldError msg={reversed ? "结束时间不能早于开始时间" : undefined} />
              <div className="ml-auto flex gap-1.5">
                <Button type="button" variant="ghost" size="sm" className="h-7 text-xs" onClick={() => setOpen(false)}>取消</Button>
                <Button type="button" size="sm" className="h-7 text-xs" disabled={!commitOk} onClick={() => apply(draft)}>确定</Button>
              </div>
            </div>
          </div>
        </PopoverContent>
      </Popover>
      {showClear && (
        <Button type="button" variant="ghost" size="icon"
          className="absolute right-1.5 top-1/2 z-10 h-6 w-6 -translate-y-1/2 text-slate-400 hover:text-slate-600"
          aria-label="清除时间范围" onClick={() => onChange(NO_RANGE)}>
          <X className="h-3.5 w-3.5" />
        </Button>
      )}
    </div>
  );
}
function ExportDialog({
  open,
  onOpenChange,
  types,
  earliest,
  onError,
}: {
  open: boolean;
  onOpenChange: (o: boolean) => void;
  types: string[];
  earliest: string | null;
  onError: (text: string) => void;
}) {
  const [range, setRange] = useState<Range>(NO_RANGE);
  const [picked, setPicked] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);

  // 打开时以库里已有的范围为默认，终点落在当前这一分钟
  useEffect(() => {
    if (!open) return;
    const now = new Date();
    const today = isoOf(now);
    setRange({
      from: { day: earliest ? earliest.slice(0, 10) : today, hour: "00", min: "00", sec: "00" },
      to: punctOf(today, now.getHours(), now.getMinutes(), now.getSeconds()),
    });
    setPicked(types);
  }, [open, types, earliest]);

  const run = async () => {
    const from = asPunct(range.from);
    const to = asPunct(range.to);
    if (!from || !to) return;
    setBusy(true);
    try {
      // 全选时不传 types：由后端的「全部」定义说了算，页面不在这里算第二遍
      const all = picked.length === types.length;
      await downloadBlob(`/audit/export?${exportLog({ from, to, types: all ? undefined : picked })}`,
        "assetrealm_审计日志.log");
      onOpenChange(false);
    } catch (e) {
      onError(e instanceof ApiError ? e.message : "导出失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(o) => (busy ? undefined : onOpenChange(o))}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>导出日志</DialogTitle>
        </DialogHeader>
        <div className="space-y-3">
          <RangeField value={range} onChange={setRange} allowEmpty={false} />
          <div className="space-y-1.5">
            <Label className="text-xs">日志类型</Label>
            <div className="flex flex-wrap gap-1.5">
              {types.map((t) => {
                const on = picked.includes(t);
                return (
                  <button
                    key={t}
                    type="button"
                    aria-pressed={on}
                    onClick={() => setPicked((cur) => (on ? cur.filter((x) => x !== t) : [...cur, t]))}
                    className={cn(
                      "rounded-md border px-2 py-1 text-xs transition-colors",
                      on ? TYPE_STYLE[t] ?? TYPE_FALLBACK : "border-slate-200 bg-white text-slate-400 hover:bg-slate-50",
                    )}
                  >
                    {t}
                  </button>
                );
              })}
              <button
                type="button"
                onClick={() => setPicked(types)}
                className={cn(
                  "rounded-md border px-2 py-1 text-xs transition-colors",
                  picked.length === types.length
                    ? "border-slate-300 bg-slate-100 text-slate-700"
                    : "border-slate-200 bg-white text-slate-500 hover:bg-slate-50",
                )}
              >
                全部
              </button>
            </div>
            <FieldError msg={picked.length === 0 ? "至少选择一种日志类型" : undefined} />
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" size="sm" className="h-8 text-xs" disabled={busy} onClick={() => onOpenChange(false)}>取消</Button>
          <Button size="sm" className="h-8 text-xs"
            disabled={busy || picked.length === 0 || !asPunct(range.from) || !asPunct(range.to)} onClick={run}>
            {busy && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}
            导出
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

// 上一次读回的「默认档事件流」留在模块里：再进这页先摊缓存，后台照常重读一遍——
// 数据已经在手，骨架不再摆。带筛选的结果不进缓存（见下方写入处）。
let auditCache: AuditEvents | null = null;

export default function Audit() {
  const { items: toasts, show, dismiss } = useToast();
  const [typeFilter, setTypeFilter] = useState("all");
  const [operatorFilter, setOperatorFilter] = useState("all");
  const [range, setRange] = useState<Range>(NO_RANGE);
  const [query, setQuery] = useState("");
  const [search, setSearch] = useState("");
  const [visible, setVisible] = useState(PAGE);
  const [aggVisible, setAggVisible] = useState(PAGE);
  const [tab, setTab] = useState("stream");
  const [events, setEvents] = useState<AuditEvents | null>(() => auditCache ?? null);
  const [groups, setGroups] = useState<AuditGroup[]>([]);
  const [aggTotal, setAggTotal] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadErr, setLoadErr] = useState("");
  const [exportOpen, setExportOpen] = useState(false);

  // 第三只页签读的是另一条证据链（PVE 上的任务），筛选状态与上面两页彻底分开：
  // 共用一份 state 就等于让看不见的筛选替这一页做主——第六十七轮那条教训
  const [pType, setPType] = useState("all");
  const [pSource, setPSource] = useState("all");
  const [pState, setPState] = useState("all");
  const [pQuery, setPQuery] = useState("");
  const [pSearch, setPSearch] = useState("");
  const [pRange, setPRange] = useState<Range>(NO_RANGE);
  const [pVisible, setPVisible] = useState(PAGE);
  const [tasks, setTasks] = useState<PveTaskPage | null>(null);
  const [pLoading, setPLoading] = useState(false);
  const [pErr, setPErr] = useState("");
  const [pNonce, setPNonce] = useState(0);
  // 刷新按钮那一次绕开缓存，之后改筛选照常走缓存——真值挂 ref，不吃闭包旧值
  const pRefresh = useRef(false);

  // 搜索走服务端（PVE 那边存量比这一页画出来的多），敲停顿一下才发请求
  useEffect(() => {
    const t = window.setTimeout(() => { setPSearch(pQuery.trim()); setPVisible(PAGE); }, 300);
    return () => window.clearTimeout(t);
  }, [pQuery]);

  useEffect(() => {
    if (tab !== "pve") return;
    let alive = true;
    const refresh = pRefresh.current;
    pRefresh.current = false;
    setPLoading(true);
    fetchPveTasks({
      types: pType === "all" ? undefined : [pType],
      sources: pSource === "all" ? undefined : [Number(pSource)],
      state: pState,
      q: pSearch || undefined,
      ...windowOf(pRange),
      limit: pVisible,
      refresh,
    })
      .then((r) => { if (alive) { setTasks(r); setPErr(""); } })
      // 读失败不许留上一批行和上一个数：那样看着像筛成功了，其实请求根本没回来
      .catch((e) => { if (alive) { setTasks(null); setPErr(e instanceof ApiError ? e.message : "数据源操作流加载失败"); } })
      .finally(() => { if (alive) setPLoading(false); });
    return () => { alive = false; };
  }, [tab, pType, pSource, pState, pSearch, pRange, pVisible, pNonce]);

  // 搜索走服务端（库里比页面画出来的多），所以敲停顿一下才发请求
  useEffect(() => {
    const t = window.setTimeout(() => { setSearch(query.trim()); setVisible(PAGE); setAggVisible(PAGE); }, 300);
    return () => window.clearTimeout(t);
  }, [query]);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    fetchEvents({
      types: typeFilter === "all" ? undefined : [typeFilter],
      operator: operatorFilter === "all" ? undefined : operatorFilter,
      q: search || undefined,
      ...windowOf(range),
      limit: visible,
    })
      .then((r) => {
        if (!alive) return;
        setEvents(r);
        setLoadErr("");
        // 只有默认档（刚进页时的那一屏）才进模块缓存：带筛选的旧数据摊在新一页的"未筛选"界面上会骗人
        if (typeFilter === "all" && operatorFilter === "all" && !search && !range.from && !range.to && visible === PAGE) {
          auditCache = r;
        }
      })
      // 筛选失败不能留上一批行和上一个数：那样看着像筛成功了，其实请求根本没回来
      .catch((e) => { if (alive) { setEvents(null); setLoadErr(e instanceof ApiError ? e.message : "审计日志加载失败"); } })
      .finally(() => { if (alive) setLoading(false); });
    return () => { alive = false; };
  }, [typeFilter, operatorFilter, search, range, visible]);

  useEffect(() => {
    if (tab !== "aggregate") return;
    let alive = true;
    // 与时间线喂同一份筛选条件：这一页的「共几台」必须数的是同一批留痕。
    // 操作者不在其中——这一页画不出「是谁动的」，接口那一侧也已经不收这个参数
    fetchByVm({
      types: typeFilter === "all" ? undefined : [typeFilter],
      q: search || undefined,
      ...windowOf(range),
      limit: aggVisible,
    })
      .then((r) => { if (alive) { setGroups(r.groups); setAggTotal(r.total); setLoadErr(""); } })
      .catch((e) => { if (alive) { setGroups([]); setAggTotal(null); setLoadErr(e instanceof ApiError ? e.message : "按 VM 聚合加载失败"); } });
    return () => { alive = false; };
  }, [tab, typeFilter, search, range, aggVisible]);

  const kpi = events?.kpi;
  const facets = events?.facets ?? { types: [], cards: [], operators: [] };
  const total = events?.total ?? 0;
  const remaining = Math.max(total - visible, 0);
  const aggRemaining = Math.max((aggTotal ?? 0) - groups.length, 0);
  const kpiRange = kpi?.first_at && kpi?.last_at
    ? `${kpi.first_at.slice(0, 10)} ~ ${kpi.last_at.slice(0, 10)}`
    : undefined;

  // 这一页自己的三样：读不到的数据源、数据源候选（来自本轮真的读回来的，不抄库）、剩余条数
  const pFailed = (tasks?.sources ?? []).filter((s) => !s.ok);
  const pSources = useMemo(() => {
    const seen = new Map<number, string>();
    (tasks?.sources ?? []).forEach((s) => seen.set(s.source_host_id, s.source_host_name));
    return [...seen.entries()].sort((a, b) => a[0] - b[0])
      .map(([id, name]) => ({ value: String(id), label: name }));
  }, [tasks]);
  const pRemaining = Math.max((tasks?.total ?? 0) - (tasks?.rows.length ?? 0), 0);

  const jumpToVm = (g: AuditGroup) => {
    setQuery(g.ip || g.name);
    setTypeFilter("all");
    setOperatorFilter("all");
    // 时间窗也要放开：不然这一台机器的事件可能正好落在被筛掉的那一段里，跳过去看到的是空白
    setRange(NO_RANGE);
    setVisible(PAGE);
    setTab("stream");
  };

  return (
    <div className="space-y-4">
      <ToastHost items={toasts} onClose={dismiss} />
      {/* 顶部那排 KPI 是平台留痕的总量，三只页签都在同一份留痕之上，所以哪一页都画它；
          「导出日志」导出的是这一排所数的同一批事件，数据源操作流那一页读的不是它，就不借给它 */}
      {tab !== "pve" && (
        <ActionBar
          right={
            <Button variant="outline" size="sm" className="h-8 text-xs" onClick={() => setExportOpen(true)}>
              <FileDown className="mr-1 h-3 w-3" /> 导出日志
            </Button>
          }
        />
      )}
      {/* 五张 KPI 卡：事件总数 + 后端 facets.cards（已把「任务运行」排除在卡片之外）。
          数据没到时不摆「只有总数一张」的半成品——整排先放五张骨架，数据到了才换真数 */}
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-5">
        {loading && !events ? (
          Array.from({ length: 5 }, (_, i) => <KpiSkeleton key={i} />)
        ) : (
          <>
            <KpiCard title="事件总数" value={kpi?.total ?? "—"} sub={kpiRange} />
            {facets.cards.map((t) => (
              <KpiCard key={t} title={t} value={kpi ? (kpi.types[t] ?? 0) : "—"} />
            ))}
          </>
        )}
      </div>
      {tab !== "pve" && <Divider />}
      <ExportDialog open={exportOpen} onOpenChange={setExportOpen} types={facets.types}
        earliest={kpi?.first_at ?? null} onError={(t) => show("err", t)} />
      <Tabs value={tab} onValueChange={setTab}>
        <TabsList className="bg-transparent">
          <TabsTrigger value="stream" data-tab="stream">平台事件流</TabsTrigger>
          <TabsTrigger value="aggregate" data-tab="aggregate">按 VM 聚合</TabsTrigger>
          <TabsTrigger value="pve" data-tab="pve">数据源操作流</TabsTrigger>
        </TabsList>
        <TabsContent value="stream" className="space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <div className="relative">
              <Search className="absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
              <Input value={query} onChange={(ev) => setQuery(ev.target.value)} placeholder="搜索 IP / 名称 / 节点 / 操作者" className="h-8 w-72 pl-7 text-xs" />
            </div>
            <Select value={typeFilter} onValueChange={(v) => { setTypeFilter(v); setVisible(PAGE); }}>
              <SelectTrigger size="sm" className="w-36 text-xs"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">全部类型</SelectItem>
                {facets.types.map((t) => <SelectItem key={t} value={t}>{t}</SelectItem>)}
              </SelectContent>
            </Select>
            {/* 操作者是会随账号数长起来的一栏，只有滚动条的下拉迟早挑不动——换成可检索的那只 */}
            <EntityPicker
              options={[{ value: "all", label: "全部操作者" }, ...facets.operators.map((o) => ({ value: o, label: o }))]}
              value={operatorFilter}
              onChange={(v) => { setOperatorFilter(v); setVisible(PAGE); }}
              placeholder="全部操作者"
              searchPlaceholder="搜索操作者"
              emptyText="没有匹配的操作者"
              className="w-40"
            />
            <RangeField value={range} onChange={setRange} />
            <span className="ml-auto flex h-8 items-center text-xs text-slate-500">{events && `共 ${total} 条事件`}</span>
          </div>
          <Card className={cn("border-slate-200", loading && (events?.items ?? []).length === 0 && "relative overflow-hidden")}>
            <CardContent className="p-0">
              <Table>
                <TableHeader>
                  <TableRow className="bg-slate-50">
                    {["时间", "类型", "地址", "名称", "节点", "变更内容", "操作者"].map((h) => (
                      <TableHead key={h} className="text-[11px] font-semibold uppercase tracking-wide text-slate-500">{h}</TableHead>
                    ))}
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {(events?.items ?? []).map((e) => (
                    <TableRow key={e.id} className="hover:bg-slate-50">
                      <TableCell className="whitespace-nowrap text-xs text-slate-600">{e.time}</TableCell>
                      <TableCell><TypeBadge type={e.type} /></TableCell>
                      <TableCell><IpCell ip={e.ip} note={e.ip_note} /></TableCell>
                      <TableCell className="text-slate-600">{e.name}</TableCell>
                      <TableCell className="text-slate-600">{e.node}</TableCell>
                      <TableCell className="max-w-80 text-xs"><DiffCell e={e} /></TableCell>
                      <TableCell className="text-xs text-slate-600" title={e.role ? `${e.operator}（${e.role}）` : undefined}>{e.operator}</TableCell>
                    </TableRow>
                  ))}
                  {loading && (events?.items ?? []).length === 0 && <TableSkeleton rows={5} cols={7} />}
                  {!loading && (events?.items ?? []).length === 0 && (
                    <TableRow><TableCell colSpan={7} className="py-10 text-center text-sm text-slate-400">{loadErr || "没有符合条件的事件"}</TableCell></TableRow>
                  )}
                </TableBody>
              </Table>
              {remaining > 0 && (
                <div className="flex justify-center border-t border-slate-100 py-2.5">
                  <Button variant="ghost" size="sm" className="text-xs" onClick={() => setVisible((v) => v + PAGE)}>加载更多（剩余 {remaining} 条）</Button>
                </div>
              )}
            </CardContent>
            {loading && (events?.items ?? []).length === 0 && <Sweep />}
          </Card>
        </TabsContent>
        <TabsContent value="aggregate" className="space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <div className="relative">
              <Search className="absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
              <Input value={query} onChange={(ev) => setQuery(ev.target.value)} placeholder="搜索 IP / 名称 / 节点" className="h-8 w-72 pl-7 text-xs" />
            </div>
            <span className="ml-auto flex h-8 items-center text-xs text-slate-500">{aggTotal !== null && `共 ${aggTotal} 台 VM 有留痕`}</span>
          </div>
          <Card className="border-slate-200">
            <CardContent className="p-0">
              <Table>
                <TableHeader>
                  <TableRow className="bg-slate-50">
                    {["地址", "名称", "节点", "事件数", "涉及类型", "最近事件", ""].map((h) => (
                      <TableHead key={h} className="text-[11px] font-semibold uppercase tracking-wide text-slate-500">{h}</TableHead>
                    ))}
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {groups.map((g) => (
                    // 一台机器 = 数据源 + 节点 + VMID：VMID 会在不同集群上重复，键里少了数据源
                    // 两台撞名的机器就共用一个 React key（第七十五轮后端把这一组合并拆开了）
                    <TableRow key={`${g.source_host_id ?? "无源"}|${g.node ?? "无节点"}|${g.vmid ?? "无VMID"}`}
                      className="hover:bg-slate-50">
                      <TableCell><IpCell ip={g.ip} note={g.ip_note} /></TableCell>
                      <TableCell>{g.name}</TableCell>
                      <TableCell className="text-slate-600">{g.node}</TableCell>
                      <TableCell>{g.count}</TableCell>
                      <TableCell><div className="flex flex-wrap gap-1">{g.types.map((t) => <TypeBadge key={t} type={t} />)}</div></TableCell>
                      <TableCell className="max-w-72 text-xs text-slate-600">
                        <div className="truncate">{g.last} · {g.last_event && <DiffCell e={g.last_event} />}</div>
                      </TableCell>
                      <TableCell><Button variant="ghost" size="sm" className="h-7 text-xs" onClick={() => jumpToVm(g)}><Eye className="mr-1 h-3 w-3" />查看事件</Button></TableCell>
                    </TableRow>
                  ))}
                  {groups.length === 0 && (
                    <TableRow><TableCell colSpan={7} className="py-10 text-center text-sm text-slate-400">{loadErr || "没有符合条件的 VM"}</TableCell></TableRow>
                  )}
                </TableBody>
              </Table>
              {aggRemaining > 0 && (
                <div className="flex justify-center border-t border-slate-100 py-2.5">
                  <Button variant="ghost" size="sm" className="text-xs" onClick={() => setAggVisible((v) => v + PAGE)}>加载更多（剩余 {aggRemaining} 台）</Button>
                </div>
              )}
            </CardContent>
          </Card>
        </TabsContent>
        <TabsContent value="pve" className="space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <div className="relative">
              <Search className="absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
              <Input value={pQuery} onChange={(ev) => setPQuery(ev.target.value)} placeholder="搜索 说明 / 对象 / 节点 / 数据源 / 状态" className="h-8 w-72 pl-7 text-xs" />
            </div>
            {/* 说明的候选由这一轮读回来的存量下发（22 种且会随 PVE 版本长），挑不动就给它检索 */}
            <EntityPicker
              options={[{ value: "all", label: "全部说明" }, ...(tasks?.facets.types ?? []).map((t) => ({ value: t.key, label: `${t.label}（${t.count}）` }))]}
              value={pType}
              onChange={(v) => { setPType(v); setPVisible(PAGE); }}
              placeholder="全部说明"
              searchPlaceholder="搜索说明"
              emptyText="没有匹配的说明"
              className="w-44"
            />
            <Select value={pSource} onValueChange={(v) => { setPSource(v); setPVisible(PAGE); }}>
              <SelectTrigger size="sm" className="w-32 text-xs"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">全部数据源</SelectItem>
                {pSources.map((s) => <SelectItem key={s.value} value={s.value}>{s.label}</SelectItem>)}
              </SelectContent>
            </Select>
            <Select value={pState} onValueChange={(v) => { setPState(v); setPVisible(PAGE); }}>
              <SelectTrigger size="sm" className="w-28 text-xs"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">全部状态</SelectItem>
                <SelectItem value="ok">成功</SelectItem>
                <SelectItem value="failed">失败</SelectItem>
                <SelectItem value="running">进行中</SelectItem>
              </SelectContent>
            </Select>
            <RangeField value={pRange} onChange={setPRange} />
            <Button variant="outline" size="sm" className="h-8 text-xs"
              onClick={() => { pRefresh.current = true; setPNonce((n) => n + 1); }}>
              <RefreshCw className={cn("mr-1 h-3 w-3", pLoading && "animate-spin")} /> 重新读取
            </Button>
            <span className="ml-auto flex h-8 items-center text-xs text-slate-500">
              {tasks && (
                <>
                  采集于 {tasks.collected_at.slice(11, 19)}
                  {tasks.from_cache && "（60 秒内缓存）"}
                </>
              )}
            </span>
            <span className="flex h-8 items-center text-xs text-slate-500">
              {tasks && `共 ${tasks.total} 条任务`}
            </span>
          </div>
          {/* 读得不完整要说出来：截断与读不到的数据源留在筛选栏下面一行 */}
          {tasks && (tasks.truncated || pFailed.length > 0) && (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500">
              {tasks.truncated && <span className="text-amber-700">达到单次读取上限，这一窗口显示不完整</span>}
              {pFailed.map((s) => (
                <span key={`${s.source_host_id}-${s.node}`} className="flex items-center gap-1 text-rose-700">
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                  {s.source_host_name}{s.node ? ` · ${s.node}` : ""}：数据源未读到（{s.error}）
                </span>
              ))}
            </div>
          )}
          <Card className={cn("border-slate-200", pLoading && (tasks?.rows ?? []).length === 0 && "relative overflow-hidden")}>
            <CardContent className="p-0">
              <Table>
                <TableHeader>
                  <TableRow className="bg-slate-50">
                    {["开始时间", "结束时间", "耗时", "数据源", "节点", "说明", "对象", "PVE 账号", "状态"].map((h) => (
                      <TableHead key={h} className="text-[11px] font-semibold uppercase tracking-wide text-slate-500">{h}</TableHead>
                    ))}
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {(tasks?.rows ?? []).map((r) => (
                    <TableRow key={`${r.source_host_id}|${r.upid}`} className="hover:bg-slate-50">
                      <TableCell className="whitespace-nowrap text-xs tabular-nums text-slate-600">{r.started_at ?? "—"}</TableCell>
                      <TableCell className="whitespace-nowrap text-xs tabular-nums text-slate-600">{r.ended_at ?? "—"}</TableCell>
                      <TableCell className="whitespace-nowrap text-xs tabular-nums text-slate-600">{durationText(r.duration_sec)}</TableCell>
                      <TableCell className="whitespace-nowrap text-slate-600">{r.source_host_name}</TableCell>
                      <TableCell className="whitespace-nowrap text-slate-600">{r.node ?? "—"}</TableCell>
                      <TableCell className="whitespace-nowrap">{r.type_label ?? "—"}</TableCell>
                      <TableCell><TaskObjectCell row={r} /></TableCell>
                      <TableCell className="whitespace-nowrap text-xs text-slate-600">{r.pve_user || "—"}</TableCell>
                      <TableCell><TaskStateCell row={r} /></TableCell>
                    </TableRow>
                  ))}
                  {/* 读不到的数据源在上面那行里各说各的原因，这里不再重复一遍 */}
                  {pLoading && (tasks?.rows ?? []).length === 0 && <TableSkeleton rows={5} cols={9} />}
                  {!pLoading && (tasks?.rows ?? []).length === 0 && (
                    <TableRow><TableCell colSpan={9} className="py-10 text-center text-sm text-slate-400">{pErr || (pFailed.length ? "本轮没有任何数据源读回任务" : "这一窗口内没有任务记录")}</TableCell></TableRow>
                  )}
                </TableBody>
              </Table>
              {pRemaining > 0 && (
                <div className="flex justify-center border-t border-slate-100 py-2.5">
                  <Button variant="ghost" size="sm" className="text-xs" onClick={() => setPVisible((v) => v + PAGE)}>加载更多（剩余 {pRemaining} 条）</Button>
                </div>
              )}
            </CardContent>
            {pLoading && (tasks?.rows ?? []).length === 0 && <Sweep />}
          </Card>
        </TabsContent>
      </Tabs>
    </div>
  );
}
