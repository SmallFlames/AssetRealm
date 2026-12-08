import { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Check, ChevronsUpDown, CircleAlert, CircleCheck, X } from "lucide-react";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Separator } from "@/components/ui/separator";
import type { Liveness, AssetStatus, Env, Importance, PwdCheck } from "@/data/mock";
import { cn } from "@/lib/utils";
import {
  assetStyle,
  envStyle,
  importanceStyle,
  livenessKeyStyle,
  livenessStyle,
  pwdCheckStyle,
  gb,
} from "@/lib/status";
import type { LivenessKey } from "@/lib/liveness";

export function StatusDot({ live }: { live: Liveness }) {
  return <span className={cn("inline-block h-2 w-2 rounded-full", livenessStyle[live].dot)} />;
}

export function StatusBadge({ live }: { live: Liveness }) {
  return (
    <Badge variant="outline" className={cn("border font-medium", livenessStyle[live].badge)}>
      {live}
    </Badge>
  );
}

export function AssetBadge({ status }: { status: AssetStatus }) {
  return (
    <Badge variant="outline" className={cn("border font-medium", assetStyle[status])}>
      {status}
    </Badge>
  );
}

export function EnvBadge({ env }: { env: Env }) {
  return <Badge variant="outline" className={cn("border font-medium", envStyle[env])}>{env}</Badge>;
}

export function ImpBadge({ imp }: { imp: Importance }) {
  return <Badge variant="outline" className={cn("border font-medium", importanceStyle[imp])}>{imp}</Badge>;
}

export function PwdBadge({ check }: { check: PwdCheck }) {
  return <Badge variant="outline" className={cn("border font-medium", pwdCheckStyle[check])}>{check}</Badge>;
}
/**
 * 存活结论这一只徽标全站只画一次：台账的「存活状态」列、回收清单的「存活」栏、
 * 存活检测这一页的表格都调它，措辞与配色一起取自后端下发的那对 (liveness, liveness_label)
 * （判据与中文名都只有 `backend/app/liveness.py` 一份）。
 * 宽度沿用台账那一格的 `w-20`：这一列今天从常驻「未探测」变成真结论，格子尺寸不许跟着变。
 */
export function LivenessChip({ k, label }: { k: LivenessKey; label: string }) {
  const s = livenessKeyStyle[k];
  // 已回收不画徽标：徽标是"这台此刻的状态"，它已经不在监控范围，划杠才是实话
  if (!s || k === "recycled") return <span className="text-slate-300">—</span>;
  return (
    <span className="block w-20">
      <Badge variant="outline" className={cn("border text-[10px] font-medium", s.badge)}>{label}</Badge>
    </span>
  );
}

export function Gb({ mb }: { mb: number }) {
  return <span>{gb(mb)}</span>;
}

export function KpiCard(props: { title: string; value: string | number; sub?: string; trend?: "up" | "down" | "flat" }) {
  const { title, value, sub, trend } = props;
  const trendCls =
    trend === "up" ? "text-emerald-600" : trend === "down" ? "text-red-600" : "text-zinc-500";
  return (
    <Card className="border-slate-200">
      <CardHeader className="flex flex-row items-center justify-between px-4 pb-3 pt-4">
        <CardTitle className="text-xs font-semibold uppercase tracking-wide text-slate-500">{title}</CardTitle>
        {trend && (
          <span className={cn("text-[10px] font-medium", trendCls)}>
            {trend === "up" ? "↑" : trend === "down" ? "↓" : "→"}
          </span>
        )}
      </CardHeader>
      <CardContent className="px-4 pb-5">
        <div className="text-2xl font-semibold tracking-tight">{value}</div>
        {sub && <div className="mt-0.5 text-xs text-slate-500">{sub}</div>}
      </CardContent>
    </Card>
  );
}

export function SectionHeader(props: { title: string; desc?: string; right?: React.ReactNode }) {
  return (
    <div className="mb-4 flex items-end justify-between gap-4">
      <div>
        <h2 className="text-base font-semibold tracking-tight">{props.title}</h2>
        {props.desc && <p className="mt-0.5 text-sm text-slate-500">{props.desc}</p>}
      </div>
      {props.right}
    </div>
  );
}

