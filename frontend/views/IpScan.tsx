import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { ToastHost, useToast } from "@/components/bits";
import { PoolCardSkeleton, Sweep, TableSkeleton } from "@/components/skeleton";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";
import { useRouteQuery, useRouteTab } from "@/lib/route-state";
import { NetworkOverview, NetworkHeading, NetworkSearch, NetworkFilter, NetworkPagination, NetworkEmpty, NetworkUsage, useNetworkPage, networkTagStyle, NetworkTag, NetworkTooltip } from "@/components/network-ui";
import { ApiError } from "@/lib/client";
import { fetchPools, fetchPoolFreeIps, type PoolRow } from "@/lib/segments";
import { OWNER_TYPE } from "@/lib/ledger";
import {
  fetchScanRisk,
  runScan,
  STATE_LABEL,
  VERDICT_LABEL,
  stateChip,
  verdictChip,
  type ScanResults,
  type ScanRisk,
  type ScanRow,
  type NetVerdict,
} from "@/lib/scan";
import { segColorHex } from "@/lib/segColor";
import { cn } from "@/lib/utils";
import { Check, Copy, Loader2, Radar, Scan, X, Network, Database, CircleCheck, CircleAlert, CircleHelp, Layers3, ListFilter, RotateCcw, Info } from "lucide-react";

// 固定六个预览位，完整清单通过复制全部获取。
const FREE_SHOW = 6;

// 后端下发的是带时区的完整时刻，这一行只要"几月几日几点"
const fmtRun = (iso: string) => iso.slice(0, 16).replace("T", " ");

async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      if (!document.execCommand("copy")) throw new Error("复制失败，请手动选择地址复制");
    } finally {
      document.body.removeChild(ta);
    }
  }
}

function FreeIpChip({ ip, onError }: { ip: string; onError: () => void }) {
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => { if (timer.current) clearTimeout(timer.current); }, []);
  return (
    <NetworkTooltip content={copied ? "已复制到剪贴板" : "点击复制该可用 IP"}><button
      type="button"
      onClick={async () => {
        try {
          await copyText(ip);
          setCopied(true);
          if (timer.current) clearTimeout(timer.current);
          timer.current = setTimeout(() => setCopied(false), 1200);
        } catch { onError(); }
      }}
      aria-label={copied ? `已复制 ${ip}` : `复制 ${ip}`}
      data-copied={copied}
      className="network-free-ip flex items-center gap-1 border px-2 py-1 font-mono transition"
    >
      {ip}
      {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3 opacity-40" />}
    </button></NetworkTooltip>
  );
}

// 一枚地址在台账里可能挂着多台机器（附加 IP 也算占用），逐台拆行而不是塞进一格：
// IP / 占用状态 / MAC 三格用 rowSpan 合并，机器与它的台账信息各占一行
interface ResultCell {
  key: string;
  ip: string;
  state: ScanRow["state"];
  mac: string | null;
  first: boolean;
  span: number;
  // null = 台账没有登记这枚地址，三列台账信息都没有来源
  asset: ScanRow["assets"][number] | null;
  note: string;
}

function expandRows(list: ScanRow[], newestBatch: string | null, freshBatch: string | null): ResultCell[] {
  const out: ResultCell[] = [];
  for (const r of list) {
    const assets = r.assets.length ? r.assets : [null];
    assets.forEach((asset, i) => {
      // 本轮没测到的地址留着上一轮的结论，说明栏要认得出这一行是哪一轮写的
      const isNewest = newestBatch !== null && r.row_batch_id === newestBatch;
      out.push({
        key: `${r.ip}::${asset?.name ?? "-"}`,
        ip: r.ip,
        state: r.state,
        mac: r.mac,
        first: i === 0,
        span: assets.length,
        asset,
        note: isNewest
          ? freshBatch === newestBatch
            ? "本轮实测"
            : `最近一轮 · ${r.row_batch_id}`
          : `更早一轮 · ${r.row_batch_id}`,
      });
    });
  }
  return out;
}

function poolRange(p: PoolRow) {
  return p.alloc_start && p.alloc_end ? `${p.alloc_start} ~ ${p.alloc_end}` : `整段 ${p.cidr}`;
}

/** 快捷标签那一排的点选徽标。输入框里那条带 × 的 token 与它共用同一份 chipStyle 配色，
 *  但动作不同（这一枚选中，那一只摘掉），所以是两只组件、一份颜色出口。 */
