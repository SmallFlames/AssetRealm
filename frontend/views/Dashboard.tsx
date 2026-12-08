import { useEffect, useState, type ReactNode } from "react";
import { Area, AreaChart, CartesianGrid, Cell, Pie, PieChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { ArrowDownLeft, ArrowUpRight, Check, CircleHelp, Cpu, HardDrive, Layers3, MemoryStick, Network, RefreshCw, Server } from "lucide-react";
import { AppTooltip } from "@/components/app-tooltip";
import type { ViewProps } from "@/components/AppShell";
import { ApiError } from "@/lib/client";
import { fetchOverview, type EnvRow, type Overview } from "@/lib/overview";
import { resourceHistory, type OverviewRange } from "@/data/overview-demo";
import "./dashboard.css";

const fmt = (n: number) => n.toLocaleString("zh-CN");
// 电源三档与资产标签四档的配色由页面定，数量与判据由接口给（backend/app/overview.py）。
// 资产标签只摊已登记的四档：接口那份 environments[] 里 key=null 的「未登记」不在这一页展示。
const POWER_COLORS = ["var(--ov-brand)", "var(--ov-soft-series)", "var(--ov-amber)"];
const ENV_COLORS: Record<string, string> = {
  prod: "var(--ov-brand)", test: "var(--ov-secondary)", dev: "var(--ov-tertiary)",
  demo: "var(--ov-soft-series)",
};
type LabeledEnv = EnvRow & { key: string };
const labeledEnvs = (rows: EnvRow[]) => rows.filter((e): e is LabeledEnv => !!e.key);
const envColor = (row: LabeledEnv) => ENV_COLORS[row.key];
const pct = (part: number, whole: number) => (whole > 0 ? (part / whole * 100).toFixed(1) : "0.0");
const dayLabel = (day: string) => day.slice(5).replace("-", "/");

function Help({ children }: { children: string }) {
  return <AppTooltip content={children}><button className="ov-help" aria-label={children}><CircleHelp size={13} /></button></AppTooltip>;
}
function Heading({ title, subtitle, extra }: { title: string; subtitle: string; extra?: ReactNode }) {
  return <header className="ov-heading"><div><h2>{title}</h2><p>{subtitle}</p></div>{extra}</header>;
}
function ChartTip({ active, payload, label, unit = "%" }: { active?: boolean; label?: ReactNode; unit?: string; payload?: readonly { name?: string | number; value?: string | number | readonly (string | number)[] | null; color?: string }[] }) {
  if (!active || !payload?.length) return null;
  return <div className="ov-chart-tooltip"><strong>{label || "资产电源状态"}</strong>{payload.map((item, i) => <div key={i}><span>{item.name}</span><b>{item.value}{unit}</b></div>)}</div>;
}
function useChartMotion() {
  const [enabled, setEnabled] = useState(false);
  useEffect(() => {
    const media = matchMedia("(prefers-reduced-motion: reduce)");
    const update = () => setEnabled(!media.matches);
    update(); media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);
  return enabled;
}
function useOverview() {
  const [data, setData] = useState<Overview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);
  useEffect(() => {
    let live = true;
    fetchOverview()
      .then((res) => { if (live) { setData(res); setError(null); } })
      .catch((e) => { if (live) setError(e instanceof ApiError ? e.message : "总览数据加载失败"); });
    return () => { live = false };
  }, [tick]);
  return { data, error, reload: () => setTick((n) => n + 1) };
}

export default function Dashboard({ onGo }: ViewProps) {
  const { data, error, reload } = useOverview();
  const [range, setRange] = useState<OverviewRange>("24h");
  const [series, setSeries] = useState<"all" | "cpu" | "memory">("all");
  const [activeState, setActiveState] = useState<number | null>(null);
  const animate = useChartMotion();

  if (!data) {
    return <div className="overview">
      <div className="ov-context"><span><span className="ov-context-mark" />基础设施概况</span><span className="ov-snapshot">{error ?? "正在加载台账、网段规划与审计数据…"}</span></div>
      {error && <div className="ov-load-error">
        <span>{error}</span>
        <button onClick={reload}><RefreshCw size={12} />重新加载</button>
      </div>}
    </div>;
  }

  const states = [
    { name: "开机", value: data.power.running },
    { name: "关机", value: data.power.stopped },
    { name: "未知", value: data.power.unseen },
  ];
  const selectedState = activeState === null ? null : states[activeState];
  const runningRate = pct(data.power.running, data.power.total);
  const g = data.growth;
  const growthSeries = g.days.map((p) => ({ time: dayLabel(p.day), value: p.total }));
  const known = g.days.filter((p) => p.total !== null);
  const yMax = Math.max(100, Math.ceil((Math.max(0, ...known.map((p) => p.total ?? 0)) * 1.12) / 50) * 50);
  const yTicks = Array.from({ length: yMax / 50 + 1 }, (_, i) => i * 50);
  const xTicks = known.length ? [dayLabel(known[0].day), dayLabel(known[Math.floor(known.length / 2)].day), dayLabel(known[known.length - 1].day)] : [];
  const envs = labeledEnvs(data.environments);
  const prod = data.environments.find((e) => e.key === "prod");
  const addr = data.addresses;
  const netLabel = g.net >= 0 ? `+${g.net}` : `${g.net}`;
  const powerNote = `${data.power.unseen_note}。三档互斥，合计 ${data.power.total} 台，为台账行数减去已回收的机器（已回收只留痕，不再纳管）。`;

  return <div className="overview">
    <div className="ov-context"><span><span className="ov-context-mark" />基础设施概况</span><span className="ov-snapshot">统计时间 {data.sampled_at}<Help>本页数据来自 GET /api/overview，与虚拟机台账、网段规划页同一口径。资源运行态势面板为演示数据，面板内已单独标注。</Help></span></div>

    <section className="ov-kpis" aria-label="全局资产规模">
      <button className="ov-kpi ov-kpi-primary" onClick={() => onGo("ledger")}><span className="ov-kpi-label"><Layers3 size={16} />纳管虚拟机<ArrowUpRight size={15} /></span><strong>{fmt(data.assets)}<small>台</small></strong><span className="ov-kpi-detail">{g.start_total === null ? <><span className="ov-change"><ArrowUpRight size={12} />{netLabel}</span>近 {g.window_days} 天审计记录未覆盖完整区间</> : <><span className="ov-change"><ArrowUpRight size={12} />{netLabel}</span>较 {g.window_days} 天前净增长</>}</span></button>
      <button className="ov-kpi" onClick={() => onGo("physicalhosts")}><span className="ov-kpi-label"><Server size={16} />物理节点</span><strong>{data.nodes.total}<small>台</small></strong><span className="ov-kpi-detail"><i className="ov-dot ov-dot-online" />{data.nodes.seen} 台最近同步确认<span className="ov-mini-divider" />{data.nodes.sources} 个数据源</span></button>
      <button className="ov-kpi" onClick={() => onGo("segments")}><span className="ov-kpi-label"><Network size={16} />规划网段</span><strong>{addr.segments}<small>个</small></strong><span className="ov-kpi-detail">{addr.groups.length} 类标签分类{addr.disabled_segments > 0 && <><span className="ov-mini-divider" />另有 {addr.disabled_segments} 条停用未计</>}</span></button>
      <button className="ov-kpi" onClick={() => onGo("ipscan")}><span className="ov-kpi-label"><HardDrive size={16} />已登记 IP</span><strong>{fmt(addr.registered)}<small>个</small></strong><span className="ov-kpi-detail">占规划地址空间 <b>{pct(addr.registered, addr.planned)}%</b>{addr.off_plan > 0 && <AppTooltip content="台账已登记，但未落在任何启用中的规划范围内：段外地址、静态保留或特殊 IP 移除项"><span><span className="ov-mini-divider" />另有 {addr.off_plan} 枚不在规划内</span></AppTooltip>}</span></button>
    </section>

    <div className="ov-primary-grid">
      <section className="ov-panel ov-resource-panel">
        <Heading title="资源运行态势" subtitle="从全局视角，观察计算与存储资源的使用情况" extra={<div className="ov-range" aria-label="趋势时间范围">{([['24h', '近 24 小时'], ['7d', '近 7 天']] as const).map(([key, label]) => <button key={key} aria-pressed={range === key} onClick={() => setRange(key)}>{label}</button>)}</div>} />
        {!data.resources_ready && <div className="ov-demo-note"><span className="ov-demo-chip">演示数据</span><span className="ov-demo-text">{data.resources_note}</span></div>}
        <div className="ov-resource-stats">
          <div><span><Cpu size={14} />CPU 使用率<Help>演示数据。接入后按各节点逻辑线程数加权，取同一时刻的聚合采样。</Help></span><strong>42.6<small>%</small></strong><p>768 线程总容量（演示）</p><div className="ov-stat-track"><i style={{width:'42.6%',background:'var(--ov-brand)'}} /></div></div>
          <div><span><MemoryStick size={14} />内存使用率<Help>演示数据。接入后按物理节点已用内存之和 / 内存总容量计算，不按虚拟机配置量统计。</Help></span><strong>64.8<small>%</small></strong><p>已用 1.94 / 3.00 TB（演示）</p><div className="ov-stat-track"><i style={{width:'64.8%',background:'var(--ov-secondary)'}} /></div></div>
          <div><span><HardDrive size={14} />存储使用率<Help>演示数据。接入后需识别共享存储与重复池，按底层存储去重统计，不直接累加各节点容量。</Help></span><strong>62.5<small>%</small></strong><p>已用 30.0 / 48.0 TB（演示）</p><div className="ov-stat-track"><i style={{width:'62.5%',background:'var(--ov-tertiary)'}} /></div></div>
        </div>
        <div className="ov-chart-toolbar"><span>使用率趋势 <span className="ov-chart-unit">/ %</span></span><div className="ov-series" aria-label="趋势指标"><button aria-pressed={series === 'all'} onClick={() => setSeries('all')}>全部</button><button aria-pressed={series === 'cpu'} onClick={() => setSeries(series === 'cpu' ? 'all' : 'cpu')}><i style={{background:'var(--ov-brand)'}} />CPU</button><button aria-pressed={series === 'memory'} onClick={() => setSeries(series === 'memory' ? 'all' : 'memory')}><i style={{background:'var(--ov-secondary)'}} />内存</button></div></div>
        <div className="ov-trend-chart" role="img" aria-label={`${range === '24h' ? '近24小时' : '近7天'}资源使用率演示趋势，最新 CPU 42.6%，内存 64.8%`}>
          <ResponsiveContainer width="100%" height="100%"><AreaChart data={resourceHistory[range]} margin={{top:12,right:12,bottom:0,left:-22}}>
            <defs><linearGradient id="ov-cpu-fill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stopColor="var(--ov-brand)" stopOpacity={.18}/><stop offset="100%" stopColor="var(--ov-brand)" stopOpacity={.01}/></linearGradient><linearGradient id="ov-memory-fill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stopColor="var(--ov-secondary)" stopOpacity={.12}/><stop offset="100%" stopColor="var(--ov-secondary)" stopOpacity={0}/></linearGradient></defs>
            <CartesianGrid vertical={false} stroke="var(--border)" strokeDasharray="3 5" />
            <XAxis dataKey="time" tick={{fontSize:10,fill:'var(--muted-foreground)'}} tickLine={false} axisLine={false} minTickGap={36} tickMargin={12} interval={range === '24h' ? 4 : 5} />
            <YAxis domain={[0,100]} ticks={[0,25,50,75,100]} tick={{fontSize:10,fill:'var(--muted-foreground)'}} axisLine={false} tickLine={false} />
            <Tooltip content={<ChartTip />} cursor={{stroke:'var(--muted-foreground)',strokeDasharray:'3 3'}} />
            {series !== 'cpu' && <Area name="内存" type="monotone" dataKey="memory" stroke="var(--ov-secondary)" fill="url(#ov-memory-fill)" strokeWidth={2} isAnimationActive={animate} animationDuration={650} activeDot={{r:4,stroke:'var(--card)',strokeWidth:2}} />}
            {series !== 'memory' && <Area name="CPU" type="monotone" dataKey="cpu" stroke="var(--ov-brand)" fill="url(#ov-cpu-fill)" strokeWidth={2.5} isAnimationActive={animate} animationDuration={650} activeDot={{r:4,stroke:'var(--card)',strokeWidth:2}} />}
          </AreaChart></ResponsiveContainer>
        </div>
        <div className="ov-panel-footer"><span>统计范围：台账上 {data.nodes.total} 个节点，最近同步 {data.nodes.last_sync_at ?? "暂无记录"}</span><button onClick={() => onGo('physicalhosts')}>物理机面板<ArrowUpRight size={12} /></button></div>
      </section>

      <section className="ov-panel ov-state-panel">
        <Heading title="资产运行分布" subtitle="纳管虚拟机的电源状态构成" extra={<Help>{powerNote}</Help>} />
        <div className="ov-donut" onMouseLeave={() => setActiveState(null)}>
          <ResponsiveContainer width="100%" height="100%"><PieChart><Pie data={states} dataKey="value" nameKey="name" innerRadius="73%" outerRadius="90%" startAngle={90} endAngle={-270} paddingAngle={3} stroke="none" cornerRadius={5} isAnimationActive={animate} animationDuration={750} onMouseEnter={(_,index) => setActiveState(index)}>{states.map((item,index) => <Cell key={item.name} fill={POWER_COLORS[index]} opacity={activeState === null || activeState === index ? 1 : .35} />)}</Pie></PieChart></ResponsiveContainer>
          <div className="ov-donut-label" aria-live="polite"><span>{selectedState ? selectedState.name : '开机占比'}</span><strong>{selectedState ? selectedState.value : runningRate}<small>{selectedState ? '台' : '%'}</small></strong><span>共 {data.power.total} 台虚拟机</span></div>
        </div>
        <div className="ov-state-legend">{states.map((item,index) => <button key={item.name} onMouseEnter={() => setActiveState(index)} onMouseLeave={() => setActiveState(null)} onFocus={() => setActiveState(index)} onBlur={() => setActiveState(null)} onClick={() => setActiveState(activeState === index ? null : index)} aria-pressed={activeState === index}><i className="ov-dot" style={{background:POWER_COLORS[index]}} /><span>{item.name}</span><b>{item.value}<small>台</small></b><em>{pct(item.value, data.power.total)}%</em></button>)}</div>
        <div className="ov-state-foot"><span><Check size={13} />最近同步确认</span><b>{data.nodes.seen} / {data.nodes.total}</b><span className="ov-state-foot-divider"/><span>数据源接入</span><b>{data.nodes.sources}</b></div>
      </section>
    </div>

    <div className="ov-secondary-grid">
      <section className="ov-panel ov-environments"><Heading title="资产环境分布" subtitle="各类资产标签的规模" extra={<Help>按台账登记的资产标签分组，每台虚拟机仅计入一档。未选择标签的机器不计入本面板。</Help>} />
        <div className="ov-environment-total"><strong>{envs.length}<small>类标签</small></strong><span>生产环境占比 <b>{pct(prod?.count ?? 0, data.assets)}%</b></span></div>
        <div className="ov-composition-bar" aria-label="资产标签构成比例">{envs.filter((e) => e.count > 0).map((item) => <AppTooltip key={item.label} content={`${item.label}：${item.count} 台，占 ${pct(item.count, data.assets)}%`}><button aria-label={`${item.label} ${item.count} 台`} style={{flex:item.count,background:envColor(item)}} /></AppTooltip>)}</div>
        <div className="ov-env-rows">{envs.map(item => <div key={item.label}><span><i className="ov-dot" style={{background:envColor(item)}} />{item.label}</span><div className="ov-env-track"><i style={{width:`${pct(item.count, data.assets)}%`,background:envColor(item)}} /></div><b>{item.count}<small>台</small></b></div>)}</div>
        <div className="ov-panel-footer"><span>统计口径：当前纳管 {data.assets} 台资产</span><button onClick={() => onGo('ledger')}>虚拟机台账<ArrowUpRight size={12}/></button></div>
      </section>

      <section className="ov-panel ov-growth-panel"><Heading title="资产规模变化" subtitle={`近 ${g.window_days} 天纳管虚拟机数量`} extra={<span className="ov-period">近 {g.window_days} 天</span>} />
        <div className="ov-growth-summary"><strong>{netLabel}<small>台净增</small></strong>{g.start_total === null ? <span>审计记录自 {g.covered_from ?? "—"} 起，未覆盖完整区间</span> : <span>较期初 <b>{g.net >= 0 ? "+" : ""}{pct(Math.abs(g.net), g.start_total)}%</b></span>}</div>
        <div className="ov-growth-chart" role="img" aria-label={`近${g.window_days}天纳管虚拟机由 ${g.start_total ?? "未知"} 台变为 ${g.end_total} 台，新增 ${g.added} 台，删除 ${g.removed} 台`}>
          <ResponsiveContainer width="100%" height="100%"><AreaChart data={growthSeries} margin={{left:-28,right:8,top:10,bottom:0}}><defs><linearGradient id="ov-growth-fill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stopColor="var(--ov-brand)" stopOpacity={.16}/><stop offset="100%" stopColor="var(--ov-brand)" stopOpacity={0}/></linearGradient></defs><CartesianGrid vertical={false} stroke="var(--border)" strokeDasharray="3 5"/><YAxis domain={[0,yMax]} ticks={yTicks} axisLine={false} tickLine={false} tick={{fontSize:9,fill:'var(--muted-foreground)'}}/><XAxis dataKey="time" ticks={xTicks} axisLine={false} tickLine={false} tickMargin={8} tick={{fontSize:9,fill:'var(--muted-foreground)'}}/><Tooltip content={<ChartTip unit=" 台"/>}/><Area type="monotone" dataKey="value" name="纳管虚拟机" stroke="var(--ov-brand)" fill="url(#ov-growth-fill)" strokeWidth={2.5} isAnimationActive={animate} animationDuration={650} connectNulls={false}/></AreaChart></ResponsiveContainer>
        </div>
        <div className="ov-growth-flow"><div><span><ArrowUpRight size={13}/>新增</span><b className="ov-flow-add">+{g.added}<small>台</small></b></div><div><span><ArrowDownLeft size={13}/>删除</span><b className="ov-flow-del">-{g.removed}<small>台</small></b></div></div>
      </section>

      <section className="ov-panel ov-network-panel"><Heading title="地址空间" subtitle="规划范围内的登记占用情况" extra={<Help>可分配 =（可分配区间 ∪ 特殊 IP 补录）− 移除项 − 网关，与网段规划页同一算式，按地址去重。「未登记」仅表示无台账占用，实际可用性以地址探测为准。</Help>} />
        <div className="ov-address-total"><strong>{fmt(addr.planned)}<small>个地址</small></strong><span>{addr.segments} 个启用网段{addr.disabled_segments > 0 ? ` · ${addr.disabled_segments} 条停用未计` : ""}</span></div>
        <div className="ov-address-breakdown"><span><i className="ov-dot" style={{background:'var(--ov-brand)'}}/>已登记 <b>{fmt(addr.registered)}</b></span><span><i className="ov-dot" style={{background:'var(--ov-soft-series)'}}/>未登记 <b>{fmt(addr.planned - addr.registered)}</b></span></div>
        <div className="ov-network-rows">{addr.groups.map(item => <div key={item.name}><div><span>{item.name}<small>{item.segments} 个网段</small></span><b>{item.planned > 0 ? pct(item.registered, item.planned) : "—"}{item.planned > 0 && <small>%</small>}</b></div><AppTooltip content={`${item.name}：已登记 ${item.registered} / 可分配 ${item.planned} 个地址`}><button className="ov-network-track" aria-label={`${item.name}：已登记 ${item.registered}，可分配 ${item.planned}`}><i style={{width:`${item.planned > 0 ? item.registered / item.planned * 100 : 0}%`}}/></button></AppTooltip></div>)}</div>
        <div className="ov-panel-footer"><span>{addr.free > 0 ? `剩余可分配 ${addr.free} 个，可用性以地址探测为准` : "规划范围内已无剩余可分配地址"}</span><button onClick={() => onGo('ipscan')}>地址探测<ArrowUpRight size={12}/></button></div>
      </section>
    </div>
  </div>;
}
