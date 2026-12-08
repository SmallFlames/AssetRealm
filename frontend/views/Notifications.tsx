import { useCallback, useEffect, useState } from "react";
import { useRouteQuery } from "@/lib/route-state";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Bone, Sweep } from "@/components/skeleton";
import { ToastHost, useToast } from "@/components/bits";
import { AppTooltip } from "@/components/app-tooltip";
import { AlertTriangle, Bell, Check, CheckCircle2, CircleCheckBig, Clock, Inbox, Loader2, Mail, MessageSquareText, Recycle, Send, ShieldCheck, UserCheck } from "lucide-react";
import { cn } from "@/lib/utils";
import { ApiError } from "@/lib/client";
import {
  acknowledgeNotify, claimNotify, closeNotify, commentNotify, fetchNotificationDetail, fetchNotifications,
  markNotifyRead, manualDeliverNotify, type NotifyAction, type NotifyDetail, type NotifyItem, type NotifyKind, type NotifyPage, type NotifyState, type NotifyEmailDelivery,
} from "@/lib/notifications";
import "./notifications.css";

type FilterKey = "all" | "unread" | NotifyKind;
type StateKey = "all" | NotifyState;

const TYPE_META: Record<NotifyKind, { icon: typeof Bell; iconClass: string; badgeClass: string }> = {
  alert: { icon: AlertTriangle, iconClass: "bg-rose-50 text-rose-600", badgeClass: "bg-rose-50 text-rose-700" },
  due: { icon: Clock, iconClass: "bg-amber-50 text-amber-600", badgeClass: "bg-amber-50 text-amber-700" },
  recycle: { icon: Recycle, iconClass: "bg-violet-50 text-violet-600", badgeClass: "bg-violet-50 text-violet-700" },
  todo: { icon: Inbox, iconClass: "bg-sky-50 text-sky-600", badgeClass: "bg-sky-50 text-sky-700" },
};

const FILTERS: FilterKey[] = ["all", "unread", "alert", "due", "recycle", "todo"];
const FILTER_LABEL: Record<FilterKey, string> = { all: "全部", unread: "未读", alert: "告警", due: "到期提醒", recycle: "回收提醒", todo: "待办" };
const STATE_LABEL: Record<StateKey, string> = { all: "全部处理状态", open: "待认领", claimed: "处理中", resolved: "已恢复", closed: "已关闭" };
const ACTION_LABEL: Record<NotifyAction["action"], string> = { created: "创建事件", read: "标记已读", acknowledged: "确认已知悉", claimed: "认领事件", resolved: "自动恢复", closed: "人工关闭", comment: "补充说明", reminded: "未认领催办", condition_cleared: "触发事实已恢复", unclaimed: "超时自动退回待认领", recipient_synced: "补发收件人", manual_delivery: "手动投递" };

function validFilter(value: string | null): FilterKey { return FILTERS.includes(value as FilterKey) ? value as FilterKey : "all"; }
function validState(value: string | null): StateKey { return value === "open" || value === "claimed" || value === "resolved" || value === "closed" ? value : "all"; }
function errorText(error: unknown, fallback: string) { return error instanceof ApiError ? error.message : fallback; }

