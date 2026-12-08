import { useEffect, useMemo, useRef, useState } from "react";
import { useImeSafeInput, useRouteQuery } from "@/lib/route-state";
import { positiveInteger } from "@/lib/routes";
import { createPortal } from "react-dom";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { exportLog, fetchEvents, type AuditEvent, type AuditEvents } from "@/lib/audit";
import { fetchPveTasks, type PveTaskPage } from "@/lib/pvetasks";
import { ApiError, downloadBlob } from "@/lib/client";
import { cn } from "@/lib/utils";
import { ArrowRight, BarChart3, Box, CalendarDays, CheckCircle2, ChevronDown, ChevronLeft, ChevronRight, ChevronUp, Clock3, Database, Download, ExternalLink, FileText, LoaderCircle, Monitor, Network, RefreshCw, Search, Server, Settings, Settings2, Tag, UserRound, X, XCircle } from "lucide-react";
import "./audit-redesign.css";

type Category = "all" | "access" | "operation" | "asset" | "system" | "pve";
const categories: { id: Category; label: string; icon: typeof FileText }[] = [
  { id: "all", label: "全部事件", icon: FileText },
  { id: "access", label: "访问记录", icon: UserRound },
  { id: "operation", label: "用户操作", icon: Settings },
  { id: "asset", label: "资产变更", icon: Monitor },
  { id: "system", label: "系统事件", icon: Box },
  { id: "pve", label: "PVE 操作记录", icon: Database },
];

function categoryOf(event: AuditEvent): Exclude<Category, "all" | "pve"> {
  if (event.category) return event.category;
  if (event.type === "密码访问") return "access";
  if (event.type === "任务运行" || event.type === "邮件投递") return "system";
  return "asset";
}
function categoryLabel(event: AuditEvent) {
  const id = categoryOf(event);
  return event.category_label ?? categories.find((item) => item.id === id)?.label ?? "资产变更";
}
function eventName(event: AuditEvent) {
  if (event.event_name) return event.event_name;
  if (event.type === "任务运行") return event.field || "平台任务";
  if (event.type === "密码访问") return event.action || event.field || "敏感资源访问";
  return event.field ? `${event.field}变化` : "资产信息变更";
}
function eventSummary(event: AuditEvent) {
  if (event.summary) return event.summary;
  const oldValue = event.from || "未设置";
  const newValue = event.to || "已清空";
  return event.type === "密码访问" ? newValue : `${oldValue} → ${newValue}`;
}
function targetOf(event: AuditEvent) {
  if (event.target?.title) return event.target.node ? `${event.target.title} / ${event.target.node}` : event.target.title;
  if (event.name && event.name !== "-") return event.node && event.node !== "-" ? `${event.name} / ${event.node}` : event.name;
  return event.task?.job_key || (categoryOf(event) === "system" ? "平台任务" : "平台级事件");
}
function resultOf(event: AuditEvent) {
  if (event.result_label) return event.result_label;
  if (event.task?.error) return "失败";
  return categoryOf(event) === "asset" ? "已记录" : "成功";
}

function CategoryTag({ event }: { event: AuditEvent }) {
  const id = categoryOf(event);
  const Icon = categories.find((item) => item.id === id)?.icon ?? Box;
  return <Badge variant="outline" className={cn("audit-category-tag", `audit-category-${id}`)}><Icon />{categoryLabel(event)}</Badge>;
}
function ResultTag({ value }: { value: string }) {
  const failed = value === "失败";
  const running = value === "执行中";
  const Icon = failed ? XCircle : running ? Clock3 : CheckCircle2;
  return <span className={cn("audit-result", failed ? "audit-result-failed" : running ? "audit-result-running" : "audit-result-ok")}><Icon />{value}</span>;
}

