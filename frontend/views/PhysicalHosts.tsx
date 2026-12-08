import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowDownWideNarrow, Cpu, HardDrive, Info, MemoryStick, RefreshCw, Search, Settings2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { InputGroup, InputGroupAddon, InputGroupInput } from "@/components/ui/input-group";
import { Skeleton } from "@/components/ui/skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { AppSelect } from "@/components/app-select";
import { AppTooltip } from "@/components/app-tooltip";
import { EmptyState } from "@/components/bits";
import { PhysicalHostDetails } from "@/components/physical-host-details";
import { NodeStatus, PoolMetric, ResourceMetric } from "@/components/physical-host-metrics";
import { loadSession } from "@/lib/auth";
import { useImeSafeInput, useRouteQuery } from "@/lib/route-state";
import { ApiError } from "@/lib/client";
import { clockOf, fetchNodes, fetchStorageFocus, humanBytes, nodeKey, saveStorageFocus, type NodeRow } from "@/lib/nodes";
import { compareHosts, freeMemory, orderedWatchedNames, parseStorageChoices, readableNode, supportsVmDisks, usagePercent, validNumber, watchedNames, type HostSort, type StorageChoices } from "@/lib/physical-host-view";
import { cn } from "@/lib/utils";
import "./physical-hosts.css";

const SORT_OPTIONS = [
  { value: "name", label: "主机名称" }, { value: "cpu", label: "CPU使用 · 从低到高" },
  { value: "memory", label: "内存剩余 · 从多到少" }, { value: "storage", label: "单池剩余 · 从多到少" },
];

function StorageSettings({ node, choices, busy, onSave, onClose, restoreFocus }: {
  node: NodeRow; choices: string[] | undefined; busy: boolean; onSave: (names: string[] | undefined) => void;
  onClose: () => void; restoreFocus: () => void;
}) {
  const [draft, setDraft] = useState<string[] | undefined>(choices);
  const selected = watchedNames(node, draft);
  const pools = [...node.storages].sort((a, b) => Number(supportsVmDisks(b)) - Number(supportsVmDisks(a)) || a.name.localeCompare(b.name));
  const missing = selected.filter(name => !pools.some(pool => pool.name === name));
  function toggle(name: string, checked: boolean) {
    setDraft(checked ? [...selected, name] : selected.filter(item => item !== name));
  }
  return <Dialog open onOpenChange={open => { if (!open) onClose(); }}>
    <DialogContent className="ph-dialog" onCloseAutoFocus={event => { event.preventDefault(); restoreFocus(); }}>
      <DialogHeader><DialogTitle>关注存储 · {node.node ?? node.source_host_name}</DialogTitle>
        <DialogDescription>{node.source_host_name} · 为这台主机选择需要对比的存储，可以选择多个。</DialogDescription></DialogHeader>
      <div className="ph-dialog-body">
        <div className="ph-storage-settings-meta"><span>{draft === undefined ? "自动选择" : "自定义选择"} · 已选 {selected.length} 个</span><Button size="sm" variant="ghost" onClick={() => setDraft(undefined)}>恢复自动选择</Button></div>
        <p className="ph-help">自动选择已启用、已激活且支持虚拟磁盘的存储。不同主机分别设置，存储名称无需一致。</p>
        <fieldset className="ph-storage-options"><legend className="sr-only">关注的存储池</legend>
          {pools.map((pool, index) => <label key={pool.name} className={cn("ph-storage-option", selected.includes(pool.name) && "ph-storage-option--selected")} htmlFor={`ph-storage-${index}`}>
            <Checkbox id={`ph-storage-${index}`} checked={selected.includes(pool.name)} onCheckedChange={checked => toggle(pool.name, checked === true)} />
            <span className="ph-storage-option-copy"><strong>{pool.name}</strong><span>{pool.stype} · {supportsVmDisks(pool) ? "支持虚拟磁盘" : "不支持虚拟磁盘"}{!pool.enabled ? " · 已禁用" : !pool.active ? " · 未激活" : ""}</span></span>
            <span className="ph-storage-option-size">{humanBytes(pool.avail_bytes)} 剩余<small>总计 {humanBytes(pool.total_bytes)}</small></span>
          </label>)}
          {missing.map((name, index) => <label key={name} className="ph-storage-option" htmlFor={`ph-missing-${index}`}><Checkbox id={`ph-missing-${index}`} checked onCheckedChange={() => toggle(name, false)} /><span className="ph-storage-option-copy"><strong>{name}</strong><span>本次未读到 · 保留原关注项</span></span></label>)}
          {!pools.length && !missing.length && <p className="ph-help">本次没有读到可供选择的存储，请刷新采样后再试。</p>}
        </fieldset>
        <p className="ph-help">逐池显示剩余容量，不累加。关注清单保存在服务端，全站共用一份，仅影响此面板展示。</p>
      </div>
      <DialogFooter><Button variant="outline" onClick={onClose} disabled={busy}>取消</Button><Button onClick={() => onSave(draft)} disabled={busy}>{busy ? "保存中…" : "保存选择"}</Button></DialogFooter>
    </DialogContent>
  </Dialog>;
}