export default function Notifications() {
  const { params, update: updateRoute } = useRouteQuery();
  const filter = validFilter(params.get("filter"));
  const state = validState(params.get("state"));
  const [page, setPage] = useState<NotifyPage | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [detail, setDetail] = useState<NotifyDetail | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const [manualItem, setManualItem] = useState<NotifyItem | null>(null);
  const [manualBusy, setManualBusy] = useState(false);
  const [manualError, setManualError] = useState<string | null>(null);
  const { items: toasts, show, dismiss } = useToast();

  const setFilter = (value: FilterKey) => updateRoute({ filter: value === "all" ? null : value }, false);
  const setState = (value: StateKey) => updateRoute({ state: value === "all" ? null : value }, false);
  const load = useCallback(() => {
    fetchNotifications({ kind: FILTERS.includes(filter) && filter !== "all" && filter !== "unread" ? filter : undefined, unread: filter === "unread" ? true : undefined, state: state === "all" ? undefined : state })
      .then(next => { setPage(next); setError(null); })
      .catch(e => setError(errorText(e, "通知加载失败")));
  }, [filter, state]);
  const loadMore = async () => {
    if (!page?.pagination.has_more || loadingMore) return;
    setLoadingMore(true);
    try {
      const next = await fetchNotifications({ kind: FILTERS.includes(filter) && filter !== "all" && filter !== "unread" ? filter : undefined, unread: filter === "unread" ? true : undefined, state: state === "all" ? undefined : state, offset: page.items.length });
      setPage(current => current && { ...next, items: [...current.items, ...next.items] });
      setError(null);
    } catch (e) { setError(errorText(e, "加载更多通知失败")); } finally { setLoadingMore(false); }
  };

  const loadDetail = useCallback((id: number) => {
    fetchNotificationDetail(id).then(next => { setDetail(next); setDetailError(null); }).catch(e => setDetailError(errorText(e, "通知详情加载失败")));
  }, []);

  useEffect(load, [load]);
  useEffect(() => { if (selectedId !== null) loadDetail(selectedId); }, [loadDetail, selectedId]);

  const openItem = async (item: NotifyItem) => {
    setSelectedId(item.id);
    if (item.read) return;
    setPage(current => current && { ...current, counts: { ...current.counts, unread: Math.max(0, current.counts.unread - 1) }, items: current.items.map(row => row.id === item.id ? { ...row, read: true } : row) });
    try {
      // 成功就到此为止：上面这次乐观更新已经把本地 items/counts 改对了，不必再 load()
      // 整页重新拉第一页数据——`load()` 只会请求 offset=0，会把用户之前点「加载更多」
      // 追加进来的那些条目整段覆盖掉，体验上像是翻页状态突然被重置回第一页。
      // 失败才需要 load()：这时本地状态与服务端不一致，必须拿真实数据校正。
      await markNotifyRead(item.id);
      loadDetail(item.id);
    } catch (e) {
      setError(errorText(e, "标记已读失败"));
      load();
    }
  };

  if (!page && !error) return <NotificationsSkeleton />;
  const counts = page?.counts;
  const items = page?.items ?? [];
  const email = counts?.email_by_status;

  return (
    <div data-ui-surface="notifications" className="notification-center space-y-4">
      {error && <Card className="border-slate-200"><CardContent className="p-4 text-xs text-rose-700">{error}</CardContent></Card>}
      <Card className="notification-overview overflow-hidden border-slate-200 bg-gradient-to-r from-[var(--brand-soft)]/70 via-card to-card">
        <CardContent className="flex flex-col gap-5 p-5 lg:flex-row lg:items-center lg:justify-between">
          <div className="flex min-w-0 items-start gap-3">
            <span className="grid h-10 w-10 shrink-0 place-items-center rounded-lg notification-overview-icon bg-primary text-primary-foreground shadow-[0_4px_12px_var(--brand-ring)]"><Bell className="h-5 w-5" strokeWidth={2.2} /></span>
            <div className="min-w-0 pt-0.5"><div className="flex flex-wrap items-center gap-2"><h2 className="notification-overview-title text-sm font-semibold text-slate-900">通知总览</h2>{(counts?.unread ?? 0) > 0 && <span className="notification-unread-count inline-flex items-center gap-1 rounded-full bg-[var(--brand-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--brand)]"><span className="h-1.5 w-1.5 rounded-full bg-[var(--brand)]" />{counts?.unread} 条未读</span>}</div><p className="notification-overview-description mt-1 text-xs text-slate-500">可追溯的通知事件、认领处理与投递记录</p></div>
          </div>
          <div className="notification-metrics flex shrink-0 items-center gap-5 pl-[52px] lg:pl-0"><SummaryMetric label="待认领" value={counts?.by_state.open ?? 0} tone="text-rose-600" /><SummaryMetric label="处理中" value={counts?.by_state.claimed ?? 0} tone="text-amber-600" /><SummaryMetric label="全部通知" value={counts?.total ?? 0} tone="text-[var(--brand)]" /></div>
        </CardContent>
      </Card>

      <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_260px]">
        <section className="min-w-0 space-y-3">
          <div className="notification-filter-bar sticky top-[74px] z-10 flex flex-wrap items-center justify-between gap-3 bg-slate-50 px-1">
            <div className="inline-flex max-w-full gap-1 overflow-x-auto rounded-lg bg-slate-100 p-1">{FILTERS.map(item => <button key={item} type="button" aria-pressed={filter === item} onClick={() => setFilter(item)} className={cn("notification-filter inline-flex shrink-0 items-center gap-1.5 rounded-md px-2.5 py-1.5 text-xs transition-colors duration-150 ease-out focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--brand-ring)]", filter === item ? "bg-white font-medium text-slate-900 shadow-sm" : "text-slate-500 hover:text-slate-700")}>{FILTER_LABEL[item]}<span className={cn("notification-filter-count grid min-w-4 place-items-center rounded-full px-1 py-px text-[10px] font-semibold", filter === item ? "bg-[var(--brand-soft)] text-[var(--brand)]" : "bg-slate-200/80 text-slate-500")}>{item === "all" ? counts?.total ?? 0 : item === "unread" ? counts?.unread ?? 0 : counts?.by_kind[item] ?? 0}</span></button>)}</div>
            <div className="flex items-center gap-2"><label className="sr-only" htmlFor="notification-state">处理状态</label><Select value={state} onValueChange={value => setState(value as StateKey)}><SelectTrigger id="notification-state" size="sm" className="w-36 text-xs"><SelectValue /></SelectTrigger><SelectContent>{(Object.keys(STATE_LABEL) as StateKey[]).map(key => <SelectItem key={key} value={key}>{STATE_LABEL[key]}</SelectItem>)}</SelectContent></Select><span className="notification-result-count shrink-0 text-[11px] text-slate-400">已显示 {items.length} / {page?.pagination.total ?? 0} 条</span></div>
          </div>
          <div className="space-y-2.5">{items.map(item => <NotificationCard key={item.id} notification={item} onOpen={openItem} canManage={!!page?.can_manage} onManual={() => { setManualError(null); setManualItem(item); }} />)}{items.length === 0 && <EmptyState state={state} stationDisabled={page?.station_enabled === false} />}{page?.pagination.has_more && <div className="flex justify-center pt-1"><Button variant="outline" size="sm" disabled={loadingMore} onClick={() => void loadMore()}>{loadingMore && <Loader2 className="animate-spin" data-icon="inline-start" />}加载更多（还有 {page.pagination.total - items.length} 条）</Button></div>}</div>
        </section>

        <aside className="space-y-3 lg:sticky lg:top-[74px] lg:self-start">
          <Card className="border-slate-200 bg-slate-50/70"><CardContent className="p-4"><div className="notification-aside-title flex items-center gap-2 text-sm font-semibold text-slate-900"><span className="grid h-7 w-7 place-items-center rounded-md bg-[var(--brand-soft)] text-[var(--brand)]"><ShieldCheck className="h-4 w-4" strokeWidth={2.25} /></span>处理状态</div><div className="mt-3 space-y-2"><PriorityItem icon={UserCheck} label="待认领" value={`${counts?.by_state.open ?? 0} 条`} tone="bg-rose-50 text-rose-600" /><PriorityItem icon={Clock} label="处理中" value={`${counts?.by_state.claimed ?? 0} 条`} tone="bg-amber-50 text-amber-600" /><PriorityItem icon={CircleCheckBig} label="已解决" value={`${(counts?.by_state.resolved ?? 0) + (counts?.by_state.closed ?? 0)} 条`} tone="bg-emerald-50 text-emerald-600" /></div></CardContent></Card>
          <Card className="border-slate-200"><CardContent className="p-4"><div className="notification-aside-title text-sm font-semibold text-slate-900">投递状态</div><p className="notification-channel-description mt-1 text-[11px] leading-5 text-slate-500">邮件投递与失败重试均保留记录。</p><DeliveryRow label="已投递" value={email?.sent ?? 0} tone="text-emerald-600" /><DeliveryRow label="等待投递" value={(email?.queued ?? 0) + (email?.sending ?? 0)} tone="text-amber-600" /><DeliveryRow label="投递受阻" value={(email?.failed ?? 0) + (email?.blocked ?? 0)} tone="text-rose-600" /></CardContent></Card>
        </aside>
      </div>

      <ToastHost items={toasts} onClose={dismiss} />
      <NotificationDetailDrawer open={selectedId !== null} onOpenChange={open => { if (!open) { setSelectedId(null); setDetail(null); } }} detail={detail} error={detailError} onRefresh={() => { load(); if (selectedId !== null) loadDetail(selectedId); }} />
      <Dialog open={manualItem !== null} onOpenChange={open => { if (!open && !manualBusy) setManualItem(null); }}><DialogContent><DialogHeader><DialogTitle>手动投递邮件</DialogTitle><DialogDescription>将“{manualItem?.title}”发送给当前系统管理组{manualItem?.kind === "alert" || manualItem?.kind === "due" ? "及当前 VM 负责人" : ""}。本次操作会进入事件时间线和系统审计日志。</DialogDescription></DialogHeader>{manualError && <p role="alert" className="text-xs text-rose-600">{manualError}</p>}<DialogFooter><Button variant="outline" disabled={manualBusy} onClick={() => setManualItem(null)}>取消</Button><Button disabled={manualBusy} onClick={async () => { if (!manualItem || manualBusy) return; setManualBusy(true); try { const result = await manualDeliverNotify(manualItem.id); show("ok", `已为 ${result.recipient_count} 位收件人生成手动投递任务`); setManualItem(null); load(); if (selectedId === manualItem.id) loadDetail(manualItem.id); } catch (e) { setManualError(errorText(e, "手动投递失败")); } finally { setManualBusy(false); } }}>{manualBusy && <Loader2 className="animate-spin" data-icon="inline-start" />}确认投递</Button></DialogFooter></DialogContent></Dialog>
    </div>
  );
}