function Overview({ events, active, onSelect, days }: { events: AuditEvents | null; active: Category; onSelect: (id: Category) => void; days: string }) {
  const allItems = events?.items ?? [];
  const totals = useMemo(() => {
    if (events?.stats) return { all: events.stats.total, ...Object.fromEntries(events.stats.categories.map((item) => [item.key, item.count])) } as Record<string, number>;
    const types = events?.kpi.types ?? {};
    // 统计必须取接口的全量 KPI，不能用当前列表页的 100 条记录做分母。
    // 新接口直接给 category 时会自然覆盖这里的兼容映射。
    const result: Record<string, number> = {
      all: events?.kpi.total ?? 0,
      access: types["密码访问"] ?? 0,
      operation: 0,
      asset: (types["采集变更"] ?? 0) + (types["人工登记"] ?? 0) + (types["状态跃迁"] ?? 0),
      system: (types["任务运行"] ?? 0) + (types["邮件投递"] ?? 0),
    };
    if (!Object.keys(types).length) allItems.forEach((event) => { result[categoryOf(event)] += 1; });
    return result;
  }, [events, allItems]);
  const cards = categories.slice(0, 5);
  return <section className="audit-overview">
    <div className="audit-overview-heading">
      <span className="audit-heading-icon"><BarChart3 /></span>
      <h2>事件概览</h2>
      <span>{days === "all" ? "全部时间" : days === "1" ? "最近 24 小时" : `最近 ${days} 天`}</span>
    </div>
    <div className="audit-metrics">
      {cards.map((card) => {
        const Icon = card.icon;
        return <button key={card.id} type="button" onClick={() => onSelect(card.id)} aria-pressed={active === card.id} className="audit-metric">
          <span className="audit-metric-copy"><strong>{events ? totals[card.id].toLocaleString() : "—"}</strong><span>{card.label}</span></span>
          <span className={cn("audit-metric-icon", `audit-metric-${card.id}`)}><Icon /></span>
        </button>;
      })}
    </div>
  </section>;
}

type ChangeTone = "positive" | "warning" | "negative" | "neutral" | "info";

const changeTones: Record<string, Record<string, ChangeTone>> = {
  资产状态: { 在用: "positive", 停用: "warning", 待补录: "warning", 待回收: "warning", 已回收: "neutral" },
  电源状态: { 运行中: "positive", 已关机: "neutral" },
  台账记录: { 手动录入: "positive", 已删除: "negative" },
  数据源未再发现: { 本次同步未见: "warning" },
  数据源重新出现: { 本次同步可见: "positive" },
  回收处置: { 已处置: "neutral" },
};

function changeTone(field: string, value: string): ChangeTone {
  if (changeTones[field]) return changeTones[field][value] ?? "neutral";
  return "info";
}