function TargetChip({
  label,
  sub,
  color,
  on,
  title,
  plain,
  onClick,
  disabled,
}: {
  label: string;
  sub?: string | null;
  color?: string | null;
  on: boolean;
  title: string;
  plain?: boolean;
  onClick: () => void;
  disabled?: boolean;
}) {
  return (
    <NetworkTooltip content={title}><button
      type="button"
      aria-pressed={on}
      onClick={onClick}
      disabled={disabled}
      style={plain ? undefined : networkTagStyle(color)}
      className={cn(
        "network-target-chip flex max-w-[300px] items-center gap-1.5 border px-2.5 py-1 transition-shadow disabled:opacity-50",
        plain && "border-slate-200 text-slate-600",
        !on && "opacity-80 hover:opacity-100"
      )}
    >
      {!plain && <span className="network-tag-dot" aria-hidden="true" />}<span className="truncate font-medium">{label}</span>
      {on && <Check className="size-3" aria-hidden="true" />}
      {sub && <span className="truncate font-mono opacity-75">{sub}</span>}
    </button></NetworkTooltip>
  );
}

function PoolCard({ pool, onCopy, copying, copyDisabled, onError }: { pool: PoolRow; onCopy: (p: PoolRow) => void; copying: boolean; copyDisabled: boolean; onError: () => void }) {
  const shown = pool.free_ips.slice(0, FREE_SHOW);
  const more = Math.max(pool.free_total - shown.length, 0);
  return <Card className="network-pool-card" style={{ "--network-tag-color": segColorHex(pool.color) } as React.CSSProperties}>
    <CardContent>
      <div className="network-pool-title">
        <NetworkTag color={pool.color}>{pool.purpose ?? pool.cidr}</NetworkTag>
        <span>可用 <b className="text-emerald-600">{pool.free_total.toLocaleString()}</b> 个</span>
      </div>
      <div className="network-pool-cidr network-mono">{pool.cidr}</div>
      <div className="network-pool-preview">
        {shown.length ? <div className="network-free-ips">{shown.map(ip => <FreeIpChip key={ip} ip={ip} onError={onError} />)}</div> :
          <div className="network-pool-empty"><Database aria-hidden="true" /><span>{pool.free_total ? "暂无地址预览，可复制完整清单" : "本段地址已全部分配"}</span></div>}
      </div>
      <p className="network-pool-summary">{more > 0 ? `预览 ${shown.length} 个 · 其余 ${more.toLocaleString()} 个可通过下方复制` : shown.length ? `已展示全部 ${shown.length} 个可用地址` : pool.free_total ? "完整地址清单按最新台账获取" : "暂无可分配地址"}</p>
      <Button variant="outline" size="sm" className="network-copy-all" disabled={!pool.free_total || copyDisabled} onClick={() => onCopy(pool)}>
        {copying ? <Loader2 data-icon="inline-start" className="animate-spin" /> : <Copy data-icon="inline-start" />}
        {copying ? "正在获取完整清单…" : "复制全部可用 IP"}
      </Button>
    </CardContent>
  </Card>;
}

// 上一次读回的池子与实扫结论留在模块里：再进这页先摊缓存、后台静默刷新，不再摆骨架
let scanCache: { pools: PoolRow[]; risk: ScanRisk } | null = null;