function SummaryMetric({ label, value, tone }: { label: string; value: number; tone: string }) { return <div className="notification-summary-metric text-right" role="group" aria-label={`${label}：${value}`}><div className={cn("notification-summary-value tabular-nums", tone)}>{value}</div><div className="notification-summary-label">{label}</div></div>; }
function PriorityItem({ icon: Icon, label, value, tone }: { icon: typeof Bell; label: string; value: string; tone: string }) { return <div className="flex items-center gap-2.5 rounded-lg bg-white px-2.5 py-2 shadow-[0_1px_1px_rgba(15,23,42,0.02)]"><span className={cn("grid h-7 w-7 place-items-center rounded-md", tone)}><Icon className="h-3.5 w-3.5" strokeWidth={2.25} /></span><span className="notification-priority-label flex-1 text-xs text-slate-600">{label}</span><span className="notification-priority-value text-xs font-semibold tabular-nums text-slate-900">{value}</span></div>; }
function DeliveryRow({ label, value, tone }: { label: string; value: number; tone: string }) { return <div className="notification-channel-row mt-2 flex items-center gap-2 rounded-lg bg-slate-50 px-3 py-2.5 text-xs text-slate-600"><Mail className="h-3.5 w-3.5 text-[var(--brand)]" /><span className="flex-1">{label}</span><span className={cn("font-medium tabular-nums", tone)}>{value}</span></div>; }