function DetailDrawer({ event: selectedEvent, onClose }: { event: AuditEvent | null; onClose: () => void }) {
  const [retainedEvent, setRetainedEvent] = useState<AuditEvent | null>(selectedEvent);
  const panelRef = useRef<HTMLElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const isOpen = Boolean(selectedEvent);
  const event = selectedEvent ?? retainedEvent;
  useEffect(() => {
    if (selectedEvent) {
      setRetainedEvent(selectedEvent);
      return;
    }
    const timer = window.setTimeout(() => setRetainedEvent(null), window.matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 220);
    return () => window.clearTimeout(timer);
  }, [selectedEvent]);
  useEffect(() => {
    if (!isOpen) return;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const panel = panelRef.current;
    closeRef.current?.focus({ preventScroll: true });
    return () => {
      if (opener?.isConnected && panel?.contains(document.activeElement)) opener.focus({ preventScroll: true });
    };
  }, [isOpen]);
  useEffect(() => {
    if (!selectedEvent) return;
    const close = (key: KeyboardEvent) => { if (key.key === "Escape") onClose(); };
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [selectedEvent, onClose]);
  if (!event) return null;
  const category = categoryOf(event);
  const details = [
    ["发生时间", event.time], ["事件类型", event.type], [category === "asset" ? "关联资产" : "关联对象", event.target?.title || targetOf(event)],
    ["所属节点", event.node && event.node !== "-" ? event.node : null], ["操作者", event.operator || "unknown"],
    ["操作来源", event.source_label ?? "未知"], ["执行结果", resultOf(event)],
  ].filter(([, value]) => Boolean(value));
  const task = event.task;
  return createPortal(<aside ref={panelRef} className={cn("audit-detail", !isOpen && "is-closing")} aria-label="事件详情" aria-hidden={!isOpen} inert={!isOpen}>
    <div className="audit-detail-header"><span className="audit-detail-heading"><span className="audit-heading-icon"><FileText /></span><h2>事件详情</h2></span><Button ref={closeRef} variant="ghost" size="icon" onClick={onClose} aria-label="关闭详情"><X /></Button></div>
    <div key={event.id} className="audit-detail-body">
      <CategoryTag event={event} />
      <h3 className="audit-detail-title">{eventName(event)}</h3>
      <p className="audit-event-id">事件 ID：{event.id}</p>
      <Section title="基本信息"><InfoRows rows={details} /></Section>
      {category === "asset" && <Section title="变更详情"><div className="audit-change"><h5>{event.field || "变更内容"}</h5><div className="audit-change-values"><span>{event.from || "未设置"}</span><ArrowRight /><span className={`audit-change-value--${changeTone(event.field || "", event.to || "")}`}>{event.to || "已清空"}</span></div></div></Section>}
      {category === "access" && <Section title="访问信息"><InfoRows rows={[["来源 IP", event.operator_ip], ["访问动作", event.action || event.field], ["访问结果", resultOf(event)]].filter(([, v]) => Boolean(v))} /></Section>}
      {category === "system" && task && <Section title="任务详情"><InfoRows rows={[["任务名称", task.job_key], ["任务 ID", task.run_id], ["开始时间", task.started_at], ["结束时间", task.finished_at], ["处理数量", task.rows_written === null || task.rows_written === undefined ? null : `${task.rows_written} 条`], ["错误信息", task.error]].filter(([, v]) => Boolean(v))} /></Section>}
      <Section title="操作来源"><InfoRows rows={[["来源 IP", event.operator_ip], ["客户端", event.client], ["操作者角色", event.role], ["事件来源", "AssetRealm"]].filter(([, v]) => Boolean(v))} /></Section>
    </div>
  </aside>, document.body);
}
function Section({ title, children }: { title: string; children: React.ReactNode }) { return <section className="audit-detail-section"><h4>{title}</h4>{children}</section>; }
const detailIcons: Record<string, typeof FileText> = { "发生时间": CalendarDays, "事件类型": Tag, "关联资产": Box, "关联对象": Box, "所属节点": Server, "操作者": UserRound, "操作来源": Settings2, "执行结果": CheckCircle2, "来源 IP": Network, "开始时间": Clock3, "结束时间": Clock3 };
function InfoRows({ rows }: { rows: (string | null | undefined)[][] }) { return <dl className="audit-info-rows">{rows.map(([label, value]) => { const Icon = detailIcons[label!] ?? FileText; return <div key={label!}><dt><Icon />{label}</dt><dd>{label === "执行结果" ? <ResultTag value={value || "未知"} /> : value}</dd></div>; })}</dl>; }

function FilterSelect({ value, onChange, label, options }: { value: string; onChange: (value: string) => void; label: string; options: { value: string; label: string }[] }) {
  return <Select value={value} onValueChange={onChange}><SelectTrigger aria-label={label}><SelectValue /></SelectTrigger><SelectContent>{options.map((option) => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent></Select>;
}

function PlatformAudit() {
  const [data, setData] = useState<AuditEvents | null>(null);
  const { params, update: updateRoute } = useRouteQuery();
  const category: Category = ["access", "operation", "asset", "system", "pve"].includes(params.get("category") ?? "") ? params.get("category") as Category : "all";
  const setCategory = (value: Category) => updateRoute({ category: value === "all" ? null : value, page: null }, false);
  const query = params.get("q") ?? "";
  const setQuery = (value: string) => updateRoute({ q: value, page: null });
  const imeSearch = useImeSafeInput(query, setQuery);
  const [search, setSearch] = useState(query);
  const type = params.get("type") || "all";
  const operator = params.get("operator") || "all";
  const result = ["成功", "失败", "已记录"].includes(params.get("result") ?? "") ? params.get("result")! : "all";
  const setType = (value: string) => updateRoute({ type: value === "all" ? null : value, page: null });
  const setOperator = (value: string) => updateRoute({ operator: value === "all" ? null : value, page: null });
  const setResult = (value: string) => updateRoute({ result: value === "all" ? null : value, page: null });
  const [advanced, setAdvanced] = useState(false);
  const page = positiveInteger(params.get("page"));
  const setPage = (value: number) => updateRoute({ page: value === 1 ? null : String(value) }, false);
  const pageSize = [20, 50, 100].includes(Number(params.get("pageSize"))) ? Number(params.get("pageSize")) : 20;
  const setPageSize = (value: number) => updateRoute({ pageSize: value === 20 ? null : String(value), page: null });
  const days = ["1", "7", "30", "all"].includes(params.get("days") ?? "") ? params.get("days")! : "30";
  const setDays = (value: string) => updateRoute({ days: value === "30" ? null : value, page: null });
  const applied = useMemo(() => ({ kind: params.get("kind") || "all", target: params.get("target") ?? "", source: params.get("source") || "all", ip: params.get("ip") ?? "" }), [params.get("kind"), params.get("target"), params.get("source"), params.get("ip")]);
  const [advancedDraft, setAdvancedDraft] = useState(applied);
  const setApplied = (value: typeof applied) => updateRoute({ kind: value.kind === "all" ? null : value.kind, target: value.target, source: value.source === "all" ? null : value.source, ip: value.ip, page: null });
  const [selected, setSelected] = useState<AuditEvent | null>(null);
  const [error, setError] = useState("");
  const [exporting, setExporting] = useState(false);
  const [loading, setLoading] = useState(true);
  const [retry, setRetry] = useState(0);
  const [feedback, setFeedback] = useState("");

  useEffect(() => { const timer = window.setTimeout(() => setSearch(query.trim()), 260); return () => window.clearTimeout(timer); }, [query]);
  useEffect(() => {
    if (category === "pve") return;
    let alive = true;
    setLoading(true);
    setError("");
    const resultKey: Record<string, string> = { "成功": "ok", "失败": "failed", "已记录": "recorded" };
    fetchEvents({
      q: search || applied.target || undefined,
      categories: category === "all" ? undefined : [category],
      types: type === "all" ? undefined : [type],
      operator: operator === "all" ? undefined : operator,
      source: applied.source === "all" ? undefined : applied.source,
      result: resultKey[result],
      target_kind: ["vm", "job", "platform"].includes(applied.kind) ? applied.kind : undefined,
      limit: pageSize, offset: (page - 1) * pageSize,
      ...(days === "all" ? {} : { from: new Date(Date.now() - Number(days) * 86400000).toLocaleString("sv-SE").replace("T", " ") }),
    }).then((response) => { if (alive) { setData(response); setError(""); } })
      .catch((e) => { if (alive) { setData(null); setError(e instanceof ApiError ? e.message : "审计记录加载失败"); } })
      .finally(() => { if (alive) setLoading(false); });
    return () => { alive = false; };
  }, [search, operator, days, category, type, result, applied, page, pageSize, retry]);
  const selectCategory = (id: Category) => { setCategory(id); setPage(1); setType("all"); setSelected(null); };
  const pageItems = data?.items ?? [];
  const total = data?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const types = useMemo(() => {
    const options = data?.facets.types_by_category;
    if (options && category !== "all") return (options[category] ?? []).map((item) => item.type);
    return data?.facets.types ?? [];
  }, [data, category]);

  const exportLogs = async () => {
    const kpi = data?.kpi;
    if (!kpi?.first_at || !kpi.last_at) return;
    setExporting(true);
    setFeedback("");
    try {
      const selectedTypes = type === "all" ? (category === "all" ? undefined : types) : [type];
      const from = days === "all" ? kpi.first_at : new Date(Date.now() - Number(days) * 86400000).toLocaleString("sv-SE");
      const params = new URLSearchParams(exportLog({ from, to: kpi.last_at, types: selectedTypes }));
      if (category !== "all") params.set("categories", category);
      if (operator !== "all") params.set("operator", operator);
      if (search || applied.target) params.set("q", search || applied.target);
      if (applied.source !== "all") params.set("source", applied.source);
      const resultKey: Record<string, string> = { "成功": "ok", "失败": "failed", "已记录": "recorded" };
      if (resultKey[result]) params.set("result", resultKey[result]);
      if (["vm", "job", "platform"].includes(applied.kind)) params.set("target_kind", applied.kind);
      await downloadBlob(`/audit/export?${params}`, "assetrealm_审计日志.log");
      setFeedback("日志已导出");
    } catch (reason) {
      setFeedback(reason instanceof ApiError ? reason.message : "导出日志失败，请重试");
    } finally {
      setExporting(false);
    }
  };
  const reset = () => { setQuery(""); setType("all"); setOperator("all"); setResult("all"); setDays("30"); const empty = { kind: "all", target: "", source: "all", ip: "" }; setAdvancedDraft(empty); setApplied(empty); setPage(1); };
  const pageNumbers = [...new Set([1, page - 1, page, page + 1, totalPages])].filter((n) => n > 0 && n <= totalPages).sort((a, b) => a - b);
  const showPlatform = category !== "pve";
  if (!showPlatform) return <PveAudit onBack={() => setCategory("all")} />;

  return <div className={cn("audit-page", selected && "audit-page-with-detail")}>
    <Overview events={data} active={category} onSelect={selectCategory} days={days} />
    <nav className="audit-tabs" aria-label="事件分类">
      {categories.map(({ id, label }) => <button key={id} type="button" aria-pressed={category === id} onClick={() => selectCategory(id)} className={cn("audit-tab", category === id && "is-active")}>{label}{id === "pve" && <ExternalLink />}</button>)}
    </nav>
    <section className="audit-filter-panel" aria-label="审计筛选">
      <div className="audit-toolbar">
        <div className="audit-search"><Search /><Input aria-label="搜索审计事件" {...imeSearch} placeholder="搜索事件、资产、IP、操作者..." /></div>
        <FilterSelect label="事件类型" value={type} onChange={setType} options={[{ value: "all", label: "全部事件类型" }, ...types.map((item) => ({value: item, label: item}))]} />
        <FilterSelect label="操作者" value={operator} onChange={setOperator} options={[{ value: "all", label: "全部操作者" }, ...(data?.facets.operators ?? []).map((item) => ({value: item, label: item}))]} />
        <FilterSelect label="时间范围" value={days} onChange={setDays} options={[{value: "30", label: "最近 30 天"}, {value: "7", label: "最近 7 天"}, {value: "1", label: "最近 24 小时"}, {value: "all", label: "不限时间"}]} />
        <FilterSelect label="执行结果" value={result} onChange={setResult} options={[{value: "all", label: "全部结果"}, {value: "成功", label: "成功"}, {value: "失败", label: "失败"}, {value: "已记录", label: "已记录"}]} />
        <div className="audit-toolbar-actions">
          <Button variant="ghost" size="sm" aria-expanded={advanced} onClick={() => setAdvanced(!advanced)}>高级筛选{advanced ? <ChevronUp /> : <ChevronDown />}</Button>
          <Button variant="ghost" size="sm" onClick={reset}><RefreshCw />重置</Button>
          <Button size="sm" className="audit-primary" disabled={exporting || !data?.kpi.first_at || !data?.kpi.last_at} onClick={exportLogs}>{exporting ? <LoaderCircle className="audit-spinner" /> : <Download />}{exporting ? "导出中…" : "导出日志"}</Button>
        </div>
      </div>
      {advanced && <div className="audit-advanced">
        <button type="button" className="audit-advanced-heading" onClick={() => setAdvanced(false)}>高级筛选 <ChevronUp /></button>
        <div className="audit-advanced-fields">
          <label><span>关联对象类型：</span><FilterSelect label="关联对象类型" value={advancedDraft.kind} onChange={(kind) => setAdvancedDraft({...advancedDraft, kind})} options={[{value:"all",label:"全部"},{value:"vm",label:"虚拟机"},{value:"node",label:"节点"},{value:"user",label:"用户"},{value:"job",label:"平台任务"}]} /></label>
          <label><span>关联对象：</span><Input placeholder="请输入资产名称" value={advancedDraft.target} onChange={(e) => setAdvancedDraft({...advancedDraft, target: e.target.value})} /></label>
          <label><span>操作来源：</span><FilterSelect label="操作来源" value={advancedDraft.source} onChange={(source) => setAdvancedDraft({...advancedDraft, source})} options={[{value:"all",label:"全部"},{value:"manual",label:"人工操作"},{value:"collect",label:"自动采集"},{value:"schedule",label:"定时任务"}]} /></label>
          <label><span>操作者 IP：</span><Input placeholder="请输入 IP 地址" value={advancedDraft.ip} onChange={(e) => setAdvancedDraft({...advancedDraft, ip: e.target.value})} /></label>
          <Button size="sm" className="audit-primary" onClick={() => setApplied(advancedDraft)}>确定</Button>
          <Button variant="ghost" size="sm" onClick={() => { const empty = {kind:"all",target:"",source:"all",ip:""}; setAdvancedDraft(empty); setApplied(empty); }}>清空</Button>
        </div>
      </div>}
      {feedback && <p className="audit-feedback" role="status">{feedback}</p>}
    </section>
    <section className="audit-table-panel" aria-label="审计事件列表" aria-busy={loading}>
      {loading && <div className="audit-loading" role="status"><LoaderCircle />正在加载事件…</div>}
      <Table className="audit-table">
        <colgroup><col style={{width:"17%"}}/><col style={{width:"24%"}}/><col style={{width:"12%"}}/><col style={{width:"16%"}}/><col style={{width:"12%"}}/><col style={{width:"9%"}}/><col style={{width:"10%"}}/></colgroup>
        <TableHeader><TableRow>{["时间", "事件", "分类", "关联对象", "操作者", "结果", "操作"].map((title) => <TableHead key={title}>{title}</TableHead>)}</TableRow></TableHeader>
        <TableBody>
          {pageItems.map((event) => <TableRow key={event.id} tabIndex={loading ? -1 : 0} aria-selected={selected?.id === event.id} onClick={() => setSelected(event)} onKeyDown={(key) => { if (key.key === "Enter" || key.key === " ") { key.preventDefault(); setSelected(event); } }} className={cn("audit-event-row", selected?.id === event.id && "is-selected")}>
            <TableCell className="audit-time">{event.time}</TableCell>
            <TableCell><p className="audit-event-name" title={eventName(event)}>{eventName(event)}</p><p className="audit-event-summary" title={eventSummary(event)}>{eventSummary(event)}</p></TableCell>
            <TableCell><CategoryTag event={event} /></TableCell>
            <TableCell><span className="audit-cell-truncate" title={targetOf(event)}>{targetOf(event)}</span></TableCell>
            <TableCell><span className="audit-cell-truncate">{event.operator || "unknown"}</span></TableCell>
            <TableCell><ResultTag value={resultOf(event)} /></TableCell>
            <TableCell><button type="button" disabled={loading} className="audit-detail-link" onClick={(e) => { e.stopPropagation(); setSelected(event); }} aria-label={`查看详情：${eventName(event)}`}>查看详情</button></TableCell>
          </TableRow>)}
          {!loading && !error && !pageItems.length && <TableRow><TableCell colSpan={7} className="audit-empty">暂无审计记录<span>当前时间范围或筛选条件下没有找到相关事件。</span><Button variant="ghost" onClick={reset}>重置筛选</Button></TableCell></TableRow>}
          {error && <TableRow><TableCell colSpan={7} className="audit-empty">{error}<span>请检查连接后重试。</span><Button variant="outline" onClick={() => setRetry((value) => value + 1)}>重新加载</Button></TableCell></TableRow>}
        </TableBody>
      </Table>
    </section>
    <footer className="audit-pagination">
      <span>共 <strong>{total.toLocaleString()}</strong> 条记录 · 第 {page} / {totalPages} 页</span>
      <div className="audit-pagination-controls">
        <FilterSelect label="每页条数" value={String(pageSize)} onChange={(value) => setPageSize(Number(value))} options={[20,50,100].map((value) => ({value: String(value),label: `每页 ${value} 条`}))} />
        <Button variant="outline" size="icon" aria-label="上一页" disabled={loading || page <= 1} onClick={() => setPage(page - 1)}><ChevronLeft /></Button>
        {pageNumbers.map((number, index) => <span key={number} className="audit-page-number">{index > 0 && number > pageNumbers[index - 1] + 1 && <span className="audit-page-ellipsis">…</span>}<Button variant="outline" size="icon" disabled={loading} aria-label={`第 ${number} 页`} aria-current={page === number ? "page" : undefined} className={cn(page === number && "is-active")} onClick={() => setPage(number)}>{number}</Button></span>)}
        <Button variant="outline" size="icon" aria-label="下一页" disabled={loading || page >= totalPages} onClick={() => setPage(page + 1)}><ChevronRight /></Button>
      </div>
    </footer>
    <DetailDrawer event={selected} onClose={() => setSelected(null)} />
  </div>;
}

function PveAudit({ onBack }: { onBack: () => void }) {
  const [tasks, setTasks] = useState<PveTaskPage | null>(null); const [loading, setLoading] = useState(true); const [error, setError] = useState(""); const [query, setQuery] = useState("");
  const reload = () => { setLoading(true); fetchPveTasks({ q: query || undefined, limit: 100, refresh: true }).then((response) => { setTasks(response); setError(""); }).catch((e) => setError(e instanceof ApiError ? e.message : "PVE 数据源异常")).finally(() => setLoading(false)); };
  useEffect(() => { reload(); }, []); // eslint-disable-line react-hooks/exhaustive-deps
  return <div className="audit-pve space-y-4 pb-6"><div className="flex items-center justify-between"><div><div className="flex items-center gap-2"><h2 className="text-lg font-semibold text-slate-900">PVE 操作记录</h2><Badge variant="outline" className="border-sky-200 bg-sky-50 text-sky-700">外部数据源 · 即时拉取</Badge></div><p className="mt-1 text-sm text-slate-500">查看 PVE 平台中的操作历史，数据由 PVE API 即时获取。</p></div><Button variant="outline" size="sm" onClick={onBack}>返回平台审计</Button></div><Card className="border-slate-200"><CardContent className="flex flex-wrap gap-2 p-3"><div className="relative min-w-60 flex-1"><Search className="absolute left-3 top-1/2 size-4 -translate-y-1/2 text-slate-400" /><Input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索操作、对象、节点、PVE 用户" className="h-9 pl-9" /></div><Button variant="outline" size="sm" className="h-9"><Clock3 className="mr-1.5 size-3.5" />最近 30 天</Button><Button size="sm" onClick={reload} disabled={loading} className="audit-primary h-9"><RefreshCw className={cn("mr-1.5 size-3.5", loading && "animate-spin")} />刷新</Button></CardContent></Card><Card className="overflow-hidden border-slate-200"><CardContent className="p-0"><Table><TableHeader><TableRow className="bg-slate-50"><TableHead>时间</TableHead><TableHead>操作</TableHead><TableHead>对象</TableHead><TableHead>节点</TableHead><TableHead>操作者</TableHead><TableHead>任务状态</TableHead></TableRow></TableHeader><TableBody>{loading && <TableRow><TableCell colSpan={6} className="py-8 text-center text-muted-foreground"><span role="status">正在加载 PVE 操作记录…</span></TableCell></TableRow>}{(tasks?.rows ?? []).map((row) => <TableRow key={`${row.source_host_id}-${row.upid}`}><TableCell className="font-mono text-xs text-slate-600">{row.started_at || "未知"}</TableCell><TableCell>{row.type_label || "PVE 操作"}</TableCell><TableCell>{row.vm_name || (row.vmid ? `VMID ${row.vmid}` : "节点级操作")}</TableCell><TableCell>{row.node || "平台级"}</TableCell><TableCell>{row.pve_user || "unknown"}</TableCell><TableCell><ResultTag value={row.state === "failed" ? "失败" : row.state === "running" ? "执行中" : "成功"} /></TableCell></TableRow>)}{!loading && !tasks?.rows.length && <TableRow><TableCell colSpan={6} className="py-14 text-center text-sm text-slate-500">{error || "当前时间范围内没有 PVE 操作记录"}</TableCell></TableRow>}</TableBody></Table></CardContent></Card>{tasks && <p className="text-xs text-slate-500">最近获取：{tasks.collected_at} · 共 {tasks.total} 条记录</p>}</div>;
}

export default function AuditRedesign() { return <PlatformAudit />; }