// 页面级操作条：标题与副标题由 AppShell 顶栏统一呈现，页面内不再重复
export function ActionBar(props: { right?: React.ReactNode }) {
  if (!props.right) return null;
  return <div className="flex flex-wrap items-center justify-end gap-2">{props.right}</div>;
}

export function Divider() {
  return <Separator className="my-4" />;
}

export function EmptyState(props: { title: string; action?: React.ReactNode }) {
  return (
    <div className="flex min-h-64 flex-col items-center justify-center rounded-lg border border-dashed border-slate-300 bg-slate-50 p-8 text-center">
      <div className="text-sm font-medium">{props.title}</div>
      {props.action && <div className="mt-3">{props.action}</div>}
    </div>
  );
}

export interface ToastMsg {
  id: number;
  kind: "ok" | "err";
  text: string;
}

let toastSeq = 0;

// 操作结果浮层：顶部居中、走 portal 压在所有弹窗之上。
// 成功自动收起，错误**不自动消失**——报错被计时器抹掉等于没报，用户没有读完成本和恢复的窗口。
export function useToast(duration = 2400) {
  const [items, setItems] = useState<ToastMsg[]>([]);
  const timers = useRef(new Map<number, number>());
  const dismiss = useCallback((id: number) => {
    window.clearTimeout(timers.current.get(id));
    timers.current.delete(id);
    setItems((cur) => cur.filter((x) => x.id !== id));
  }, []);
  const show = useCallback(
    (kind: ToastMsg["kind"], text: string) => {
      const id = ++toastSeq;
      // 成功说明事情已经办完，之前挂着的错误条此刻只剩噪音 → 一并清掉；
      // 错误只顶掉上一条错误（同类不重复堆），成功条自己会消失。
      setItems((cur) => {
        const kept = kind === "ok" ? [] : cur.filter((x) => x.kind !== "err");
        return [...kept, { id, kind, text }].slice(-3);
      });
      if (kind === "ok") timers.current.set(id, window.setTimeout(() => dismiss(id), duration));
      return id;
    },
    [duration, dismiss],
  );
  useEffect(
    () => () => {
      timers.current.forEach((t) => window.clearTimeout(t));
      timers.current.clear();
    },
    [],
  );
  return { items, show, dismiss };
}

export function ToastHost({ items, onClose }: { items: ToastMsg[]; onClose: (id: number) => void }) {
  if (items.length === 0) return null;
  return createPortal(
    <div className="pointer-events-none fixed left-1/2 top-4 z-[100] flex w-[calc(100vw-2rem)] max-w-md -translate-x-1/2 flex-col gap-2">
      {items.map((t) => {
        const ok = t.kind === "ok";
        const Icon = ok ? CircleCheck : CircleAlert;
        return (
          <div
            key={t.id}
            role={ok ? "status" : "alert"}
            className={cn(
              "pointer-events-auto relative flex items-start gap-2.5 overflow-hidden rounded-lg bg-white py-2.5 pl-4 pr-3 text-sm shadow-xl ring-1 ring-black/5",
              "animate-in slide-in-from-top-2 fade-in-0 duration-150",
              ok ? "text-emerald-800" : "text-rose-800",
            )}
          >
            {/* 左侧色条承担"这是什么级别"的第一眼判断，比小圆点醒目得多 */}
            <span className={cn("absolute inset-y-0 left-0 w-1", ok ? "bg-emerald-500" : "bg-rose-500")} />
            <Icon className={cn("mt-0.5 h-4 w-4 shrink-0", ok ? "text-emerald-600" : "text-rose-600")} />
            <div className="min-w-0 flex-1">
              <div className={cn("font-semibold", ok ? "text-emerald-900" : "text-rose-900")}>
                {ok ? "操作成功" : "操作失败"}
              </div>
              <div className="mt-0.5 leading-snug">{t.text}</div>
            </div>
            <button
              onClick={() => onClose(t.id)}
              className="mt-0.5 shrink-0 text-slate-400 transition-colors hover:text-slate-700"
              aria-label="关闭提示"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        );
      })}
    </div>,
    document.body
  );
}