function EmptyState({ state, stationDisabled }: { state: StateKey; stationDisabled: boolean }) {
  // 开关关着时这个空列表不是"处理完了"，是"这一页没在给你算"——两种空态不能用同一句话，
  // 否则管理员会以为站内通知一直都没事，而邮件渠道其实还在照常投递（两者互不影响）。
  if (stationDisabled) {
    return <Card className="border-dashed border-slate-200 bg-slate-50/60"><CardContent className="flex flex-col items-center py-12 text-center"><span className="grid h-9 w-9 place-items-center rounded-full bg-slate-100 text-slate-400"><Bell className="h-4 w-4" /></span><div className="mt-3 text-sm font-medium text-slate-700">站内通知已关闭</div><p className="mt-1 text-xs text-slate-400">前往系统设置 → 通知与告警开启「平台站内用户级通知」后可继续查看</p></CardContent></Card>;
  }
  return <Card className="border-dashed border-slate-200 bg-slate-50/60"><CardContent className="flex flex-col items-center py-12 text-center"><span className="grid h-9 w-9 place-items-center rounded-full bg-slate-100 text-slate-400"><Inbox className="h-4 w-4" /></span><div className="mt-3 text-sm font-medium text-slate-700">{state === "resolved" || state === "closed" ? "没有匹配的历史事件" : "当前没有匹配的通知"}</div><p className="mt-1 text-xs text-slate-400">切换类型或处理状态查看其他通知记录</p></CardContent></Card>;
}

function NotificationCard({ notification, onOpen, canManage, onManual }: { notification: NotifyItem; onOpen: (item: NotifyItem) => void; canManage: boolean; onManual: () => void }) {
  const meta = TYPE_META[notification.kind]; const Icon = meta.icon;
  return <Card role="button" tabIndex={0} onClick={() => onOpen(notification)} onKeyDown={event => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); onOpen(notification); } }} data-unread={!notification.read} className={cn("notification-item group cursor-pointer overflow-hidden border-slate-200 transition-all duration-150 ease-out hover:-translate-y-px hover:border-slate-300 hover:shadow-[0_5px_16px_rgba(15,23,42,0.05)]", !notification.read && "border-[var(--brand-border)] bg-[var(--brand-soft)]/30")}><CardContent className="p-4"><div className="flex items-start gap-3"><span className={cn("mt-0.5 grid h-9 w-9 shrink-0 place-items-center rounded-lg", meta.iconClass)}><Icon className="h-4 w-4" strokeWidth={2.25} /></span><div className="min-w-0 flex-1"><div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-1"><div className="flex min-w-0 items-center gap-2">{!notification.read && <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--brand)]" aria-label="未读" />}<h3 className="notification-title truncate text-sm font-semibold text-slate-900">{notification.title}</h3></div><time className="notification-time shrink-0 pt-0.5 text-[11px] tabular-nums text-slate-400">{notification.occurred_at ?? "—"}</time></div><p className="notification-detail mt-1.5 text-xs leading-5 text-slate-600">{notification.detail}</p><div className="mt-3 flex flex-wrap items-center gap-2"><span className={cn("notification-kind rounded-md px-2 py-1 text-[10px] font-medium", meta.badgeClass)}>{notification.kind_label}</span><StateBadge state={notification.state} /><SeverityBadge severity={notification.severity} />{notification.target && <span className="notification-target rounded-md bg-slate-100 px-2 py-1 text-[10px] font-medium text-slate-600">{notification.target}</span>}<EmailBadge status={notification.email_status} />{notification.claimed_by && <span className="inline-flex items-center gap-1 text-[11px] text-slate-500"><UserCheck className="h-3 w-3" />{notification.claimed_by} {notification.state === "claimed" ? "处理中" : "历史认领人"}</span>}{canManage && <span className="ml-auto" onClick={event => event.stopPropagation()} onKeyDown={event => event.stopPropagation()}><Button type="button" variant="outline" size="sm" className="h-7 text-xs" disabled={notification.state !== "open" && notification.state !== "claimed"} title={notification.state !== "open" && notification.state !== "claimed" ? "事件已结束，不能手动投递" : undefined} onClick={onManual}><Send className="h-3 w-3" />手动投递</Button></span>}</div></div></div></CardContent></Card>;
}

