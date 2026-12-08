import { useCallback, useEffect, useMemo, useState } from "react";
import { useImeSafeInput, useRouteQuery } from "@/lib/route-state";
import { listRouteState } from "@/lib/routes";
import {
  BarChart3,
  CalendarDays,
  CalendarClock,
  ChevronLeft,
  ChevronRight,
  CircleAlert,
  CircleCheck,
  Clock,
  Eye,
  Info,
  Loader2,
  Search,
  SlidersHorizontal,
  X,
} from "lucide-react";
import { format, parseISO } from "date-fns";
import { zhCN } from "date-fns/locale";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Calendar } from "@/components/ui/calendar";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Checkbox } from "@/components/ui/checkbox";
import { AppSelect } from "@/components/app-select";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  Dialog,
  DialogContent,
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
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { FieldError, ToastHost, useToast } from "@/components/bits";
import { Bone, Sweep, TableSkeleton } from "@/components/skeleton";
import type { ViewProps } from "@/components/AppShell";
import { cn } from "@/lib/utils";
import { ApiError } from "@/lib/client";
import { livenessKeyStyle } from "@/lib/status";
import {
  NOTE_MAX,
  batchDispose,
  cancelItem,
  disposeDerived,
  disposeItem,
  extendItem,
  fetchRecycle,
  type BatchDisposeResult,
  type RecyclePage,
  type RecycleRow,
} from "@/lib/recycle";

const headCell = "text-xs font-semibold text-slate-700";
const actionBtn = "h-8 shrink-0 whitespace-nowrap px-3 text-xs";

type TabKey = "all" | "pending" | "expired" | "closed";

// 已超期不是第三种处置状态：它只是待处置里到期日已过的那几行（判据在到期信息那一列）
const isPending = (r: RecycleRow) => r.dispose_state === null || r.dispose_state === "pending";
const isClosed = (r: RecycleRow) => r.dispose_state === "disposed";
// 判据现算的行库里没有条目，行键用 vm_id 才不会撞
const rowKey = (r: RecycleRow) => `v${r.vm_id}`;
// 能动手的只有「台账还在的待处置行」：注销行与已闭环行都只可看
const isSelectable = (r: RecycleRow) => isPending(r) && r.live && r.vm_id !== null;

const dash = (v: string | number | null | undefined) =>
  v === null || v === undefined || v === "" ? <span className="text-slate-300">-</span> : <>{v}</>;

// 存活那一栏只翻显示：在线/离线两颗点按任务书画，其余档位照后端原词（判据在 liveness_of）
const LIVE_LABEL: Partial<Record<string, string>> = { login_ok: "在线", powered_off: "离线" };

function pageWindow(page: number, total: number): (number | "gap")[] {
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1);
  const out: (number | "gap")[] = [1];
  const start = Math.max(2, page - 1);
  const end = Math.min(total - 1, page + 1);
  if (start > 2) out.push("gap");
  for (let i = start; i <= end; i++) out.push(i);
  if (end < total - 1) out.push("gap");
  out.push(total);
  return out;
}

// 上一次读回的清单留在模块里：再进这页先摊缓存、后台静默刷新，不再摆骨架
let recycleCache: RecyclePage | null = null;