// Preserve the existing cached-first navigation, scoped to the signed-in user.
let nodesCache: { user: string; rows: NodeRow[] } | null = null;
// 关注清单全站共用一份；与 rows 那份对称地做模块级缓存，避免二次进入先闪自动关注兜底
let focusCache: StorageChoices | null = null;

export default function PhysicalHosts() {
  const user = loadSession()?.username ?? "guest";
  const cached = nodesCache?.user === user ? nodesCache.rows : null;
  const [rows, setRows] = useState<NodeRow[]>(cached ?? []);
  const [loading, setLoading] = useState(cached === null);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [choices, setChoices] = useState<StorageChoices | null>(focusCache);
  const [busy, setBusy] = useState(false);
  const [saveNotice, setSaveNotice] = useState("");
  const { params, update: updateRoute } = useRouteQuery();
  const search = params.get("q") ?? "";
  const setSearch = (value: string) => updateRoute({ q: value });
  const imeSearch = useImeSafeInput(search, setSearch);
  const sort: HostSort = ["cpu", "memory", "storage"].includes(params.get("sort") ?? "") ? params.get("sort") as HostSort : "name";
  const setSort = (value: HostSort) => updateRoute({ sort: value === "name" ? null : value });
  const [mobileMetric, setMobileMetric] = useState("cpu");
  const source = params.get("source") ?? "";
  const setSource = (value: string) => updateRoute({ source: value });
  const status = ["online", "abnormal"].includes(params.get("status") ?? "") ? params.get("status")! : "";
  const setStatus = (value: string) => updateRoute({ status: value });
  const [dialog, setDialog] = useState<{ kind: "storage" | "detail"; key: string } | null>(null);
  const origin = useRef<HTMLElement | null>(null);
  const requestId = useRef(0);
  const load = useCallback(async (refresh: boolean) => {
    const id = ++requestId.current;
    setLoading(true);
    try {
      const data = await fetchNodes(refresh);
      if (requestId.current !== id) return;
      nodesCache = { user, rows: data };
      setRows(data); setLoadErr(null);
    } catch (error) {
      if (requestId.current === id) setLoadErr(error instanceof ApiError ? error.message : "节点指标读取失败");
    } finally { if (requestId.current === id) setLoading(false); }
  }, [user]);
  useEffect(() => { void load(false); return () => { requestId.current++; }; }, [load]);
  // 关注清单全站共用一份，住在服务端；这里只做读取，不再写浏览器
  useEffect(() => {
    let cancelled = false;
    fetchStorageFocus()
      .then(data => { if (!cancelled) { focusCache = parseStorageChoices(data); setChoices(focusCache); } })
      .catch(error => { if (!cancelled) { setChoices({}); setSaveNotice(error instanceof ApiError ? `关注清单读取失败：${error.message}` : "关注清单读取失败，当前按自动选择显示。"); } });
    return () => { cancelled = true; };
  }, []);

  const sources = useMemo(() => [{ value: "", label: "全部数据源" }, ...Array.from(new Map(rows.map(node => [String(node.source_host_id), node.source_host_name]))).map(([value, label]) => ({ value, label }))], [rows]);
  const visible = useMemo(() => {
    const query = search.trim().toLocaleLowerCase();
    return rows.filter(node => (!source || String(node.source_host_id) === source)
      && (!status || (status === "online" ? readableNode(node) : !readableNode(node)))
      && (!query || `${node.node ?? ""} ${node.source_host_name} ${node.api_addr}`.toLocaleLowerCase().includes(query)))
      .sort((a, b) => compareHosts(a, b, sort, choices ?? {}));
  }, [rows, search, source, status, sort, choices]);
  const online = rows.filter(node => node.node && node.node_status === "online").length;
  const abnormal = rows.filter(node => !readableNode(node)).length;
  const activeNode = dialog ? rows.find(node => nodeKey(node) === dialog.key) : undefined;
  const times = [...new Set(rows.map(node => node.collected_at).filter(Boolean))].sort();
  const sampled = times.length > 1 ? `${clockOf(times[0])} – ${clockOf(times[times.length - 1])}` : times.length ? clockOf(times[0]) : "—";
  const hasFilters = !!(search || source || status);
  function resetFilters() { setSearch(""); setSource(""); setStatus(""); }
  function openDialog(kind: "storage" | "detail", node: NodeRow, trigger: HTMLElement) { origin.current = trigger; setDialog({ kind, key: nodeKey(node) }); }
  async function saveStorage(names: string[] | undefined) {
    if (!activeNode) return;
    if (!activeNode.node) { setSaveNotice("这台主机本轮没有读到节点名，关注清单无法保存。"); return; }
    const key = nodeKey(activeNode);
    const previous = choices ?? {};
    const next = { ...previous };
    if (names === undefined) delete next[key]; else next[key] = names;
    setChoices(next);
    setBusy(true);
    try {
      focusCache = parseStorageChoices(await saveStorageFocus(activeNode.source_host_id, activeNode.node, names ?? null));
      setChoices(focusCache);
      setSaveNotice(""); setDialog(null);
    } catch (error) {
      setChoices(previous);
      setSaveNotice(error instanceof ApiError ? `关注清单保存失败：${error.message}` : "关注清单保存失败，请稍后重试。");
    } finally { setBusy(false); }
  }

  return <div className="ph-page" data-mobile-metric={mobileMetric}>
    <div className="ph-overview">
      <div className="ph-summary"><span><i className="ph-online-dot" /><strong>{online}</strong> / {rows.filter(node => node.node).length} 节点在线</span><span>{sources.length - 1} 个数据源</span>{abnormal > 0 && <button className="ph-abnormal-link" onClick={() => setStatus("abnormal")}>{abnormal} 项需关注</button>}</div>
      <div className="ph-refresh"><AppTooltip content="显示当前各节点快照的采样时间范围。刷新将重新读取节点指标。"><span tabIndex={0}>{loading ? "正在更新采样…" : `采样 ${sampled}`}</span></AppTooltip><Button variant="outline" size="sm" disabled={loading} onClick={() => void load(true)}><RefreshCw data-icon="inline-start" className={cn(loading && "animate-spin")} />刷新</Button></div>
    </div>
    {loadErr && <div className="ph-error" role="alert"><span>{rows.length ? "刷新失败，当前仍为上次成功的采样。" : ""}{loadErr}</span><Button variant="outline" size="sm" disabled={loading} onClick={() => void load(true)}>重试</Button></div>}
    {saveNotice && <p className="ph-help" role="status">{saveNotice}</p>}
    <section className="ph-panel" aria-label="主机资源监控">
      <div className="ph-panel-heading"><div><h2>资源监控</h2><p>各节点资源负载与容量监控。</p></div>
        <AppTooltip content="默认关注支持虚拟磁盘的可用存储。点击每台主机的「关注存储」，可独立选择一个或多个存储池。"><button className="ph-help-button" aria-label="存储对比说明"><Info />按主机关注存储</button></AppTooltip>
      </div>
      <div className="ph-toolbar">
        <InputGroup className="ph-search"><InputGroupAddon><Search /></InputGroupAddon><InputGroupInput aria-label="搜索物理机" placeholder="搜索主机、数据源或地址" {...imeSearch} /></InputGroup>
        <AppSelect label="数据源筛选" value={source} onChange={setSource} options={sources} />
        <AppSelect label="节点状态筛选" value={status} onChange={setStatus} options={[{ value: "", label: "全部状态" }, { value: "online", label: "在线且采集正常" }, { value: "abnormal", label: "离线 / 采集异常" }]} />
        <div className="ph-sort"><ArrowDownWideNarrow aria-hidden="true" /><AppSelect label="资源排序" value={sort} onChange={value => { setSort(value as HostSort); if (value !== "name") setMobileMetric(value); }} options={SORT_OPTIONS} /></div>
      </div>
      <ToggleGroup type="single" value={mobileMetric} onValueChange={value => { if (value) setMobileMetric(value); }} aria-label="选择对比指标" className="ph-mobile-metrics" variant="outline">
        <ToggleGroupItem value="cpu" aria-label="对比 CPU">CPU</ToggleGroupItem>
        <ToggleGroupItem value="memory" aria-label="对比内存">内存</ToggleGroupItem>
        <ToggleGroupItem value="storage" aria-label="对比存储">存储</ToggleGroupItem>
      </ToggleGroup>
      <div className="ph-comparison" aria-busy={loading}>
        <Table className="ph-table">
          <colgroup><col className="ph-col-host" /><col className="ph-col-cpu" /><col className="ph-col-memory" /><col className="ph-col-storage" /></colgroup>
          <TableHeader><TableRow>
            <TableHead scope="col"><div className="ph-column-label">物理机</div><small>节点 / 数据源</small></TableHead>
            <TableHead scope="col"><div className="ph-column-label"><Cpu />CPU 使用率</div><small>当前负载 · 越低越空闲</small></TableHead>
            <TableHead scope="col"><div className="ph-column-label"><MemoryStick />内存</div><small>剩余容量 / 总容量</small></TableHead>
            <TableHead scope="col"><div className="ph-column-label"><HardDrive />关注存储<AppTooltip content="每个存储独立显示，进度条均为 0–100% 使用率。按单池剩余排序时，仅比较已关注且支持虚拟磁盘的可用存储中的最大剩余值，不合计多个池。"><button className="ph-info-icon" aria-label="存储排序口径"><Info /></button></AppTooltip></div><small>逐池比较 · 名称无需一致</small></TableHead>
          </TableRow></TableHeader>
          <TableBody>
            {loading && !rows.length ? Array.from({ length: 4 }, (_, index) => <TableRow key={index}>{Array.from({ length: 4 }, (_, cell) => <TableCell key={cell}><Skeleton className="h-4 w-2/3" /><Skeleton className="mt-4 h-2 w-full" /></TableCell>)}</TableRow>) : visible.map(node => {
              const readable = readableNode(node);
              const cpu = readable && validNumber(node.cpu_pct) ? node.cpu_pct : null;
              const memory = readable ? usagePercent(node.mem_used, node.mem_total) : null;
              const free = readable ? freeMemory(node) : null;
              const entry = choices?.[nodeKey(node)];
              const names = choices ? orderedWatchedNames(node, entry, sort) : null;
              return <TableRow key={nodeKey(node)} className={cn("ph-host-row", !readable && "ph-host-row--unavailable")}>
                <TableCell><div className="ph-host-identity"><button className="ph-host-name" onClick={event => openDialog("detail", node, event.currentTarget)}>{node.node ?? node.source_host_name}</button><NodeStatus node={node} /></div>
                  <div className="ph-host-source">{node.source_host_name}</div><div className="ph-host-address">{node.api_addr}</div>
                  {node.error && <AppTooltip content={node.error}><span className="ph-host-error truncate" tabIndex={0}>{node.error}</span></AppTooltip>}
                  <button className="ph-text-button ph-details-link" onClick={event => openDialog("detail", node, event.currentTarget)}>主机详情</button>
                </TableCell>
                <TableCell><ResourceMetric label={`${node.node} CPU 使用率`} value={cpu} caption={cpu === null ? "指标不可用" : cpu >= 85 ? "占用偏高" : "已使用"} secondary={<>{node.cpu_threads ?? "—"} 线程{node.loadavg && readable ? ` · 负载 ${node.loadavg[0]}` : ""}</>} /></TableCell>
                <TableCell><ResourceMetric label={`${node.node} 内存使用率`} value={memory} primary={<>{humanBytes(free)}<small> 剩余</small></>} caption={memory === null ? "" : `${memory}% 已用`} secondary={`${humanBytes(readable ? node.mem_used : null)} 已用 / ${humanBytes(node.mem_total)} 总计`} /></TableCell>
                <TableCell><div className="ph-pool-list">{names === null ? <><Skeleton className="h-4 w-2/3" /><Skeleton className="mt-3 h-2 w-full" /></> : names.length ? names.map(name => <PoolMetric key={name} name={name} pool={node.storages.find(pool => pool.name === name)} readable={readable} />) : <p className="ph-pool-empty">{entry ? "未关注存储" : "未发现可自动关注的虚拟磁盘存储"}</p>}</div>
                  <button className="ph-text-button ph-storage-link" onClick={event => openDialog("storage", node, event.currentTarget)}><Settings2 />关注存储{names && names.length > 0 ? ` · ${names.length}` : ""}</button>
                </TableCell>
              </TableRow>;
            })}
          </TableBody>
        </Table>
        {!loading && !rows.length && !loadErr && <EmptyState title="暂无物理机数据，请先到「主机接入」添加 PVE 管理口。" />}
        {!!rows.length && !visible.length && <EmptyState title="没有符合条件的主机" action={<Button variant="outline" size="sm" onClick={resetFilters}>清除筛选</Button>} />}
      </div>
      <div className="ph-panel-footer"><span role="status">显示 {visible.length} / {rows.length} 项{hasFilters && <button className="ph-text-button" onClick={resetFilters}>清除筛选</button>}</span><span className="ph-legend"><i />已使用<span className="ph-legend-track" />剩余<span>各进度条统一为 0–100%</span></span></div>
    </section>
    <p className="ph-footnote"><Info />当前使用量不等于已分配额度；创建前还需核对 vCPU 分配、内存预留及目标存储策略。共享存储在不同节点上的余量也不应累加。</p>
    {activeNode && dialog?.kind === "storage" && <StorageSettings key={nodeKey(activeNode)} node={activeNode} choices={choices?.[nodeKey(activeNode)]} busy={busy} onSave={saveStorage} onClose={() => setDialog(null)} restoreFocus={() => origin.current?.focus()} />}
    {activeNode && dialog?.kind === "detail" && <PhysicalHostDetails node={activeNode} onClose={() => setDialog(null)} restoreFocus={() => origin.current?.focus()} />}
  </div>;
}