function StateBadge({ state }: { state: NotifyState }) { const style: Record<NotifyState, string> = { open: "bg-rose-50 text-rose-700", claimed: "bg-amber-50 text-amber-700", resolved: "bg-emerald-50 text-emerald-700", closed: "bg-slate-100 text-slate-600" }; return <span className={cn("rounded-md px-2 py-1 text-[10px] font-medium", style[state])}>{STATE_LABEL[state]}</span>; }
function SeverityBadge({ severity }: { severity: NotifyItem["severity"] }) { const style = { critical: "text-rose-700", high: "text-orange-700", medium: "text-amber-700", low: "text-slate-500" }[severity]; const label = { critical: "紧急", high: "高", medium: "中", low: "低" }[severity]; return <span className={cn("text-[11px] font-medium", style)}>· {label}</span>; }
function EmailBadge({ status }: { status: NotifyItem["email_status"] }) { if (!status || status === "skipped") return null; const failed = status === "failed" || status === "blocked"; const waiting = status === "queued" || status === "sending"; return <span className={cn("notification-channel-label inline-flex items-center gap-1 text-[11px]", failed ? "text-rose-600" : waiting ? "text-amber-600" : "text-emerald-600")}><Send className="h-3 w-3" />{failed ? "邮件受阻" : waiting ? "邮件待发" : "邮件已投递"}</span>; }
function emailStatusLabel(status: NotifyItem["email_status"]) { return status === "sent" ? "最近一次已投递" : status === "skipped" ? "邮件未启用" : status === "queued" || status === "sending" ? "最近一次待投递" : status === "failed" || status === "blocked" ? "最近一次受阻" : "暂无投递记录"; }
function deliveryPurposeLabel(purpose: NotifyEmailDelivery["purpose"]) { return purpose === "initial" ? "首次通知" : "催办"; }
function deliveryStatusLabel(status: NotifyEmailDelivery["status"]) { return status === "sent" ? "已投递" : status === "skipped" ? "邮件未启用" : status === "queued" || status === "sending" ? "待投递" : status === "blocked" ? "投递受阻" : "投递失败"; }

function NotificationDetailDrawer({ open, onOpenChange, detail, error, onRefresh }: { open: boolean; onOpenChange: (open: boolean) => void; detail: NotifyDetail | null; error: string | null; onRefresh: () => void }) {
  return <Sheet open={open} onOpenChange={onOpenChange}><SheetContent side="right" className="notification-drawer w-full overflow-y-auto p-0 sm:max-w-xl"><SheetHeader className="border-b border-slate-200 px-6 py-5">{detail ? <><SheetTitle className="pr-7 text-base leading-6">{detail.item.title}</SheetTitle><SheetDescription className="mt-2 flex flex-wrap items-center gap-2"><StateBadge state={detail.item.state} /><SeverityBadge severity={detail.item.severity} />{detail.item.origin === "cutover" && <span className="rounded-md bg-sky-50 px-2 py-1 text-[10px] font-medium text-sky-700">切换基线</span>}</SheetDescription></> : <><SheetTitle>通知详情</SheetTitle><SheetDescription>正在读取事件审计记录</SheetDescription></>}</SheetHeader>{error && <p className="m-6 rounded-md bg-rose-50 p-3 text-xs text-rose-700">{error}</p>}{detail && <DetailBody key={detail.item.id} detail={detail} onRefresh={onRefresh} />}</SheetContent></Sheet>;
}