export default function Recycle({ onGo }: ViewProps) {
  const [page, setPage] = useState<RecyclePage | null>(recycleCache);
  const canEdit = page?.can_manage === true;
  const [loading, setLoading] = useState(recycleCache === null);
  const [loadErr, setLoadErr] = useState<string | null>(null);

  const { params, update: updateRoute } = useRouteQuery();
  const tab: TabKey = (["pending", "expired", "closed"] as string[]).includes(params.get("status") ?? "") ? params.get("status") as TabKey : "all";
  const setTab = (value: TabKey) => updateRoute({ status: value === "all" ? null : value, page: null }, false);
  const query = params.get("q") ?? "";
  const setQuery = (value: string) => updateRoute({ q: value, page: null });
  const imeSearch = useImeSafeInput(query, changeQuery);
  // 筛选三件套：资产归属 / 存活状态 / 到期日期范围。草稿与应用分开，点「应用」才生效
  const fOwner = params.get("owner") ?? "";
  const fLive = ["online", "offline"].includes(params.get("liveness") ?? "") ? params.get("liveness")! : "";
  const fFrom = /^\d{4}-\d{2}-\d{2}$/.test(params.get("from") ?? "") ? params.get("from")! : "";
  const fTo = /^\d{4}-\d{2}-\d{2}$/.test(params.get("to") ?? "") ? params.get("to")! : "";
  const setFOwner = (value: string) => updateRoute({ owner: value, page: null });
  const setFLive = (value: string) => updateRoute({ liveness: value, page: null });
  const setFFrom = (value: string) => updateRoute({ from: value, page: null });
  const setFTo = (value: string) => updateRoute({ to: value, page: null });
  const [draft, setDraft] = useState({ owner: fOwner, live: fLive, from: fFrom, to: fTo });
  const [filterOpen, setFilterOpen] = useState(false);
  const [dateOpen, setDateOpen] = useState(false);

  const [selected, setSelected] = useState<Set<string>>(new Set());
  const setPageNo = (value: number | ((previous: number) => number)) => {
    const next = typeof value === "function" ? value(pageNo) : value;
    updateRoute({ page: next === 1 ? null : String(next) }, false);
  };
  const setPageSize = (value: number) => updateRoute({ pageSize: value === 10 ? null : String(value), page: null });
  const [busyKey, setBusyKey] = useState<string | null>(null);

  const [extend, setExtend] = useState<RecycleRow | null>(null);
  const [extendDate, setExtendDate] = useState("");
  const [extendDateOpen, setExtendDateOpen] = useState(false);
  const [extendErr, setExtendErr] = useState<string | undefined>();
  const [extendBusy, setExtendBusy] = useState(false);
  const [confirm, setConfirm] = useState<RecycleRow | null>(null);
  const [confirmNote, setConfirmNote] = useState("");
  const [cancelRow, setCancelRow] = useState<RecycleRow | null>(null);
  const [cancelNote, setCancelNote] = useState("");
  const [detail, setDetail] = useState<RecycleRow | null>(null);
  const [batch, setBatch] = useState<{ rows: RecycleRow[]; note: string } | null>(null);
  const [batchResult, setBatchResult] = useState<BatchDisposeResult | null>(null);
  const [batchBusy, setBatchBusy] = useState(false);
  const { items: toasts, show, dismiss } = useToast();

  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const data = await fetchRecycle();
      recycleCache = data;
      setPage(data);
      if (!silent) setLoadErr(null);
    } catch (e) {
      if (silent) throw e;
      setPage(null);
      setLoadErr(e instanceof Error ? e.message : "清单读取失败");
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    load(recycleCache !== null).catch(() => undefined);
  }, [load]);

  const rows = page?.items ?? [];

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return rows.filter((r) => {
      if (tab === "pending" && !isPending(r)) return false;
      if (tab === "expired" && !(isPending(r) && r.overdue_days !== null)) return false;
      if (tab === "closed" && !isClosed(r)) return false;
      if (q) {
        const hay = `${r.name ?? ""} ${r.vmid ?? ""} ${r.ip ?? ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      if (fOwner && r.owner_object !== fOwner) return false;
      if (fLive === "online" && r.liveness !== "login_ok") return false;
      if (
        fLive === "offline" &&
        !(r.liveness && r.liveness !== "login_ok" && r.liveness !== "no_ledger" && r.liveness !== "recycled")
      )
        return false;
      if (fFrom && (!r.expiry_date || r.expiry_date < fFrom)) return false;
      if (fTo && (!r.expiry_date || r.expiry_date > fTo)) return false;
      return true;
    });
  }, [rows, tab, query, fOwner, fLive, fFrom, fTo]);

  // 选择集只认「当前筛选范围内的可操作行」：切 Tab、搜、筛之后，圈外的选择自动清掉；
  // 跨页选择保留（全选只盖当前页，不默认全量跨页勾选）
  useEffect(() => {
    const keys = new Set(filtered.filter(isSelectable).map(rowKey));
    setSelected((cur) => {
      if ([...cur].every((k) => keys.has(k))) return cur;
      return new Set([...cur].filter((k) => keys.has(k)));
    });
  }, [filtered]);

  const { page: pageNo, pages: totalPages, size: pageSize } = listRouteState(params, filtered.length, 10, [10, 20, 50, 100]);

  const pageRows = filtered.slice((pageNo - 1) * pageSize, pageNo * pageSize);
  const pageSelectable = pageRows.filter(isSelectable);
  const allSel = pageSelectable.length > 0 && pageSelectable.every((r) => selected.has(rowKey(r)));
  const someSel = pageSelectable.some((r) => selected.has(rowKey(r)));

  function toggleAll() {
    setSelected((cur) => {
      const next = new Set(cur);
      if (allSel) pageSelectable.forEach((r) => next.delete(rowKey(r)));
      else pageSelectable.forEach((r) => next.add(rowKey(r)));
      return next;
    });
  }

  function changeTab(next: TabKey) {
    setTab(next);
    setPageNo(1);
  }

  function changeQuery(v: string) {
    setQuery(v);
    setPageNo(1);
  }

  function applyFilter() {
    setFOwner(draft.owner);
    setFLive(draft.live);
    setFFrom(draft.from);
    setFTo(draft.to);
    setPageNo(1);
    setDateOpen(false);
    setFilterOpen(false);
  }

  function resetFilter() {
    setDraft({ owner: "", live: "", from: "", to: "" });
    setFOwner("");
    setFLive("");
    setFFrom("");
    setFTo("");
    setPageNo(1);
    setDateOpen(false);
    setFilterOpen(false);
  }

  const ownerOptions = useMemo(() => {
    const set = new Set<string>();
    rows.forEach((r) => {
      if (r.owner_object) set.add(r.owner_object);
    });
    return [...set].sort((a, b) => a.localeCompare(b, "zh"));
  }, [rows]);

  const batchRows = useMemo(
    () => rows.filter((r) => selected.has(rowKey(r))),
    [rows, selected],
  );

  async function submitExtend() {
    if (!extend || extend.vm_id === null) return;
    if (!extendDate) {
      setExtendErr("请选择新的到期日期");
      return;
    }
    setExtendBusy(true);
    try {
      const res = await extendItem(extend.vm_id, extendDate);
      setExtend(null);
      await load(true);
      show(
        "ok",
        res.stays
          ? `「${extend.name}」已延期至 ${extendDate}，仍按到期处理`
          : `「${extend.name}」已延期至 ${extendDate}，已退出回收清单`,
      );
    } catch (e) {
      // 延期失败保留弹窗与已填内容，错误就地展示
      setExtendErr(e instanceof ApiError ? e.message : "延期保存失败，请稍后重试");
    } finally {
      setExtendBusy(false);
    }
  }

  function openExtend(r: RecycleRow) {
    setExtend(r);
    setExtendDate(r.expiry_date ?? "");
    setExtendErr(undefined);
  }

  async function submitConfirm() {
    const row = confirm;
    if (!row || row.vm_id === null) return;
    const key = rowKey(row);
    setBusyKey(key);
    try {
      if (row.id !== null) await disposeItem(row.id, confirmNote.trim());
      else await disposeDerived(row.vm_id, confirmNote.trim());
      setSelected((cur) => {
        const next = new Set(cur);
        next.delete(key);
        return next;
      });
      setConfirm(null);
      await load(true);
      show("ok", `「${row.name}」已确认处置，台账置为已回收`);
    } catch (e) {
      show("err", e instanceof ApiError ? e.message : "处置失败，请稍后重试");
    } finally {
      setBusyKey(null);
    }
  }

  async function submitBatch() {
    if (!batch || batch.rows.length === 0) return;
    setBatchBusy(true);
    try {
      const res = await batchDispose(
        batch.rows.map((r) => r.vm_id as number),
        batch.note.trim() || null,
      );
      await load(true);
      if (res.failed === 0) {
        setBatch(null);
        setBatchResult(null);
        show("ok", `已确认处置 ${res.succeeded} 台资产`);
      } else {
        // 部分失败：弹窗留在原地换成成功/失败明细，不把失败的机器说成已闭环
        setBatchResult(res);
      }
    } catch (e) {
      show("err", e instanceof ApiError ? e.message : "批量处置失败，请稍后重试");
      setBatch(null);
      setBatchResult(null);
    } finally {
      setBatchBusy(false);
    }
  }

  function closeBatch() {
    setBatch(null);
    setBatchResult(null);
  }

  const summary = page?.summary;
  const tabs: { key: TabKey; label: string; count: number }[] = [
    { key: "all", label: "全部", count: summary?.total ?? 0 },
    { key: "pending", label: "待处置", count: summary?.pending ?? 0 },
    { key: "expired", label: "已超期", count: summary?.expired ?? 0 },
    { key: "closed", label: "已闭环", count: summary?.disposed ?? 0 },
  ];
  const activeTabIndex = Math.max(0, tabs.findIndex((item) => item.key === tab));

  const cards = [
    {
      title: "待处置",
      value: summary?.pending ?? 0,
      desc: "等待运维处理",
      icon: Clock,
      box: "bg-[var(--brand-soft)] text-[var(--brand)]",
      valueColor: "text-slate-900",
    },
    {
      title: "已超期",
      value: summary?.expired ?? 0,
      desc: "超过计划到期时间",
      icon: CircleAlert,
      box: "bg-rose-50 text-rose-600",
      valueColor: "text-rose-600",
    },
    {
      title: "已闭环",
      value: summary?.disposed ?? 0,
      desc: "完成回收确认",
      icon: CircleCheck,
      box: "bg-emerald-50 text-emerald-600",
      valueColor: "text-emerald-600",
    },
  ];

  const hasScope = query.trim() !== "" || fOwner !== "" || fLive !== "" || fFrom !== "" || fTo !== "";
  const filterCount = [fOwner, fLive, fFrom || fTo].filter(Boolean).length;
  const cols = canEdit ? 7 : 6;

  return (
    <div data-ui-surface="recycle" className="space-y-4">
      {/* 概览与列表共享数据；统一容器避免 Card 默认 padding 叠加。 */}
      <Card className="gap-3 border-slate-200 p-4">
        <div className="flex items-center gap-2">
          <BarChart3 className="size-4 text-[var(--brand)]" />
          <h2 className="text-sm font-semibold text-slate-900">回收处置概览</h2>
          <span className="ml-1 text-xs text-slate-500">实时统计</span>
        </div>
        <div className="grid gap-3 sm:grid-cols-3">
        {loading && !page
          ? Array.from({ length: 3 }, (_, i) => (
              <div key={i} className="flex min-h-24 items-center gap-4 rounded-lg border border-slate-100 bg-slate-50/70 p-4 sm:min-h-28">
                  <Bone className="size-14 shrink-0 rounded-full" />
                  <div className="relative min-w-0 flex-1 overflow-hidden">
                    <Bone className="h-8 w-14" />
                    <Bone className="mt-2 h-3 w-12" />
                    <Bone className="mt-1.5 h-3 w-24" />
                    <Sweep />
                  </div>
              </div>
            ))
          : cards.map((c) => (
              <div key={c.title} className="flex min-h-24 items-center gap-4 rounded-lg border border-slate-100 bg-slate-50/70 px-4 py-3 sm:min-h-28 sm:px-5 sm:py-4">
                  <span className={cn("grid size-14 shrink-0 place-items-center rounded-full ring-4 ring-card/70", c.box)}>
                    <c.icon className="size-7" strokeWidth={1.9} />
                  </span>
                  <div className="min-w-0">
                    <div className={cn("text-[32px] leading-9 font-semibold tracking-tight tabular-nums", c.valueColor)}>
                      {c.value}
                    </div>
                    <div className="mt-0.5 text-sm font-medium text-slate-800">{c.title}</div>
                    <div className="mt-1 text-xs text-slate-500">{c.desc}</div>
                  </div>
              </div>
            ))}
        </div>
      </Card>

      {loadErr && (
        <div className="flex items-center justify-between rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
          <span>请求失败（{loadErr}）</span>
          <Button variant="outline" size="sm" className="h-7 px-2 text-xs" onClick={() => load()}>
            重试
          </Button>
        </div>
      )}

          {/* 状态 Tab + 搜索 + 筛选 */}
          <div className="flex flex-wrap items-center justify-between gap-3 py-1">
            <div
              className="relative grid w-full grid-cols-4 rounded-[var(--radius)] bg-slate-100/80 p-1 sm:w-auto"
              role="group"
              aria-label="按处置状态筛选"
            >
              <span
                aria-hidden="true"
                className="pointer-events-none absolute inset-y-1 left-1 bg-primary shadow-sm transition-transform duration-300 ease-[cubic-bezier(0.22,1,0.36,1)] motion-reduce:transition-none"
                style={{
                  width: "calc((100% - 0.5rem) / 4)",
                  borderRadius: "max(0px, calc(var(--radius) - 2px))",
                  transform: `translateX(${activeTabIndex * 100}%)`,
                }}
              />
              {tabs.map((t) => (
                <button
                  key={t.key}
                  type="button"
                  aria-pressed={tab === t.key}
                  onClick={() => changeTab(t.key)}
                  className={cn(
                    "relative z-10 inline-flex h-8 min-w-0 items-center justify-center gap-1 rounded-[calc(var(--radius)-2px)] px-2 text-xs font-medium transition-colors duration-200 ease-out focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--brand-ring)] focus-visible:ring-offset-2 sm:h-9 sm:min-w-20 sm:gap-1.5 sm:px-3 sm:text-[13px]",
                    tab === t.key
                      ? "text-primary-foreground"
                      : "text-slate-600 hover:bg-[var(--brand-soft)] hover:text-[var(--brand)]",
                  )}
                >
                  <span className="truncate">{t.label}</span>
                  <span className={cn("shrink-0 rounded-[calc(var(--radius)-3px)] px-1.5 text-[11px] tabular-nums transition-colors duration-200", tab === t.key ? "bg-primary-foreground/15 text-primary-foreground" : "bg-card/80 text-slate-500")}>{t.count}</span>
                </button>
              ))}
            </div>
            <div className="flex w-full items-center gap-3 xl:w-[46%]">
              <div className="relative min-w-0 flex-1">
                <Search className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-slate-400" />
                <Input
                  {...imeSearch}
                  placeholder="搜索资产名称、VMID、IP 地址"
                  aria-label="搜索回收资产"
                  className="h-10 w-full border-slate-200 bg-card pr-10 pl-10 text-[13px] shadow-xs"
                />
                {imeSearch.value && (
                  <button type="button" aria-label="清除搜索" onClick={() => changeQuery("")} className="absolute top-1/2 right-2 grid size-6 -translate-y-1/2 place-items-center rounded text-slate-400 hover:bg-slate-100 hover:text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
                    <X className="size-3.5" />
                  </button>
                )}
              </div>
              <Popover
                open={filterOpen}
                onOpenChange={(open) => {
                  setFilterOpen(open);
                  if (!open) setDateOpen(false);
                }}
              >
                <PopoverTrigger asChild>
                  <Button variant="outline" size="sm" className={cn("h-10 gap-2 bg-card px-4 text-[13px]", filterCount > 0 && "border-[var(--brand-border)] bg-[var(--brand-soft)] text-[var(--brand)]")}>
                    <SlidersHorizontal className="size-4" />
                    筛选
                    {filterCount > 0 && <span className="grid size-4 place-items-center rounded-full bg-primary text-[10px] text-primary-foreground">{filterCount}</span>}
                  </Button>
                </PopoverTrigger>
                <PopoverContent data-ui-surface="recycle" align="end" className="w-80 max-w-[calc(100vw-2rem)] p-4">
                  <div className="space-y-3">
                    <div className="border-b border-slate-100 pb-3 text-sm font-semibold">筛选资产</div>
                    <div className="space-y-1.5">
                      <Label className="text-xs">资产归属</Label>
                      <AppSelect label="资产归属" value={draft.owner} onChange={owner => setDraft(d => ({ ...d, owner }))} className="w-full" options={[{ value: "", label: "全部" }, ...ownerOptions.map(o => ({ value: o, label: o }))]} />
                    </div>
                    <div className="space-y-1.5">
                      <Label className="text-xs">存活状态</Label>
                      <AppSelect label="存活状态" value={draft.live} onChange={live => setDraft(d => ({ ...d, live }))} className="w-full" options={[{ value: "", label: "全部" }, { value: "online", label: "在线" }, { value: "offline", label: "离线" }]} />
                    </div>
                    <div className="space-y-1.5">
                      <Label className="text-xs">到期日期范围</Label>
                      <Popover open={dateOpen} onOpenChange={setDateOpen}>
                        <PopoverTrigger asChild>
                          <Button
                            type="button"
                            variant="outline"
                            aria-label="选择到期日期范围"
                            className={cn(
                              "h-9 w-full justify-start gap-2 bg-card px-3 text-left text-xs font-normal",
                              !draft.from && !draft.to && "text-muted-foreground",
                            )}
                          >
                            <CalendarDays className="size-3.5 shrink-0 text-[var(--brand)]" />
                            <span className="min-w-0 flex-1 truncate">
                              {draft.from && draft.to
                                ? `${draft.from} 至 ${draft.to}`
                                : draft.from
                                  ? `${draft.from} 起`
                                  : draft.to
                                    ? `截至 ${draft.to}`
                                    : "选择日期范围"}
                            </span>
                          </Button>
                        </PopoverTrigger>
                        <PopoverContent
                          data-ui-surface="recycle"
                          align="end"
                          sideOffset={8}
                          className="w-auto max-w-[calc(100vw-1rem)] overflow-hidden rounded-[var(--radius)] p-0"
                        >
                          <Calendar
                            mode="range"
                            locale={zhCN}
                            selected={{
                              from: draft.from ? parseISO(draft.from) : undefined,
                              to: draft.to ? parseISO(draft.to) : undefined,
                            }}
                            onSelect={(range) =>
                              setDraft((current) => ({
                                ...current,
                                from: range?.from ? format(range.from, "yyyy-MM-dd") : "",
                                to: range?.to ? format(range.to, "yyyy-MM-dd") : "",
                              }))
                            }
                            defaultMonth={draft.from ? parseISO(draft.from) : undefined}
                            fixedWeeks
                            className="border-b border-border/70 bg-popover"
                          />
                          <div className="flex items-center justify-between bg-popover px-3 py-2.5">
                            <Button
                              type="button"
                              variant="ghost"
                              size="sm"
                              className="h-8 px-2 text-xs"
                              disabled={!draft.from && !draft.to}
                              onClick={() => setDraft((current) => ({ ...current, from: "", to: "" }))}
                            >
                              清除
                            </Button>
                            <Button
                              type="button"
                              size="sm"
                              className="h-8 px-3 text-xs"
                              onClick={() => setDateOpen(false)}
                            >
                              完成
                            </Button>
                          </div>
                        </PopoverContent>
                      </Popover>
                    </div>
                    <div className="flex items-center justify-between pt-1">
                      <Button variant="ghost" size="sm" className="h-8 px-2 text-xs" onClick={resetFilter}>
                        重置
                      </Button>
                      <Button size="sm" className="h-8 px-3 text-xs" onClick={applyFilter}>
                        应用
                      </Button>
                    </div>
                  </div>
                </PopoverContent>
              </Popover>
            </div>
          </div>

      {filterCount > 0 && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-slate-500" aria-label="已应用的筛选条件">
          <span>筛选条件</span>
          {[fOwner && `归属：${fOwner}`, fLive && `存活：${fLive === "online" ? "在线" : "离线"}`, (fFrom || fTo) && `到期：${fFrom || "不限"} 至 ${fTo || "不限"}`].filter(Boolean).map((label) => (
            <span key={String(label)} className="max-w-full truncate rounded-md border border-slate-200 bg-card px-2.5 py-1" title={String(label)}>{label}</span>
          ))}
          <button type="button" onClick={resetFilter} className="rounded px-1 py-1 text-[var(--brand)] hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">清除筛选</button>
        </div>
      )}

      <Card className={cn("gap-0 overflow-hidden border-slate-200 py-0", loading && !page && "relative")}>
        <CardContent className="p-0">
          {/* 批量操作工具栏 */}
          {canEdit && (
            <div className={cn("flex flex-wrap items-center gap-3 border-b border-slate-100 px-4 py-3 transition-colors", selected.size > 0 && "bg-[var(--brand-soft)]")}>
              <Checkbox
                checked={allSel ? true : someSel ? "indeterminate" : false}
                onCheckedChange={() => toggleAll()}
                disabled={pageSelectable.length === 0}
                aria-label="全选当前页待处置资产"
              />
              <span className="text-[13px] text-slate-600">
                已选择 <span className="font-semibold tabular-nums">{selected.size}</span> 项
              </span>
              <Button
                size="sm"
                className="h-8 px-3 text-xs"
                disabled={selected.size === 0}
                onClick={() => {
                  if (batchRows.length === 0) return;
                  setBatch({ rows: batchRows, note: "" });
                  setBatchResult(null);
                }}
              >
                批量确认已处置
              </Button>
              <span className="ml-auto flex items-center gap-1.5 text-xs text-slate-500">
                <Info className="h-3.5 w-3.5" />
                仅允许选择待处置资产
              </span>
            </div>
          )}

          <Table className="min-w-[1400px] table-fixed">
            <TableHeader>
              <TableRow className="bg-slate-50">
                {canEdit && <TableHead className="w-11" />}
                <TableHead className={`${headCell} w-[300px]`}>资产信息</TableHead>
                <TableHead className={`${headCell} w-[190px]`}>资产归属</TableHead>
                <TableHead className={`${headCell} w-[190px]`}>到期信息</TableHead>
                <TableHead className={`${headCell} w-[125px]`}>存活状态</TableHead>
                <TableHead className={`${headCell} w-[125px]`}>处置状态</TableHead>
                <TableHead className={`${headCell} w-[26rem] pr-4 text-right`}>操作</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {loading && !page ? (
                <TableSkeleton rows={6} cols={cols} actions="text" />
              ) : rows.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={cols}>
                    <div className="py-12 text-center">
                      <Clock className="mx-auto h-8 w-8 text-slate-300" />
                      <div className="mt-2 text-xs text-slate-500">回收清单是空的。</div>
                    </div>
                  </TableCell>
                </TableRow>
              ) : filtered.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={cols}>
                    <div className="py-12 text-center">
                      <div className="text-xs text-slate-500">没有匹配的资产</div>
                      {hasScope && (
                        <Button
                          variant="link"
                          size="sm"
                          className="mt-2 h-7 px-2 text-xs"
                          onClick={() => {
                            setQuery("");
                            resetFilter();
                          }}
                        >
                          清除搜索与筛选条件
                        </Button>
                      )}
                    </div>
                  </TableCell>
                </TableRow>
              ) : (
                pageRows.map((r) => {
                  const key = rowKey(r);
                  const closed = isClosed(r);
                  const sel = isSelectable(r);
                  // 台账里没这条记录就没有可筛的目标，整行不挂点击
                  const canJump = r.live && !!r.name;
                  const liveDot = livenessKeyStyle[r.liveness ?? "no_ledger"].dot;
                  const liveText = LIVE_LABEL[r.liveness ?? "no_ledger"] ?? r.liveness_label;
                  const busy = busyKey === key;
                  const parts = [`VMID ${r.vmid ?? "-"}`, r.node, r.ip].filter(
                    (v) => v !== null && v !== undefined && v !== "",
                  );
                  return (
                    <TableRow
                      key={key}
                      data-state={selected.has(key) ? "selected" : undefined}
                      className={cn("data-[state=selected]:bg-[var(--brand-soft)]", canJump && "group cursor-pointer")}
                      onClick={canJump ? () => onGo("ledger", `q=${encodeURIComponent(r.name ?? "")}`) : undefined}
                    >
                      {canEdit && (
                        <TableCell className="pl-4 pr-0" onClick={(e) => e.stopPropagation()}>
                          <Checkbox
                            checked={selected.has(key)}
                            disabled={!sel}
                            onCheckedChange={(v) =>
                              setSelected((cur) => {
                                const next = new Set(cur);
                                if (v === true) next.add(key);
                                else next.delete(key);
                                return next;
                              })
                            }
                            aria-label={`选择 ${r.name ?? "资产"}`}
                          />
                        </TableCell>
                      )}
                      <TableCell>
                        <div
                          className={cn(
                            "truncate text-sm font-semibold",
                            r.live ? "text-slate-800" : "text-slate-400",
                          )}
                          title={r.name ?? undefined}
                        >
                          {dash(r.name)}
                        </div>
                        <div className="mt-1 truncate text-xs text-slate-500" title={parts.join(" · ")}>{parts.join(" · ")}</div>
                      </TableCell>
                      <TableCell>
                        <div className="truncate text-[13px] font-medium text-slate-700" title={r.owner_object ?? undefined}>{dash(r.owner_object)}</div>
                        <div className="mt-1 truncate text-xs text-slate-500" title={r.owner_name ?? undefined}>负责人：{dash(r.owner_name)}</div>
                      </TableCell>
                      <TableCell>
                        {isPending(r) && r.overdue_days !== null && r.overdue_days !== undefined ? (
                          <>
                            <div className="flex items-center gap-2 text-[13px] font-medium text-rose-600">
                              <Clock className="size-4 shrink-0" />
                              已超期 {r.overdue_days} 天
                            </div>
                            <div className="mt-1 pl-6 text-xs text-slate-500">到期日期：{r.expiry_date}</div>
                          </>
                        ) : (
                          <div className="flex items-center gap-2 text-[13px] text-slate-700">
                            <Clock className="size-4 shrink-0 text-slate-500" />
                            {dash(r.expiry_date ?? r.plan_duration)}
                          </div>
                        )}
                      </TableCell>
                      <TableCell>
                        <div className="flex items-center gap-2">
                          <span className={cn("inline-block h-2 w-2 rounded-full", liveDot)} />
                          <span className="text-[13px] text-slate-600">{liveText}</span>
                        </div>
                      </TableCell>
                      <TableCell>
                        {closed ? (
                          <span className="inline-flex items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-1 text-xs font-medium text-emerald-700">
                            <CircleCheck className="h-3 w-3" />
                            已闭环
                          </span>
                        ) : (
                          <span className="inline-flex items-center gap-1 rounded-full border border-amber-200 bg-amber-50 px-2.5 py-1 text-xs font-medium text-amber-700">
                            <Clock className="h-3 w-3" />
                            待处置
                          </span>
                        )}
                      </TableCell>
                      <TableCell className="pr-4 text-right">
                        <div className="flex flex-nowrap items-center justify-end gap-2">
                          {closed ? (
                            <Button
                              variant="outline"
                              size="sm"
                              className={actionBtn}
                              onClick={(e) => {
                                e.stopPropagation();
                                setDetail(r);
                              }}
                            >
                              <Eye className="size-3.5" />
                              查看详情
                            </Button>
                          ) : (
                            <>
                              {r.id !== null && <Button variant="outline" size="sm" className={actionBtn} onClick={(e) => { e.stopPropagation(); setDetail(r); }}><Eye className="size-3.5" />查看详情</Button>}
                              {canEdit && r.id !== null && <Button variant="outline" size="sm" className={actionBtn} onClick={(e) => { e.stopPropagation(); setCancelNote(""); setCancelRow(r); }}>取消申请</Button>}
                              <Button
                                variant="outline"
                                size="sm"
                                className={actionBtn}
                                disabled={!canEdit || busy || !r.live}
                                title={r.live ? "更新原资产的到期日期" : "台账里这条记录已注销，改不了到期日期"}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  openExtend(r);
                                }}
                              >
                                <CalendarClock className="size-3.5" />
                                延期
                              </Button>
                              <Button
                                size="sm"
                                className={actionBtn}
                                disabled={!canEdit || busy || !r.live}
                                title={r.live ? "确认已在 PVE 侧处置完，台账置为已回收" : "台账里这条记录已注销，确认不了处置"}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  setConfirmNote(""); setConfirm(r);
                                }}
                              >
                                确认已处置
                              </Button>
                            </>
                          )}
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })
              )}
            </TableBody>
          </Table>

          {/* 分页：统计卡的数不受分页影响，这里只数当前筛选结果 */}
          <div className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-100 px-4 py-3.5">
            <div className="text-xs text-slate-500">
              共 <span className="font-medium tabular-nums text-slate-700">{filtered.length}</span> 条
              {selected.size > 0 && (
                <>
                  ，已选择 <span className="font-medium tabular-nums text-slate-700">{selected.size}</span> 条
                </>
              )}
            </div>
            <div className="flex items-center gap-1">
              <Button
                variant="outline"
                size="icon"
                className="size-8 bg-card"
                disabled={pageNo <= 1}
                aria-label="上一页"
                onClick={() => setPageNo((p) => Math.max(1, p - 1))}
              >
                <ChevronLeft className="h-4 w-4" />
              </Button>
              {pageWindow(pageNo, totalPages).map((p, i) =>
                p === "gap" ? (
                  <span key={`g${i}`} className="px-1 text-xs text-slate-400">
                    …
                  </span>
                ) : (
                  <button
                    key={p}
                    type="button"
                    aria-label={`第 ${p} 页`}
                    aria-current={p === pageNo ? "page" : undefined}
                    onClick={() => setPageNo(p)}
                    className={cn(
                      "h-8 min-w-8 rounded-md border px-2 text-xs tabular-nums transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                      p === pageNo
                        ? "border-primary bg-primary font-medium text-primary-foreground shadow-sm"
                        : "border-slate-200 text-slate-600 hover:bg-slate-100",
                    )}
                  >
                    {p}
                  </button>
                ),
              )}
              <Button
                variant="outline"
                size="icon"
                className="size-8 bg-card"
                disabled={pageNo >= totalPages}
                aria-label="下一页"
                onClick={() => setPageNo((p) => Math.min(totalPages, p + 1))}
              >
                <ChevronRight className="h-4 w-4" />
              </Button>
              <AppSelect label="每页条数" value={String(pageSize)} onChange={value => { setPageSize(Number(value)); setPageNo(1); }} className="ml-2" options={[10, 20, 50, 100].map(n => ({ value: String(n), label: `${n} 条 / 页` }))} />
            </div>
          </div>
        </CardContent>
        {loading && !page && <Sweep />}
      </Card>

      {/* 延期弹窗：改原资产的到期日期，不是删一条清单记录 */}
      <Dialog open={!!extend} onOpenChange={(v) => !v && setExtend(null)}>
        <DialogContent data-ui-surface="recycle" className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>延期处理</DialogTitle>
          </DialogHeader>
          <div className="space-y-3 text-xs">
            <div className="space-y-1.5 rounded-md bg-slate-50 p-3">
              <div className="flex justify-between">
                <span className="text-slate-500">资产名称</span>
                <span className="font-medium text-slate-800">{dash(extend?.name)}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-slate-500">VMID</span>
                <span className="font-medium text-slate-800">{dash(extend?.vmid)}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-slate-500">当前到期日期</span>
                <span className="font-medium text-slate-800">
                  {dash(extend?.expiry_date ?? extend?.plan_duration)}
                </span>
              </div>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="recycle-extend-date" className="text-xs">新的到期日期</Label>
              <Popover open={extendDateOpen} onOpenChange={setExtendDateOpen}>
                <PopoverTrigger asChild>
                  <Button
                    id="recycle-extend-date"
                    type="button"
                    variant="outline"
                    aria-label="新的到期日期"
                    className={cn(
                      "h-9 w-full justify-start gap-2 px-3 text-xs font-normal",
                      extendErr && "border-rose-400",
                      !extendDate && "text-muted-foreground",
                    )}
                  >
                    <CalendarDays className="size-3.5 shrink-0 text-[var(--brand)]" />
                    <span className="tabular-nums">{extendDate || "选择到期日期"}</span>
                  </Button>
                </PopoverTrigger>
                <PopoverContent data-ui-surface="recycle" align="start" className="w-auto max-w-[calc(100vw-1rem)] p-0">
                  <Calendar
                    mode="single"
                    locale={zhCN}
                    captionLayout="dropdown"
                    selected={extendDate ? parseISO(extendDate) : undefined}
                    defaultMonth={extendDate ? parseISO(extendDate) : undefined}
                    fixedWeeks
                    onSelect={(date) => {
                      if (!date) return;
                      setExtendDate(format(date, "yyyy-MM-dd"));
                      setExtendErr(undefined);
                      setExtendDateOpen(false);
                    }}
                  />
                  <div className="flex justify-end border-t border-border/70 px-3 py-2">
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      className="h-8 px-2 text-xs"
                      disabled={!extendDate}
                      onClick={() => {
                        setExtendDate("");
                        setExtendErr(undefined);
                        setExtendDateOpen(false);
                      }}
                    >
                      清除日期
                    </Button>
                  </div>
                </PopoverContent>
              </Popover>
              <FieldError msg={extendErr} />
            </div>
            <p className="text-[11px] leading-relaxed text-slate-400">
              更新到期日期后，系统将重新计算该资产的回收状态。
              如果新日期尚未到期，资产将自动退出当前回收清单。
            </p>
          </div>
          <DialogFooter>
            <Button variant="outline" size="sm" className="h-8 text-xs" onClick={() => setExtend(null)}>
              取消
            </Button>
            <Button size="sm" className="h-8 text-xs" disabled={extendBusy} onClick={submitExtend}>
              {extendBusy && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}
              确认延期
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={!!cancelRow} onOpenChange={(open) => { if (!open) setCancelRow(null); }}><DialogContent data-ui-surface="recycle" className="sm:max-w-md"><DialogHeader><DialogTitle>取消回收申请</DialogTitle></DialogHeader><p className="text-xs text-slate-500">资产：{cancelRow?.name}</p><div className="space-y-2"><Label htmlFor="cancel-reason">取消原因 <span className="text-rose-600">*</span></Label><Textarea id="cancel-reason" value={cancelNote} maxLength={200} onChange={(e) => setCancelNote(e.target.value)} placeholder="请填写取消原因" /></div><DialogFooter><Button variant="outline" onClick={() => setCancelRow(null)}>返回</Button><Button disabled={!cancelNote.trim() || busyKey !== null} onClick={async () => { if (!cancelRow?.id || !cancelNote.trim()) return; setBusyKey(rowKey(cancelRow)); try { await cancelItem(cancelRow.id, cancelNote.trim()); setCancelRow(null); await load(true); show("ok", "回收申请已取消"); } catch (e) { show("err", e instanceof Error ? e.message : "取消失败"); } finally { setBusyKey(null); } }}>确认取消申请</Button></DialogFooter></DialogContent></Dialog>

      {/* 单台确认：二次确认，无备注输入（按任务书） */}
      <AlertDialog open={!!confirm} onOpenChange={(v) => !v && setConfirm(null)}>
        <AlertDialogContent data-ui-surface="recycle">
          <AlertDialogHeader>
            <AlertDialogTitle>确认已处置</AlertDialogTitle>
            <AlertDialogDescription className="text-xs leading-relaxed">
              请确认该资产已经在 PVE 平台完成实际处置。
              <br />
              资产名称：{dash(confirm?.name)}
              <br />
              VMID：{dash(confirm?.vmid)}
              <br />
              确认后，系统将更新该资产的处置状态，
              <br />
              并记录当前操作人和操作时间。
              <br />
              <span className="text-slate-400">注意：本操作不会执行 PVE 删除操作。</span>
            </AlertDialogDescription>
          </AlertDialogHeader>
          <div className="space-y-2"><Label htmlFor="dispose-note">处置说明 <span className="text-rose-600">*</span></Label><Textarea id="dispose-note" value={confirmNote} maxLength={200} onChange={(e) => setConfirmNote(e.target.value)} placeholder="请填写实际处置情况" /></div>
          <AlertDialogFooter>
            <AlertDialogCancel className="h-8 text-xs">取消</AlertDialogCancel>
            <AlertDialogAction
              className="h-8 text-xs"
              disabled={!confirmNote.trim() || busyKey === (confirm ? rowKey(confirm) : null)}
              onClick={(event) => { event.preventDefault(); void submitConfirm(); }}
            >
              确认已处置
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* 批量确认：二次确认 + 选填处置说明；部分失败换成成功/失败明细 */}
      <Dialog open={!!batch} onOpenChange={(v) => !v && closeBatch()}>
        <DialogContent data-ui-surface="recycle" className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>批量确认已处置</DialogTitle>
          </DialogHeader>
          {batch && batchResult ? (
            <div className="space-y-3">
              <div className="text-xs text-slate-600">
                已成功处置 <span className="font-semibold text-emerald-600">{batchResult.succeeded}</span> 台，
                失败 <span className="font-semibold text-rose-600">{batchResult.failed}</span> 台
              </div>
              <div className="max-h-56 space-y-1.5 overflow-y-auto rounded-md border border-slate-100 p-2">
                {batchResult.results.map((res) => {
                  const row = batch.rows.find((r) => r.vm_id === res.vm_id);
                  return (
                    <div key={res.vm_id} className="flex items-start justify-between gap-3 rounded px-2 py-1.5 text-xs">
                      <div className="min-w-0">
                        <div className="truncate font-medium text-slate-700">
                          {row?.name ?? `资产 ${res.vm_id}`}
                          {row?.vmid != null && <span className="ml-1.5 text-[11px] text-slate-400">VMID {row.vmid}</span>}
                        </div>
                        {res.ok ? null : <div className="mt-0.5 text-[11px] text-rose-600">{res.error}</div>}
                      </div>
                      {res.ok ? (
                        <CircleCheck className="mt-0.5 h-4 w-4 shrink-0 text-emerald-500" />
                      ) : (
                        <CircleAlert className="mt-0.5 h-4 w-4 shrink-0 text-rose-500" />
                      )}
                    </div>
                  );
                })}
              </div>
              <DialogFooter>
                <Button size="sm" className="h-8 text-xs" onClick={closeBatch}>
                  关闭
                </Button>
              </DialogFooter>
            </div>
          ) : (
            <div className="space-y-3">
              <div className="text-xs leading-relaxed text-slate-600">
                你即将确认以下 <span className="font-semibold">{batch?.rows.length ?? 0}</span>{" "}
                台资产已完成实际处置。
                <br />
                请确保这些资产已经在 PVE 平台完成相应操作。
              </div>
              <div className="max-h-40 overflow-y-auto rounded-md border border-slate-100">
                {batch?.rows.map((r) => (
                  <div
                    key={rowKey(r)}
                    className="flex items-center justify-between border-b border-slate-50 px-3 py-2 text-xs last:border-b-0"
                  >
                    <span className="truncate font-medium text-slate-700">{r.name ?? "-"}</span>
                    <span className="ml-3 shrink-0 tabular-nums text-slate-400">VMID {r.vmid ?? "-"}</span>
                  </div>
                ))}
              </div>
              <div className="space-y-1.5">
                <Label className="text-xs">处置说明（必填）</Label>
                <Textarea
                  value={batch?.note ?? ""}
                  onChange={(e) => setBatch((b) => (b ? { ...b, note: e.target.value } : b))}
                  placeholder="请输入处置说明"
                  maxLength={NOTE_MAX}
                  rows={3}
                  className="resize-none text-xs"
                />
              </div>
              <p className="text-[11px] leading-relaxed text-slate-400">
                确认后，系统将更新资产处置状态并记录当前操作人和时间。此操作不会执行 PVE 删除操作。
              </p>
              <DialogFooter>
                <Button variant="outline" size="sm" className="h-8 text-xs" onClick={closeBatch}>
                  取消
                </Button>
                <Button size="sm" className="h-8 text-xs" disabled={batchBusy || !batch?.note.trim()} onClick={submitBatch}>
                  {batchBusy && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}
                  确认已处置
                </Button>
              </DialogFooter>
            </div>
          )}
        </DialogContent>
      </Dialog>

      {/* 已闭环详情：操作人与时间读数据库记录，不是页面现摆 */}
      <Dialog open={!!detail} onOpenChange={(v) => !v && setDetail(null)}>
        <DialogContent data-ui-surface="recycle" className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>处置详情</DialogTitle>
          </DialogHeader>
          <div className="space-y-2 rounded-md bg-slate-50 p-3 text-xs">
            {[
              ["资产名称", dash(detail?.name)],
              ["VMID", dash(detail?.vmid)],
              ["IP 地址", dash(detail?.ip)],
              ["资产归属", dash(detail?.owner_object)],
              ["负责人", dash(detail?.owner_name)],
              ["到期日期", dash(detail?.expiry_date ?? detail?.plan_duration)],
              ["申请原因", dash(detail?.application_reason)],
              ["申请人", dash(detail?.marked_by_name)],
              ["申请时间", dash(detail?.marked_at)],
              ["处置状态", detail?.dispose_state_label ? <span className="font-medium text-emerald-600">{detail.dispose_state_label}</span> : dash(null)],
              ["确认操作人", dash(detail?.disposed_by_name)],
              ["确认时间", dash(detail?.disposed_at)],
              ["处置说明", dash(detail?.dispose_note)],
            ].map(([label, value]) => (
              <div key={String(label)} className="flex justify-between gap-4">
                <span className="shrink-0 text-slate-500">{label}</span>
                <span className="min-w-0 text-right font-medium break-all text-slate-800">
                  {value}
                </span>
              </div>
            ))}
          </div>
          <DialogFooter>
            <Button size="sm" className="h-8 text-xs" onClick={() => setDetail(null)}>
              关闭
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <ToastHost items={toasts} onClose={dismiss} />
    </div>
  );
}