export default function IpScan() {
  const [tab, setTab] = useRouteTab("ipscan");
  const [pools, setPools] = useState<PoolRow[]>(scanCache?.pools ?? []);
  const [loading, setLoading] = useState(scanCache === null);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  // 正在取全量清单的那张卡（同一时刻只让一张卡忙，避免连点发出多个请求）
  const [copyingId, setCopyingId] = useState<number | null>(null);
  // 扫描结果这一块只在本次页面访问里点过「开始扫描」之后才出现：
  // 库里存着历史批次，页面一进来就把它摊成"扫描结果"，等于让人把旧数据当本轮实测
  const [showResults, setShowResults] = useState(false);
  const [scanCidr, setScanCidr] = useState("");
  // 点选的网段标签（规划条目的内部编号）：扫的是每条自己的可分配范围
  const [picked, setPicked] = useState<number[]>([]);
  const [scanning, setScanning] = useState(false);
  const [scanErr, setScanErr] = useState<string | null>(null);
  const [verdicts, setVerdicts] = useState<NetVerdict[]>([]);
  const [freshBatch, setFreshBatch] = useState<string | null>(null);
  const [results, setResults] = useState<ScanResults | null>(null);
  // 顶部两张风险卡读的是一手数，不是本轮响应里顺手摊的：库里每一枚地址的最近一次结论
  // 加今天的台账，判据只长在后端一处，页面不许自己拼
  const [risk, setRisk] = useState<ScanRisk | null>(scanCache?.risk ?? null);
  const { params, update: updateRoute } = useRouteQuery();
  const poolQuery = params.get("q") ?? "";
  const setPoolQuery = (value: string) => updateRoute({ q: value });
  const [resultQuery, setResultQuery] = useState("");
  const [resultState, setResultState] = useState("all");
  const { items: toasts, show, dismiss } = useToast();

  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      // 五张卡一帧读齐：三张来自池子，两张来自实扫结论，顶上那一排不能一半新一半旧
      const [rows, riskRows] = await Promise.all([fetchPools(), fetchScanRisk()]);
      scanCache = { pools: rows, risk: riskRows };
      setPools(rows);
      setRisk(riskRows);
      setLoadErr(null);
    } catch (e) {
      if (silent) throw e;
      setLoadErr(e instanceof ApiError ? e.message : "网段规划与实扫结论读取失败");
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    load(scanCache !== null).catch(() => undefined);
  }, [load]);

  // 扫完一轮只重读这两张卡：整页 `load()` 会把池子那一块也闪成加载中，而那一段这轮没变
  async function refreshRisk() {
    // 先清成「—」再读：读不到就明说，不许留着上一轮的数冒充本轮
    setRisk(null);
    try {
      setRisk(await fetchScanRisk());
    } catch {
      /* 卡片自己会画「—」；探测这一轮已经跑完，这里不该反过来报"没跑起来" */
    }
  }

  const totals = useMemo(
    () =>
      pools.reduce(
        (acc, p) => ({
          allocatable: acc.allocatable + p.allocatable,
          used: acc.used + p.used,
          free: acc.free + (p.enabled ? p.free_total : 0),
        }),
        { allocatable: 0, used: 0, free: 0 }
      ),
    [pools]
  );
  // 库里一条实扫结论都没有时画「—」并写「尚未实扫」——0 会让人以为"没有冲突"，
  // 而真实情况是"没测出来"；两张卡的副标题是判据本身，口径只由后端一处算
  const conflictVal = risk && risk.scanned ? risk.conflict : "—";
  const zombieVal = risk && risk.scanned ? risk.zombie : "—";
  const conflictSub = !risk ? undefined : risk.scanned ? "有应答、台账未登记" : "尚未实扫";
  const zombieSub = !risk ? undefined : risk.scanned ? "台账已登记、无应答" : "尚未实扫";
  // 已停用的池子不再作为分配候选，但概览里要看得见
  const allocatablePools = pools.filter((p) => p.enabled);
  const visiblePools = useMemo(() => {
    const term = poolQuery.trim().toLowerCase();
    return pools.filter(p => [p.cidr, p.purpose, p.node_hint, p.vlan_id, p.gateway].some(v => String(v ?? "").toLowerCase().includes(term)));
  }, [pools, poolQuery]);
  const visibleFreePools = visiblePools.filter(p => p.enabled);

  // 点选的标签按规划条目的顺序摊进输入框；规划被删掉时编号自然从框里消失，
  // 发出去的也是这一份清单——页面显示的目标与实际探测的目标不许是两套
  const pickedPools = allocatablePools.filter((p) => picked.includes(p.id));

  const filteredResults = useMemo(() => {
    const term = resultQuery.trim().toLowerCase();
    return (results?.rows ?? []).filter(r => (resultState === "all" || r.state === resultState) &&
      [r.ip, r.mac, ...r.assets.flatMap(a => [a.name, a.owner, a.purpose])].some(v => String(v ?? "").toLowerCase().includes(term)));
  }, [results, resultQuery, resultState]);
  const resultPage = useNetworkPage(filteredResults, `${resultQuery}|${resultState}|${results?.batch_id ?? ""}`);
  const cells = results ? expandRows(resultPage.rows, results.batch_id, freshBatch) : [];
  // 本轮空手而归的那些段（一行都没写）必须显出来，不然页面就是一片假绿
  const blocked = verdicts.filter((v) => v.verdict !== "ok");

  // 点一下加上，再点一下撤掉：与筛选 chips 同一套动作，不必先开下拉再挑
  function togglePick(id: number) {
    setPicked((cur) => (cur.includes(id) ? cur.filter((v) => v !== id) : [...cur, id]));
  }

  async function startScan() {
    if (scanning) return;
    setScanning(true);
    setScanErr(null);
    const cidr = scanCidr.trim() || null;
    const segment_ids = pickedPools.map((p) => p.id);
    try {
      const r = await runScan({ cidr, segment_ids });
      setVerdicts(r.verdicts);
      setFreshBatch(r.batch_id);
      setShowResults(true);
      // 本轮的行跟着探测的响应一起回来：自由输入的网段在库里可能没有留档位置，
      // 再去 GET /scan/results 读一次就会读到一张空表
      setResults(r.results);
      // 顶部两张卡跟着这一轮走：库里刚落了新结论，不重读就是拿旧数配新表
      refreshRisk();
      show("ok", `本轮发出 ${r.totals.addresses} 枚探测，${r.elapsed_sec} 秒跑完`);
    } catch (e) {
      setScanErr(e instanceof ApiError ? e.message : "探测没有跑起来");
    } finally {
      setScanning(false);
    }
  }

  async function copyPool(pool: PoolRow) {
    // 卡片上只有少量预览，复制要的是整段——清单去后端现取，不设上限
    setCopyingId(pool.id);
    try {
      const { ips, total } = await fetchPoolFreeIps(pool.id);
      await copyText(ips.join("\n"));
      show("ok", `已复制 ${total} 个可用 IP`);
    } catch (e) {
      show("err", e instanceof ApiError ? e.message : "可用 IP 清单读取失败");
    } finally {
      setCopyingId(null);
    }
  }

  return (
    <div data-ui-surface="ipscan" className="network-page">
      <ToastHost items={toasts} onClose={dismiss} />
      <NetworkOverview title="地址资源概览" loading={loading && !pools.length} unavailable={!!loadErr && !pools.length} metrics={[
        { label: "可分配地址", value: totals.allocatable, detail: "已规划范围合计", icon: Network },
        { label: "台账占用", value: totals.used, detail: "按虚拟机台账统计", icon: Database, tone: "neutral" },
        { label: "可用 IP", value: totals.free, detail: "启用网段内未登记地址", icon: CircleCheck, tone: "positive" },
        { label: "冲突风险", value: conflictVal, detail: conflictSub ?? "实扫结论暂不可用", icon: CircleAlert, tone: "danger" },
        { label: "僵尸 IP", value: zombieVal, detail: zombieSub ?? "实扫结论暂不可用", icon: CircleHelp, tone: "warning" },
      ]} />
      {loadErr && <div role="alert" className="network-notice network-notice--error"><CircleAlert /><span>请求失败（{loadErr}）</span><Button variant="outline" size="sm" disabled={loading} onClick={() => load()}>重试</Button></div>}

      <Card className="network-panel">
        <NetworkHeading title="地址扫描" description="探测网络响应，交叉比对虚拟机台账" icon={Radar} />
        <CardContent className="network-scan-body">
          {allocatablePools.length > 0 && <div className="network-targets">
            <span className="network-targets-hint">猜你想探测<span className="network-targets-orb" aria-hidden="true">🧐</span></span>
            {allocatablePools.map(p => <TargetChip key={p.id} label={p.purpose ?? p.cidr} color={p.color} on={picked.includes(p.id)} title={`${p.cidr} · ${poolRange(p)}`} disabled={scanning} onClick={() => togglePick(p.id)} />)}
          </div>}
          <div className="network-scan-row">
            <div className="network-scan-input" data-input-frame>
              <Radar aria-hidden="true" />
              {pickedPools.map(p => <NetworkTooltip key={p.id} content={`取消选择 · ${poolRange(p)}`}><button type="button" disabled={scanning} onClick={() => togglePick(p.id)} aria-label={`取消探测 ${p.purpose ?? p.cidr}`} style={networkTagStyle(p.color)} className="flex max-w-full items-center gap-1.5 rounded-md border px-2 py-1 text-xs disabled:opacity-50">
                <span className="network-tag-dot" aria-hidden="true" /><span className="truncate">{p.purpose ?? p.cidr}</span><X className="size-3 shrink-0" />
              </button></NetworkTooltip>)}
              <input aria-label="输入 CIDR 网段" placeholder="输入 CIDR，如 10.10.10.0/24" value={scanCidr} disabled={scanning} onChange={e => setScanCidr(e.target.value)} onKeyDown={e => { if (e.key === "Enter" && !e.nativeEvent.isComposing && !scanning) void startScan(); }} />
            </div>
            <div className="network-scan-actions">
              <Button size="sm" disabled={scanning} onClick={startScan}>{scanning ? <Loader2 data-icon="inline-start" className="animate-spin" /> : <Scan data-icon="inline-start" />}{scanning ? "正在探测…" : "开始扫描"}</Button>
            </div>
          </div>
          <div className="network-scan-hint"><Info /><span>{pickedPools.length || scanCidr.trim() ? `已选择 ${pickedPools.length} 个规划网段${scanCidr.trim() ? "，并包含输入的 CIDR" : ""}。规划网段仅扫描各自的可分配范围。` : "未选择网段且未输入 CIDR 时，将扫描全部启用网段。"}</span>
            {(pickedPools.length > 0 || scanCidr) && <Button variant="link" size="xs" disabled={scanning} onClick={() => { setPicked([]); setScanCidr(""); }}>清空</Button>}
          </div>
          {scanning && <div role="status" className="network-scan-status"><Loader2 className="animate-spin" /><span>正在探测地址并核对台账，请稍候。已有结果保留至本轮完成。</span></div>}
          {scanErr && <div role="alert" className="network-notice network-notice--error"><CircleAlert /><span>{scanErr}</span></div>}
        </CardContent>
      </Card>

      {showResults && <Card className={cn("network-panel", !results && "relative overflow-hidden")}>
        <NetworkHeading title="扫描结果" description={results?.scanned_at ? `${freshBatch === results.batch_id ? "本轮实测" : "最近记录"} · ${fmtRun(results.scanned_at)}` : "按占用状态查看探测记录"} icon={ListFilter}>
          {results && <span>{results.total} 个地址{results.stale ? ` · ${results.stale} 个沿用历史记录` : ""}</span>}
        </NetworkHeading>
        {blocked.length > 0 && <div className="flex flex-col gap-2 border-b border-border bg-amber-50 px-5 py-3" role="status">
          {blocked.map(v => <div key={`${v.cidr}|${v.range_text}`} className="flex flex-wrap items-start gap-2 text-xs text-amber-800"><Badge variant="outline" className={verdictChip(v.verdict)}>{VERDICT_LABEL[v.verdict]}</Badge><span>{v.cidr}（{v.purpose ?? "未标标签"}）：{v.note}</span></div>)}
        </div>}
        <div className="network-toolbar">
          <NetworkSearch value={resultQuery} onChange={setResultQuery} placeholder="搜索 IP、MAC、资产或负责人" />
          <NetworkFilter label="占用状态" value={resultState} onChange={setResultState} options={[{ value: "all", label: "全部状态" }, ...Object.entries(STATE_LABEL).map(([value, label]) => ({ value, label }))]} />
          {(resultQuery || resultState !== "all") && <Button variant="ghost" size="sm" onClick={() => { setResultQuery(""); setResultState("all"); }}><RotateCcw data-icon="inline-start" />重置</Button>}
          <span className="network-toolbar-end">{filteredResults.length} 个地址</span>
        </div>
        <CardContent className="p-0">
          <Table className={cn("network-table", results && !cells.length && "network-table-empty")}>
            <TableHeader><TableRow>{["IP", "占用状态", "MAC 地址", "台账关联", "资产类型", "负责人", "用途说明", "记录来源"].map(h => <TableHead key={h}>{h}</TableHead>)}</TableRow></TableHeader>
            <TableBody>
              {cells.map(row => <TableRow key={row.key}>
                {row.first && <>
                  <TableCell rowSpan={row.span} className="align-top"><code className="network-cidr">{row.ip}</code></TableCell>
                  <TableCell rowSpan={row.span} className="align-top"><Badge variant="outline" className={stateChip(row.state)}>{STATE_LABEL[row.state]}</Badge></TableCell>
                  <TableCell rowSpan={row.span} className="align-top network-mono text-muted-foreground">{row.mac ?? "—"}</TableCell>
                </>}
                <TableCell>{row.asset?.name ?? <span className="text-muted-foreground">未登记</span>}</TableCell>
                <TableCell className="text-muted-foreground">{row.asset ? row.asset.owner_type ? OWNER_TYPE[row.asset.owner_type] ?? row.asset.owner_type : "未设置" : "—"}</TableCell>
                <TableCell className="text-muted-foreground">{row.asset ? row.asset.owner ?? "未设置" : "—"}</TableCell>
                <TableCell className="text-muted-foreground"><NetworkTooltip content={row.asset?.purpose}><span tabIndex={row.asset?.purpose ? 0 : undefined} className="block max-w-52 truncate">{row.asset ? row.asset.purpose ?? "未设置" : "—"}</span></NetworkTooltip></TableCell>
                <TableCell className="text-muted-foreground">{row.note}</TableCell>
              </TableRow>)}
              {!results && <TableSkeleton rows={4} cols={8} />}
              {results && !cells.length && <TableRow><TableCell colSpan={8}><NetworkEmpty title={results.rows.length ? "没有匹配的地址" : "暂无探测记录"} detail={results.rows.length ? "尝试调整关键词或占用状态。" : blocked.length ? "本轮未获得有效结论，请查看上方网络提示。" : "当前网段还没有可展示的探测记录。"} /></TableCell></TableRow>}
            </TableBody>
          </Table>
        </CardContent>
        <NetworkPagination {...resultPage} />
        {!results && <Sweep />}
      </Card>}

      <Card className="network-panel">
        <NetworkHeading title="地址池与网段" description="查看可分配地址与各网段的台账占用" icon={Layers3}><span>{pools.length} 个规划网段</span></NetworkHeading>
        <Tabs value={tab} onValueChange={setTab} activationMode="manual" className="network-pool-tabs">
          <div className="network-pool-tabs-bar">
            <TabsList aria-label="地址资源视图"><TabsTrigger value="free"><CircleCheck />可用 IP 池 · {allocatablePools.length}</TabsTrigger><TabsTrigger value="overview"><Network />网段概览 · {pools.length}</TabsTrigger></TabsList>
            <NetworkSearch value={poolQuery} onChange={setPoolQuery} placeholder="搜索网段、标签或服务节点" />
          </div>
          <TabsContent value="free">
            <div className="network-pools">
              {loading && !pools.length ? <div className="network-pool-grid">{Array.from({ length: 3 }, (_, i) => <PoolCardSkeleton key={i} />)}</div> :
                !visibleFreePools.length ? <NetworkEmpty title={loadErr ? "地址池暂时无法加载" : poolQuery ? "没有匹配的地址池" : "暂无启用的地址池"} detail={loadErr ? "请点击上方重试。" : poolQuery ? "尝试搜索其他网段或标签。" : "在「网段规划」登记并启用网段后，这里会显示可分配地址。"} /> :
                <div className="network-pool-grid">{visibleFreePools.map(pool => <PoolCard key={pool.id} pool={pool} onCopy={copyPool} copying={copyingId === pool.id} copyDisabled={copyingId !== null} onError={() => show("err", "复制失败，请手动选择地址复制")} />)}</div>}
            </div>
          </TabsContent>
          <TabsContent value="overview">
            <div className="network-pools">
              {loading && !pools.length ? <div className="network-pool-grid">{Array.from({ length: 3 }, (_, i) => <PoolCardSkeleton key={i} />)}</div> :
                !visiblePools.length ? <NetworkEmpty title={loadErr ? "网段暂时无法加载" : "没有可展示的网段"} detail={loadErr ? "请点击上方重试。" : poolQuery ? "尝试其他关键词。" : "请先到「网段规划」登记地址范围。"} /> :
                <div className="network-pool-grid">{visiblePools.map(p => <Card key={p.id} className="network-pool-card" style={{ "--network-tag-color": segColorHex(p.color) } as React.CSSProperties}><CardContent className="network-pool-overview">
                  <div className="network-pool-title"><NetworkTag color={p.color}>{p.purpose ?? "未标标签"}</NetworkTag><span>{p.enabled ? "启用" : "已停用"}</span></div>
                  <code className="network-cidr">{p.cidr}</code>
                  <div className="network-pool-facts"><span>VLAN {p.vlan_id ?? "—"}</span><span>网关 {p.gateway ?? "未设置"}</span></div>
                  <NetworkUsage used={p.used} total={p.allocatable} free={p.free_total} />
                  <div className="network-field-hint">分配范围 <span className="network-mono">{poolRange(p)}</span>{p.node_hint && <span className="block mt-1">服务节点 {p.node_hint}</span>}</div>
                </CardContent></Card>)}</div>}
            </div>
          </TabsContent>
        </Tabs>
      </Card>

    </div>
  );
}