function DetailBody({ detail, onRefresh }: { detail: NotifyDetail; onRefresh: () => void }) {
  const [note, setNote] = useState(""); const [busy, setBusy] = useState<"claim" | "ack" | "close" | "comment" | null>(null); const [error, setError] = useState<string | null>(null);
  const run = async (action: "claim" | "ack" | "close" | "comment") => { if (action === "claim" && claimNeedsNote && !note.trim()) { setError("高等级事件必须先填写处理说明，才能认领。"); return; } setBusy(action); try { if (action === "claim") await claimNotify(detail.item.id, note || undefined); if (action === "ack") await acknowledgeNotify(detail.item.id, note || undefined); if (action === "close") await closeNotify(detail.item.id, note); if (action === "comment") await commentNotify(detail.item.id, note); setNote(""); setError(null); onRefresh(); } catch (e) { setError(errorText(e, "保存操作失败")); } finally { setBusy(null); } };
  const active = detail.item.state === "open" || detail.item.state === "claimed";
  const claimNeedsNote = detail.item.severity === "critical" || detail.item.severity === "high";
  const correctionIndex = detail.item.kind === "due" ? detail.actions.findIndex(action => action.action === "comment" && action.note?.startsWith("系统纠正：此前因到期日已过")) : -1;
  const isMisjudgment = (action: NotifyAction) => correctionIndex >= 0 && detail.actions.indexOf(action) < correctionIndex && action.action === "resolved" && action.note === "系统检测到触发事实已恢复";
  let shownMisjudgment = false;
  const timelineActions = detail.actions.filter(action => {
    if (!isMisjudgment(action)) return true;
    if (shownMisjudgment) return false;
    shownMisjudgment = true;
    return true;
  });
  return <div className="space-y-6 px-6 py-5"><section><h3 className="notification-drawer-heading">事件信息</h3><dl className="notification-detail-grid mt-3"><DetailRow label="发生时间" value={detail.item.occurred_at ?? "—"} /><DetailRow label="关联对象" value={detail.item.target ?? "—"} /><DetailRow label={active ? "当前处理人" : "历史认领人"} value={detail.item.claimed_by ?? (active ? "尚未认领" : "无")} /><DetailRow label="邮件状态" value={emailStatusLabel(detail.item.email_status)} /></dl><p className="mt-4 rounded-lg bg-slate-50 p-3 text-sm leading-6 text-slate-600">{detail.item.detail}</p></section>{active && <section><h3 className="notification-drawer-heading">处理操作</h3>{detail.can_manage && detail.item.state === "open" && claimNeedsNote && <p className="mt-2 text-xs text-amber-700">处理说明 <span className="font-semibold">*</span> 高等级事件认领时必填。</p>}<textarea value={note} onChange={event => setNote(event.target.value)} maxLength={1000} placeholder={claimNeedsNote && detail.item.state === "open" ? "请先填写处理说明（认领必填）" : detail.can_manage ? "认领、关闭或补充处理说明…" : "填写已知悉或补充说明…"} className="mt-3 min-h-24 w-full resize-y rounded-lg border border-slate-200 bg-white p-3 text-sm outline-none focus:ring-2 focus:ring-[var(--brand-ring)]" /><div className="mt-3 flex flex-wrap gap-2">{detail.can_manage && detail.item.state === "open" && <Button size="sm" disabled={busy !== null || (claimNeedsNote && !note.trim())} onClick={() => void run("claim")}>{busy === "claim" && <Loader2 className="animate-spin" data-icon="inline-start" />}认领事件{claimNeedsNote && "（需说明）"}</Button>}{detail.can_acknowledge && <Button size="sm" variant="outline" disabled={busy !== null} onClick={() => void run("ack")}>{busy === "ack" && <Loader2 className="animate-spin" data-icon="inline-start" />}确认已知悉</Button>}<Button size="sm" variant="outline" disabled={!note.trim() || busy !== null} onClick={() => void run("comment")}>{busy === "comment" && <Loader2 className="animate-spin" data-icon="inline-start" />}补充说明</Button>{detail.can_close && <Button size="sm" variant="outline" disabled={!note.trim() || busy !== null} onClick={() => void run("close")}>{busy === "close" && <Loader2 className="animate-spin" data-icon="inline-start" />}人工关闭</Button>}</div>{error && <p className="mt-2 text-xs text-rose-700">{error}</p>}</section>}<RecipientDeliveries recipients={detail.recipients} /><section><h3 className="notification-drawer-heading">事件时间线</h3><ol className="notification-timeline mt-3">{timelineActions.map((action, index) => <li key={`${action.at}-${index}`}><span className="notification-timeline-dot" /><div><div className="flex flex-wrap items-baseline gap-x-2"><span className="text-sm font-medium text-slate-700">{isMisjudgment(action) ? "历史误判" : ACTION_LABEL[action.action]}</span><span className="text-xs text-slate-400">{action.at}</span></div><p className="mt-0.5 text-xs text-slate-500">{action.actor}{isMisjudgment(action) ? " · 此前因到期日已过误标为恢复，已纠正" : action.note ? ` · ${action.note}` : ""}</p></div></li>)}</ol></section></div>;
}