// 表单字段错误文案：只在用户碰过该字段或提交后出现
export function FieldError({ msg }: { msg?: string }) {
  if (!msg) return null;
  return <p className="mt-1 text-[11px] leading-tight text-rose-600">{msg}</p>;
}

export interface PickerOption {
  value: string;
  label: string;
  /** 次级信息，如登录名 */
  sub?: string;
  /** 右对齐的消歧信息，如所属团队 / 成员数 */
  hint?: string;
  /** 检索串；不填则用 label + sub */
  keywords?: string;
}

// 档案类引用字段的选择器：候选上百也不会摊成一屏通讯录，靠搜索两秒定位。
// 用 Popover+Command 而不是 Select —— Select 只有滚动条、没有检索手段。
export function EntityPicker({
  options,
  value,
  onChange,
  placeholder = "请选择",
  searchPlaceholder = "搜索…",
  emptyText = "没有匹配项",
  className,
}: {
  options: PickerOption[];
  value: string;
  onChange: (v: string) => void;
  placeholder?: string;
  searchPlaceholder?: string;
  emptyText?: string;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  // cmdk 用"检索串"当高亮项的标识，所以它和选项 value 不是一回事，不能混用
  const [active, setActive] = useState("");
  const keyOf = (o: PickerOption) => `${o.value} ${o.keywords ?? `${o.label} ${o.sub ?? ""}`}`;
  const current = options.find((o) => o.value === value);

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (next) setActive(keyOf(options.find((o) => o.value === value) ?? { value: "", label: "" }));
      }}
    >
      <PopoverTrigger asChild>
        <button
          type="button"
          role="combobox"
          aria-expanded={open}
          className={cn(
            "flex h-8 w-full items-center justify-between gap-2 rounded-md border border-slate-200 bg-white px-2.5 text-xs transition-colors",
            "hover:border-slate-300 focus-visible:border-[var(--brand-ring)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--brand-ring)]/40",
            current ? "text-slate-800" : "text-slate-400",
            className,
          )}
        >
          <span className="flex min-w-0 items-baseline gap-1.5">
            <span className="truncate">{current ? current.label : placeholder}</span>
            {/* 重名在这个库里是常态，触发器上就带上账号，别等打开列表才认人 */}
            {current?.sub && <span className="truncate text-slate-400">{current.sub}</span>}
          </span>
          <ChevronsUpDown className="h-3.5 w-3.5 shrink-0 text-slate-400" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="w-(--radix-popover-trigger-width) min-w-[16rem] gap-0 p-0"
        onOpenAutoFocus={(e) => e.preventDefault()}
      >
        <Command value={active} onValueChange={setActive}>
          <CommandInput placeholder={searchPlaceholder} className="h-8 text-xs" />
          <CommandList className="max-h-64">
            <CommandEmpty className="py-6 text-center text-xs text-slate-400">{emptyText}</CommandEmpty>
            <CommandGroup className="p-1">
              {options.map((o) => {
                const selected = o.value === value;
                return (
                  <CommandItem
                    key={o.value}
                    value={keyOf(o)}
                    onSelect={() => {
                      onChange(o.value);
                      setOpen(false);
                    }}
                    className="gap-2 rounded-md px-2 py-1.5 text-xs"
                  >
                    <Check className={cn("h-3.5 w-3.5 shrink-0", selected ? "opacity-100" : "opacity-0")} />
                    <span className="min-w-0 flex-1 truncate">
                      <span className={cn("font-medium", selected ? "text-slate-900" : "text-slate-800")}>
                        {o.label}
                      </span>
                      {o.sub && <span className="ml-1.5 text-slate-400">{o.sub}</span>}
                    </span>
                    {o.hint && <span className="shrink-0 text-[11px] text-slate-400">{o.hint}</span>}
                  </CommandItem>
                );
              })}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}
