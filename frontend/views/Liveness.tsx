import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  Activity,
  ChevronLeft,
  ChevronRight,
  CircleAlert,
  CircleCheck,
  Clock3,
  History,
  Info,
  KeyRound,
  RefreshCw,
  Search,
  Server,
  ShieldCheck,
  X,
} from "lucide-react";
import { AppSelect } from "@/components/app-select";
import { AppTooltip } from "@/components/app-tooltip";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { InputGroup, InputGroupAddon, InputGroupInput } from "@/components/ui/input-group";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { EmptyState, LivenessChip, StatusDot } from "@/components/bits";
import { Bone, Sweep, TableSkeleton } from "@/components/skeleton";
import { useRouteTab } from "@/lib/route-state";
import { livenessKeyStyle, powerLabel } from "@/lib/status";
import { cn } from "@/lib/utils";
import {
  fetchHistory,
  fetchLiveness,
  type HistoryPage,
  type HistoryRow,
  type LivenessKey,
  type LivenessPage,
  type LivenessRow,
} from "@/lib/liveness";
import "./liveness.css";

const LIVENESS_ORDER = [
  "login_ok",
  "auth_failed",
  "unreachable",
  "auth_timeout",
  "key_changed",
  "powered_off",
  "unprobed",
] as const;

const LIVENESS_LABELS: Record<(typeof LIVENESS_ORDER)[number], string> = {
  login_ok: "探测正常",
  auth_failed: "凭据失效",
  unreachable: "连通异常",
  auth_timeout: "认证超时",
  key_changed: "密钥变更",
  powered_off: "已关机",
  unprobed: "未探测",
};

const LIVENESS_HINTS: Partial<Record<LivenessKey, string>> = {
  auth_failed: "Root 口令校验未通过，需要核对账号凭据。",
  unreachable: "网络连通异常，需要检查节点连通性与访问链路。",
  auth_timeout: "SSH 已建立连接，但在认证时限内未完成认证。",
  key_changed: "服务端主机密钥与上次记录不一致，需要人工核对。",
};

const HISTORY_STATUS = [
  { value: "", label: "全部结论" },
  { value: "up", label: "探测正常" },
  { value: "unreachable", label: "连通异常" },
  { value: "powered_off", label: "已关机" },
];

const PREVIOUS_STATUS: Record<string, string> = {
  ok: "探测正常",
  wrong: "凭据失效",
  conn_fail: "连通异常",
  unreachable: "连通异常",
  powered_off: "已关机",
};

let lvCache: { page: LivenessPage; hist: HistoryPage } | null = null;

function dash(value: string | number | null | undefined) {
  return value === null || value === undefined || value === "" ? "—" : value;
}

function percent(part: number, total: number) {
  return total > 0 ? Math.round((part / total) * 100) : 0;
}

function Metric({
  icon,
  title,
  value,
  foot,
  tone,
}: {
  icon: ReactNode;
  title: string;
  value: string | number;
  foot: string;
  tone: "brand" | "good" | "warning" | "muted";
}) {
  return (
    <div className={cn("lv-metric", `lv-tone-${tone}`)}>
      <div className="lv-metric-label"><span className="lv-metric-icon">{icon}</span>{title}</div>
      <strong className="lv-metric-value">{value}</strong>
      <span className="lv-metric-foot">{foot}</span>
    </div>
  );
}

function OverviewSkeleton() {
  return (
    <Card className="lv-overview lv-skeleton-card">
      <div className="lv-overview-head">
        <div className="flex items-center gap-3"><Bone className="h-9 w-9 rounded-full" /><div><Bone className="h-4 w-24" /><Bone className="mt-2 h-3 w-56" /></div></div>
        <Bone className="h-8 w-40 rounded-md" />
      </div>
      <div className="lv-metrics">
        {Array.from({ length: 4 }, (_, index) => (
          <div className="lv-metric" key={index}><Bone className="h-3 w-20" /><Bone className="mt-4 h-7 w-16" /><Bone className="mt-3 h-3 w-28" /></div>
        ))}
      </div>
      <Sweep />
    </Card>
  );
}

function HistoryStatus({ status }: { status: string }) {
  const item = HISTORY_STATUS.find(option => option.value === status);
  if (!item) return <span className="text-slate-500">{status}</span>;
  const key = status === "up" ? "login_ok" : status === "unreachable" ? "unreachable" : "powered_off";
  return (
    <span className={cn("inline-flex rounded-full border px-2.5 py-0.5 text-[10px] font-medium", livenessKeyStyle[key].badge)}>
      {item.label}
    </span>
  );
}