function RecipientDeliveries({ recipients }: { recipients: NotifyDetail["recipients"] }) {
  return <section>
    <h3 className="notification-drawer-heading">收件人与投递</h3>
    <div className="mt-3 space-y-3">
      {recipients.map((recipient, recipientIndex) => <div key={`${recipient.name}-${recipient.role}-${recipientIndex}`} className="overflow-hidden rounded-xl border border-slate-200 bg-white">
        <div className="flex items-start gap-3 bg-slate-50/80 px-4 py-3">
          <span className="grid h-9 w-9 shrink-0 place-items-center rounded-full bg-[var(--brand-soft)] text-[var(--brand)]"><UserCheck className="h-4 w-4" /></span>
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2"><span className="text-sm font-semibold text-slate-800">{recipient.name}</span><span className="rounded-md bg-white px-2 py-0.5 text-[11px] text-slate-500">{recipient.role === "system_group" ? "系统管理组" : "VM 负责人"}</span>{recipient.role === "owner" && recipient.is_current_owner != null && <span className={cn("rounded-md px-2 py-0.5 text-[11px]", recipient.is_current_owner ? "bg-[var(--brand-soft)] text-[var(--brand)]" : "bg-[var(--muted)] text-[var(--muted-foreground)]")}>{recipient.is_current_owner ? "当前负责人" : "历史负责人"}</span>}</div>
            {recipient.email && <p className="mt-1 break-all text-xs text-slate-500">{recipient.email}</p>}
            <p className="mt-1.5 text-xs leading-5 text-slate-500">{recipient.read_at ? `已读 ${recipient.read_at}` : "未读"}{recipient.acknowledged_at ? ` · 已知悉 ${recipient.acknowledged_at}` : ""}</p>
          </div>
        </div>
        <div className="space-y-2 px-4 py-3">
          <div className="flex items-center justify-between gap-2"><span className="text-xs font-semibold text-slate-700">邮件记录</span><span className="text-[11px] text-slate-400">{recipient.email_deliveries.length} 条记录</span></div>
          {recipient.email_deliveries.length === 0 ? <p className="py-2 text-xs text-slate-400">暂无邮件投递记录</p> : <DeliveryHistory deliveries={recipient.email_deliveries} />}
        </div>
      </div>)}
    </div>
  </section>;
}

function DeliveryHistory({ deliveries }: { deliveries: NotifyEmailDelivery[] }) {
  const initial = deliveries.filter(d => d.purpose === "initial");
  const unknown = deliveries.filter(d => d.purpose === "reminder" && (d.remind_cycle == null || d.remind_sequence == null));
  const groups = new Map<number, NotifyEmailDelivery[]>();
  for (const d of deliveries) {
    if (d.purpose !== "reminder" || d.remind_cycle == null || d.remind_sequence == null) continue;
    const entries = groups.get(d.remind_cycle) ?? [];
    entries.push(d);
    groups.set(d.remind_cycle, entries);
  }
  return <>
    {initial.map((delivery, index) => <DeliveryRecord key={`initial-${index}`} delivery={delivery} />)}
    {Array.from(groups.entries()).sort(([a], [b]) => a - b).map(([cycle, entries]) => <ReminderCycle key={cycle} cycle={cycle} entries={entries} isLatestCycle={cycle === Math.max(...groups.keys())} />)}
    {unknown.map((delivery, index) => <DeliveryRecord key={`unknown-${index}`} delivery={delivery} />)}
  </>;
}

function ReminderCycle({ cycle, entries, isLatestCycle }: { cycle: number; entries: NotifyEmailDelivery[]; isLatestCycle: boolean }) {
  const ordered = [...entries].sort((a, b) => (a.remind_sequence ?? 0) - (b.remind_sequence ?? 0));
  const completed = new Set(ordered.map(d => d.remind_sequence));
  const latestSequence = Math.max(0, ...ordered.map(d => d.remind_sequence ?? 0));
  const latest = ordered[ordered.length - 1];
  return <div className="@container rounded-lg border border-slate-100 bg-slate-50/50 px-3 py-2.5">
    <div className="relative flex flex-wrap items-center gap-x-4 gap-y-2">
      <span className="flex shrink-0 items-center gap-2 text-xs font-medium text-slate-700"><Mail className="h-3.5 w-3.5 shrink-0 text-slate-400" />催办 · 第 {cycle + 1} 周期</span>
      <div className="order-last flex w-full justify-center @min-[400px]:absolute @min-[400px]:left-1/2 @min-[400px]:w-36 @min-[400px]:-translate-x-1/2">
      <div className="relative flex w-36 shrink-0 items-center justify-between" role="group" aria-label={`第 ${cycle + 1} 周期已有 ${completed.size} 次催办记录`}>
        <div className="absolute left-1.5 right-1.5 top-1/2 h-px -translate-y-1/2 bg-slate-200" />
        {Array.from({ length: 7 }, (_, index) => {
          const sequence = index + 1;
          const label = `第 ${sequence} 次${completed.has(sequence) ? "：该收件人已有催办记录" : "：该收件人无催办记录"}`;
          return <AppTooltip key={sequence} content={label}><button type="button" aria-label={label} className={cn("notification-reminder-dot relative z-10 h-3 w-3 shrink-0 rounded-full border-2 bg-white focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--brand)]", completed.has(sequence) ? "border-[var(--brand)] bg-[var(--brand)]" : "border-slate-300", isLatestCycle && sequence === latestSequence && "notification-reminder-dot-current")} /></AppTooltip>;
        })}
      </div>
      </div>
      <span className={cn("ml-auto shrink-0 rounded-full px-2 py-0.5 text-[11px]", latest.status === "sent" ? "bg-emerald-50 text-emerald-700" : latest.status === "failed" || latest.status === "blocked" ? "bg-rose-50 text-rose-700" : latest.status === "skipped" ? "bg-slate-100 text-slate-500" : "bg-amber-50 text-amber-700")}>{deliveryStatusLabel(latest.status)}</span>
    </div>
    <div className="mt-1.5 pl-5 text-[11px] leading-5 text-slate-500">催办时间 {latest.created_at ?? "—"}</div>
    {latest.error && latest.status !== "skipped" && <p className="mt-1.5 break-words pl-5 text-xs leading-5 text-rose-600">{latest.error}</p>}
  </div>;
}

function DeliveryRecord({ delivery }: { delivery: NotifyEmailDelivery }) {
  const tone = delivery.status === "sent" ? "bg-emerald-50 text-emerald-700" : delivery.status === "queued" || delivery.status === "sending" ? "bg-amber-50 text-amber-700" : delivery.status === "failed" || delivery.status === "blocked" ? "bg-rose-50 text-rose-700" : "bg-slate-100 text-slate-500";
  const showError = delivery.error && delivery.status !== "skipped";
  return <div className="rounded-lg border border-slate-100 bg-slate-50/50 px-3 py-2.5">
    <div className="flex flex-wrap items-center gap-2"><Mail className="h-3.5 w-3.5 shrink-0 text-slate-400" /><span className="text-xs font-medium text-slate-700">{deliveryPurposeLabel(delivery.purpose)}</span><span className={cn("ml-auto rounded-full px-2 py-0.5 text-[11px] font-medium", tone)}>{deliveryStatusLabel(delivery.status)}</span></div>
    <div className="mt-1.5 flex flex-wrap gap-x-4 gap-y-1 pl-5 text-[11px] leading-5 text-slate-500"><span>{delivery.sent_at ? "投递时间" : "记录时间"} {delivery.sent_at ?? delivery.created_at ?? "—"}</span>{delivery.status !== "skipped" && <span>尝试 {delivery.attempts} 次</span>}</div>
    {showError && <p className="mt-1.5 break-words pl-5 text-xs leading-5 text-rose-600">{delivery.error}</p>}
  </div>;
}

function DetailRow({ label, value }: { label: string; value: string }) { return <div><dt>{label}</dt><dd>{value}</dd></div>; }

function NotificationsSkeleton() { return <div data-ui-surface="notifications" className="notification-center space-y-4"><Card className="relative overflow-hidden border-slate-200"><Sweep /><CardContent className="flex flex-col gap-5 p-5 lg:flex-row lg:items-center lg:justify-between"><div className="flex min-w-0 items-start gap-3"><Bone className="h-10 w-10 rounded-lg" /><div className="min-w-0 pt-1"><Bone className="h-3.5 w-24" /><Bone className="mt-2 h-3 w-52" /></div></div><div className="notification-metrics flex shrink-0 items-center gap-5 pl-[52px] lg:pl-0">{[0, 1, 2].map(i => <div key={i} className="notification-summary-metric text-right"><Bone className="ml-auto h-9 w-12" /><Bone className="mt-1 ml-auto h-4 w-14" /></div>)}</div></CardContent></Card><div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_260px]"><section className="min-w-0 space-y-3"><div className="inline-flex rounded-lg bg-slate-100 p-1"><Bone className="h-7 w-[26rem]" /></div><div className="space-y-2.5">{[0, 1, 2, 3].map(i => <Card key={i} className="relative overflow-hidden border-slate-200"><Sweep /><CardContent className="flex items-start gap-3 p-4"><Bone className="mt-0.5 h-9 w-9 rounded-lg" /><div className="flex-1"><Bone className="h-3.5 w-56" /><Bone className="mt-2 h-3 w-full" /><Bone className="mt-2 h-3 w-2/3" /></div></CardContent></Card>)}</div></section><aside className="space-y-3">{[0, 1].map(i => <Card key={i} className="relative overflow-hidden border-slate-200"><Sweep /><CardContent className="p-4"><Bone className="h-4 w-20" /><div className="mt-3 space-y-2">{[0, 1, 2].map(j => <Bone key={j} className="h-11 w-full rounded-lg" />)}</div></CardContent></Card>)}</aside></div></div>; }