function PreviousStatus({ row }: { row: HistoryRow }) {
  if (row.prev_check === "unchecked" || row.baseline) return <span className="text-slate-400">首次建立基线</span>;
  return <span className="text-slate-600">{PREVIOUS_STATUS[row.prev_check ?? ""] ?? dash(row.prev_check)}</span>;
}

export default function Liveness() {
  const [tab, setTab] = useRouteTab("liveness");
  const [page, setPage] = useState<LivenessPage | null>(lvCache?.page ?? null);
  const [hist, setHist] = useState<HistoryPage | null>(lvCache?.hist ?? null);
  const [loading, setLoading] = useState(lvCache === null);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [selectedVm, setSelectedVm] = useState<LivenessRow | null>(null);
  const [vmHist, setVmHist] = useState<HistoryPage | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyErr, setHistoryErr] = useState<string | null>(null);
  const historyRequest = useRef(0);

  const [search, setSearch] = useState("");
  const [status, setStatus] = useState("");
  const [node, setNode] = useState("");
  const [historySearch, setHistorySearch] = useState("");
  const [historyStatus, setHistoryStatus] = useState("");
  const [historyPage, setHistoryPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);

  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const [lv, hi] = await Promise.all([fetchLiveness(), fetchHistory()]);
      lvCache = { page: lv, hist: hi };
      setPage(lv);
      setHist(hi);
      setLoadErr(null);
    } catch (error) {
      setLoadErr(error instanceof Error ? error.message : "存活检测读取失败");
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  const reloadVmHistory = useCallback(async (row: LivenessRow, silent = false) => {
    const request = ++historyRequest.current;
    if (!silent) setVmHist(null);
    setHistoryLoading(true);
    setHistoryErr(null);
    try {
      const data = await fetchHistory(row.id);
      if (request === historyRequest.current) setVmHist(data);
    } catch (error) {
      if (request === historyRequest.current) setHistoryErr(error instanceof Error ? error.message : "探测历史读取失败");
    } finally {
      if (request === historyRequest.current) setHistoryLoading(false);
    }
  }, []);

  useEffect(() => {
    load(lvCache !== null).catch(() => undefined);
  }, [load]);

  useEffect(() => {
    if (selectedVm) void reloadVmHistory(selectedVm);
    else {
      historyRequest.current += 1;
      setVmHist(null);
      setHistoryErr(null);
      setHistoryLoading(false);
    }
  }, [selectedVm, reloadVmHistory]);

  const k = page?.kpi;
  const rows = page?.rows ?? [];
  const nodes = useMemo(() => Array.from(new Set(rows.map(row => row.node).filter(Boolean))).sort(), [rows]);

  const visibleRows = useMemo(() => {
    const query = search.trim().toLocaleLowerCase();
    return rows.filter(row => {
      const matchesQuery = !query || `${row.name ?? ""} ${row.ip ?? ""} ${row.node} ${row.source_host ?? ""} ${row.vmid}`.toLocaleLowerCase().includes(query);
      const matchesStatus = !status || row.liveness === status;
      const matchesNode = !node || row.node === node;
      return matchesQuery && matchesStatus && matchesNode;
    });
  }, [rows, search, status, node]);

  const historySource = selectedVm ? vmHist : hist;
  const historyRows = historySource?.rows ?? [];
  const historyTotal = historySource?.total ?? 0;
  const historyCountText = !historySource
    ? "正在读取…"
    : historyRows.length < historyTotal
      ? `最近 ${historyRows.length} 条 · 共 ${historyTotal} 条`
      : `共 ${historyTotal} 条`;
  const visibleHistory = useMemo(() => {
    const query = historySearch.trim().toLocaleLowerCase();
    return historyRows.filter(row => {
      const matchesQuery = !query || `${row.vm_name ?? ""} ${row.ip ?? ""} ${row.node ?? ""} ${row.vmid}`.toLocaleLowerCase().includes(query);
      return matchesQuery && (!historyStatus || row.status === historyStatus);
    });
  }, [historyRows, historySearch, historyStatus]);

  const historyPageCount = Math.max(1, Math.ceil(visibleHistory.length / pageSize));
  const safeHistoryPage = Math.min(historyPage, historyPageCount);
  const pagedHistory = visibleHistory.slice((safeHistoryPage - 1) * pageSize, safeHistoryPage * pageSize);

  useEffect(() => {
    setHistoryPage(1);
  }, [historySearch, historyStatus, pageSize, selectedVm]);

  const statusOptions = [
    { value: "", label: "全部状态" },
    ...LIVENESS_ORDER.map(key => ({ value: key, label: `${LIVENESS_LABELS[key]} ${k?.[key] ?? 0}` })),
  ];
  const nodeOptions = [{ value: "", label: "全部节点" }, ...nodes.map(name => ({ value: name, label: name }))];
  const hasFilters = Boolean(search || status || node);
  const hasHistoryFilters = Boolean(historySearch || historyStatus);
  const attention = k?.offline ?? 0;

  function resetFilters() {
    setSearch("");
    setStatus("");
    setNode("");
  }

  function openHistory(row: LivenessRow) {
    setSelectedVm(row);
    setHistorySearch("");
    setHistoryStatus("");
    setHistoryPage(1);
    setTab("history");
  }

  function clearSelectedVm() {
    setSelectedVm(null);
    setHistorySearch("");
    setHistoryStatus("");
    setHistoryPage(1);
  }

  async function refresh() {
    await load(false);
    if (selectedVm) await reloadVmHistory(selectedVm, true);
  }

  function focusStatus(key: string) {
    setStatus(key);
    setTab("timeline");
  }

  return (
    <div className="lv-page">
      {loading && !page ? <OverviewSkeleton /> : page && (
        <Card className="lv-overview">
          <div className="lv-overview-head">
            <div className="lv-overview-title">
              <span className="lv-overview-icon"><Activity /></span>
              <div><h2>探测概览</h2><p>Root 凭据校验与 PVE 电源快照。</p></div>
            </div>
            <div className="lv-overview-actions">
              <span className={cn("lv-health", attention > 0 ? "lv-health--warning" : "lv-health--good")}>
                {attention > 0 ? <CircleAlert /> : <CircleCheck />}
                {attention > 0 ? `${attention} 台需关注` : "探测正常"}
              </span>
              <AppTooltip content="重新读取当前检测结果，不会主动发起 SSH 探测。">
                <Button variant="outline" size="sm" onClick={() => void refresh()} disabled={loading} aria-label="刷新检测结果">
                  <RefreshCw data-icon="inline-start" className={cn(loading && "animate-spin")} />刷新
                </Button>
              </AppTooltip>
            </div>
          </div>
          <div className="lv-metrics">
            <Metric icon={<Server />} title="检测范围" value={k?.total ?? "—"} foot={`已登记口令 ${k?.provable ?? 0} 台 · 覆盖率 ${percent(k?.provable ?? 0, k?.total ?? 0)}%`} tone="brand" />
            <Metric icon={<CircleCheck />} title="探测正常" value={k?.login_ok ?? "—"} foot={`已关机 ${k?.powered_off ?? 0} · 未探测 ${k?.unprobed ?? 0}`} tone="good" />
            <Metric icon={<CircleAlert />} title="异常待关注" value={k?.offline ?? "—"} foot={`占已登记机器 ${percent(k?.offline ?? 0, k?.provable ?? 0)}%`} tone="warning" />
            <Metric icon={<KeyRound />} title="未登记口令" value={k?.unregistered ?? "—"} foot={`占检测范围 ${percent(k?.unregistered ?? 0, k?.total ?? 0)}%`} tone="muted" />
          </div>
          <div className="lv-overview-foot">
            <div className="lv-time"><Clock3 /><span>口令探测</span><strong>{page.checked_at ?? "尚未探测"}</strong></div>
            <div className="lv-time"><Clock3 /><span>电源快照</span><strong>{page.synced_at ?? "尚未同步"}</strong></div>
            <div className="lv-causes">
              <span className="lv-causes-label">异常成因</span>
              {(["auth_failed", "unreachable", "auth_timeout", "key_changed"] as const).map(key => (
                <button key={key} type="button" className="lv-cause" onClick={() => focusStatus(key)} disabled={!k?.[key]}>
                  <span className={cn("h-1.5 w-1.5 rounded-full", livenessKeyStyle[key].dot)} />
                  {LIVENESS_LABELS[key]}<strong>{k?.[key] ?? 0}</strong>
                </button>
              ))}
            </div>
          </div>
        </Card>
      )}

      {loadErr && <div className="lv-error" role="alert"><CircleAlert /><span>{page ? "刷新失败，当前仍显示上次成功的结果。" : ""}{loadErr}</span><Button variant="outline" size="sm" onClick={() => void refresh()} disabled={loading}>重试</Button></div>}

      <Card className="lv-panel">
        <CardContent className="p-0">
          <Tabs value={tab} onValueChange={setTab} activationMode="manual" className="lv-tabs">
            <div className="lv-panel-head">
              <TabsList variant="line" className="lv-tabs-list">
                <TabsTrigger value="timeline"><Activity />状态时间线<span className="lv-tab-count">{rows.length}</span></TabsTrigger>
                <TabsTrigger value="history"><History />探测历史<span className="lv-tab-count">{selectedVm ? vmHist?.total ?? "—" : hist?.total ?? "—"}</span></TabsTrigger>
              </TabsList>
              <span className="lv-readonly"><ShieldCheck />只读检测</span>
            </div>

            <TabsContent value="timeline">
              <div className="lv-toolbar">
                <InputGroup className="lv-search"><InputGroupAddon><Search /></InputGroupAddon><InputGroupInput aria-label="搜索虚拟机" placeholder="搜索名称、VMID、节点或 IP" value={search} onChange={event => setSearch(event.target.value)} /></InputGroup>
                <AppSelect label="存活状态筛选" value={status} onChange={setStatus} options={statusOptions} />
                <AppSelect label="节点筛选" value={node} onChange={setNode} options={nodeOptions} />
                {hasFilters && <Button variant="ghost" size="sm" className="lv-clear" onClick={resetFilters}><X />清除筛选</Button>}
                <span className="lv-result-count">{hasFilters ? `筛选出 ${visibleRows.length} / ${rows.length} 台` : `共 ${rows.length} 台已登记机器`}</span>
              </div>
              <div className="lv-table-wrap" aria-busy={loading && !page}>
                <Table className="lv-table">
                  <TableHeader><TableRow>
                    <TableHead>虚拟机</TableHead><TableHead>节点</TableHead><TableHead>IP 地址</TableHead><TableHead>当前状态</TableHead><TableHead>最近探测</TableHead><TableHead>电源</TableHead><TableHead className="text-right">操作</TableHead>
                  </TableRow></TableHeader>
                  <TableBody>
                    {loading && !page ? <TableSkeleton rows={7} cols={7} actions="text" /> : visibleRows.map(row => (
                      <TableRow key={row.id} className="lv-row">
                        <TableCell><div className="lv-vm"><strong title={row.name ?? undefined}>{row.name || "未命名虚拟机"}</strong><span>VMID {row.vmid}{row.source_host ? ` · ${row.source_host}` : ""}</span></div></TableCell>
                        <TableCell className="text-slate-600">{dash(row.node)}</TableCell>
                        <TableCell className="lv-mono">{dash(row.ip)}</TableCell>
                        <TableCell><div className="lv-status-cell"><LivenessChip k={row.liveness} label={LIVENESS_LABELS[row.liveness as keyof typeof LIVENESS_LABELS] ?? row.liveness_label} />{LIVENESS_HINTS[row.liveness] && <AppTooltip content={LIVENESS_HINTS[row.liveness]!}><button type="button" className="lv-info" aria-label={`${LIVENESS_LABELS[row.liveness as keyof typeof LIVENESS_LABELS] ?? row.liveness_label}说明`}><Info /></button></AppTooltip>}</div></TableCell>
                        <TableCell className="lv-probe">{row.pwd_checked_at ?? <span className="text-slate-400">未探测</span>}</TableCell>
                        <TableCell><span className="lv-power"><StatusDot live={row.power_state === "running" ? "运行中" : "已关机"} />{powerLabel(row.power_state)}</span></TableCell>
                        <TableCell className="text-right"><Button variant="ghost" size="sm" className="lv-history-button" onClick={() => openHistory(row)}><History />历史</Button></TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
                {!loading && !loadErr && rows.length === 0 && <EmptyState title="台账里还没有登记 Root 口令的机器，探测无从谈起" />}
                {!loading && !loadErr && rows.length > 0 && visibleRows.length === 0 && <EmptyState title="没有符合筛选条件的机器" action={<Button variant="outline" size="sm" onClick={resetFilters}>清除筛选</Button>} />}
              </div>
              {loading && !page && <div className="lv-sweep-anchor"><Sweep /></div>}
            </TabsContent>

            <TabsContent value="history">
              {selectedVm && <div className="lv-history-context"><div><strong>{selectedVm.name || "未命名虚拟机"}</strong><span>VMID {selectedVm.vmid} · {selectedVm.node} · {dash(selectedVm.ip)}</span></div><Button variant="ghost" size="sm" onClick={clearSelectedVm}><X />返回全部记录</Button></div>}
              <div className="lv-toolbar">
                <InputGroup className="lv-search"><InputGroupAddon><Search /></InputGroupAddon><InputGroupInput aria-label="搜索探测历史" placeholder="搜索名称、VMID、节点或 IP" value={historySearch} onChange={event => setHistorySearch(event.target.value)} /></InputGroup>
                <AppSelect label="历史结论筛选" value={historyStatus} onChange={setHistoryStatus} options={HISTORY_STATUS} />
                {hasHistoryFilters && <Button variant="ghost" size="sm" className="lv-clear" onClick={() => { setHistorySearch(""); setHistoryStatus(""); }}><X />清除筛选</Button>}
                <span className="lv-result-count">{selectedVm ? `该机器${historyCountText}` : historyCountText}</span>
              </div>
              {historyErr && <div className="lv-inline-error" role="alert"><CircleAlert /><span>{historySource ? "刷新失败，当前仍显示上次成功的结果。" : ""}{historyErr}</span><Button variant="ghost" size="sm" onClick={() => void reloadVmHistory(selectedVm!)}>重试</Button></div>}
              <div className="lv-table-wrap" aria-busy={historyLoading && !historySource}>
                <Table className="lv-table lv-history-table">
                  <TableHeader><TableRow>
                    <TableHead>探测时间</TableHead><TableHead>虚拟机</TableHead><TableHead>结论</TableHead><TableHead>上一版结论</TableHead><TableHead>成因</TableHead><TableHead>耗时</TableHead>
                  </TableRow></TableHeader>
                  <TableBody>
                    {historyLoading && !historySource ? <TableSkeleton rows={7} cols={6} /> : pagedHistory.map(row => (
                      <TableRow key={row.id} className="lv-row">
                        <TableCell className="lv-probe">{dash(row.checked_at)}</TableCell>
                        <TableCell><div className="lv-vm"><strong title={row.vm_name ?? undefined}>{row.vm_name || "未命名虚拟机"}</strong><span>VMID {row.vmid}{row.node ? ` · ${row.node}` : ""}</span></div></TableCell>
                        <TableCell><HistoryStatus status={row.status} /></TableCell>
                        <TableCell><PreviousStatus row={row} /></TableCell>
                        <TableCell><span className="lv-message" title={row.message ?? undefined}>{dash(row.message)}</span></TableCell>
                        <TableCell className="lv-mono">{row.elapsed_ms === null ? "—" : `${row.elapsed_ms} ms`}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
                {!historyLoading && !historyErr && historyRows.length === 0 && <EmptyState title={selectedVm ? "这台机器还没有探测历史" : "还没有一次探测记录"} />}
                {!historyLoading && !historyErr && historyRows.length > 0 && visibleHistory.length === 0 && <EmptyState title="没有符合筛选条件的历史记录" action={<Button variant="outline" size="sm" onClick={() => { setHistorySearch(""); setHistoryStatus(""); }}>清除筛选</Button>} />}
              </div>
              {historyLoading && !historySource && <div className="lv-sweep-anchor"><Sweep /></div>}
              {visibleHistory.length > 0 && <div className="lv-pagination">
                <span>{hasHistoryFilters ? `${historyRows.length < historyTotal ? "最近记录中" : ""}筛选出 ${visibleHistory.length} 条` : `当前 ${visibleHistory.length} 条`} · 第 {(safeHistoryPage - 1) * pageSize + 1}–{Math.min(safeHistoryPage * pageSize, visibleHistory.length)} 条</span>
                <div className="lv-pagination-controls">
                  <AppSelect label="每页条数" value={String(pageSize)} onChange={value => setPageSize(Number(value))} options={[20, 50, 100].map(size => ({ value: String(size), label: `${size} 条 / 页` }))} />
                  <Button variant="outline" size="sm" disabled={safeHistoryPage <= 1} onClick={() => setHistoryPage(safeHistoryPage - 1)}><ChevronLeft />上一页</Button>
                  <span>{safeHistoryPage} / {historyPageCount}</span>
                  <Button variant="outline" size="sm" disabled={safeHistoryPage >= historyPageCount} onClick={() => setHistoryPage(safeHistoryPage + 1)}>下一页<ChevronRight /></Button>
                </div>
              </div>}
            </TabsContent>
          </Tabs>
        </CardContent>
      </Card>
    </div>
  );
}
