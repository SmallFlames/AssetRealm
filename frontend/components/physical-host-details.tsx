import { useRef, type ReactNode } from "react";
import { Activity, Cpu, HardDrive, Network } from "lucide-react";
import { AppTooltip } from "@/components/app-tooltip";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { NodeStatus, PoolMetric, ResourceMetric } from "@/components/physical-host-metrics";
import { clockOf, humanBytes, type NodeRow } from "@/lib/nodes";
import { readableNode, usagePercent } from "@/lib/physical-host-view";

function Spec({ label, children }: { label: string; children: ReactNode }) {
  return <div className="ph-spec"><dt>{label}</dt><dd>{children ?? "未读到"}</dd></div>;
}

function CpuHistory({ data }: { data: number[] }) {
  const history = data.filter(value => Number.isFinite(value) && value >= 0);
  if (history.length < 2) return <div className="ph-history-empty">暂无 CPU 趋势数据</div>;
  // A shared 0–100 scale avoids making a low-load host look as busy as a high-load host.
  const points = history.map((value, index) => `${index / (history.length - 1) * 600},${80 - Math.min(value, 100) * .8}`).join(" ");
  return <div className="ph-history">
    <span>100%</span>
    <svg viewBox="0 0 600 80" preserveAspectRatio="none" role="img" aria-label="近 24 小时 CPU 使用率趋势，纵轴 0 至 100%">
      {[0, 40, 80].map(y => <line key={y} x1="0" x2="600" y1={y} y2={y} className="ph-history-grid" />)}
      <polyline points={points} fill="none" stroke="var(--brand)" strokeWidth="2" vectorEffect="non-scaling-stroke" />
    </svg>
    <span>0%</span><div className="ph-history-axis"><span>24 小时前</span><span>最近采样</span></div>
  </div>;
}

export function PhysicalHostDetails({ node, onClose, restoreFocus }: {
  node: NodeRow; onClose: () => void; restoreFocus: () => void;
}) {
  const readable = readableNode(node);
  const heading = useRef<HTMLHeadingElement>(null);
  const nics = node.nics.filter(port => port.ntype === "eth" || port.ntype === "nic");
  const rootPct = readable ? usagePercent(node.rootfs_used, node.rootfs_total) : null;
  const rate = (value: number | null) => value === null ? "—" : `${value} Mbps`;
  return <Dialog open onOpenChange={open => { if (!open) onClose(); }}>
    <DialogContent className="ph-dialog ph-detail-dialog" onOpenAutoFocus={event => { event.preventDefault(); heading.current?.focus(); }} onCloseAutoFocus={event => { event.preventDefault(); restoreFocus(); }}>
      <DialogHeader>
        <DialogTitle ref={heading} tabIndex={-1}>主机详情 · {node.node ?? node.source_host_name}</DialogTitle>
        <DialogDescription>{node.source_host_name} · {node.api_addr}</DialogDescription>
      </DialogHeader>
      <div className="ph-dialog-body">
        <div className="ph-detail-meta"><NodeStatus node={node} /><span>采样 {clockOf(node.collected_at)}{node.from_cache ? " · 缓存快照" : ""}</span><span>{node.uptime_sec === null ? "运行时长未知" : `持续运行 ${Math.floor(node.uptime_sec / 86400)} 天`}</span></div>
        {node.error && <p className="ph-error" role="alert">{node.error}</p>}
        <section className="ph-detail-section">
          <h3><Cpu />硬件与系统</h3>
          <dl className="ph-spec-grid">
            <Spec label="CPU 型号">{node.cpu_model}</Spec><Spec label="整机型号">{node.hw_model ?? <AppTooltip content={node.hw_error || "未获取到整机型号"}><span tabIndex={0}>未读到</span></AppTooltip>}</Spec>
            <Spec label="插槽 / 核 / 线程">{`${node.cpu_sockets ?? "—"} 路 / ${node.cpu_cores ?? "—"} 核 / ${node.cpu_threads ?? "—"} 线程`}</Spec>
            <Spec label="内存容量">{humanBytes(node.mem_total)}</Spec>
            <Spec label="当前主频">{node.cpu_mhz ? `${node.cpu_mhz} MHz` : "未读到"}</Spec>
            <Spec label="Swap 已用 / 总计">{`${humanBytes(node.swap_used)} / ${humanBytes(node.swap_total)}`}</Spec>
            <Spec label="PVE 版本">{node.pve_version}</Spec><Spec label="内核版本">{node.kernel}</Spec>
          </dl>
        </section>
        <section className="ph-detail-section">
          <h3><Activity />CPU 近 24 小时<span>30 分钟均值</span></h3>
          <div className="ph-detail-meta"><span>当前使用率 {readable && node.cpu_pct !== null ? `${node.cpu_pct}%` : "—"}</span><span>负载（1 / 5 / 15 分钟）{node.loadavg?.join(" / ") ?? "未读到"}</span></div>
          <CpuHistory data={node.cpu_history} />
        </section>
        <section className="ph-detail-section">
          <h3><HardDrive />系统盘与全部存储</h3>
          <ResourceMetric label="系统盘使用率" value={rootPct} caption="系统盘" secondary={`${humanBytes(node.rootfs_used)} 已用 / ${humanBytes(node.rootfs_total)} 总计`} />
          <p className="ph-help">系统盘与部分存储可能共用底层磁盘，容量不合计。</p>
          <div className="ph-detail-pools">{node.storages.length ? [...node.storages].sort((a, b) => a.name.localeCompare(b.name)).map(pool => <PoolMetric key={pool.name} name={pool.name} pool={pool} readable={readable} />) : <p className="ph-help">本次未读到存储池。</p>}</div>
        </section>
        <section className="ph-detail-section">
          <h3><Network />网络与物理网口</h3>
          <div className="ph-detail-meta"><span>入站 {rate(node.netin_bps)}</span><span>出站 {rate(node.netout_bps)}</span><AppTooltip content="网络流量为最近约 1 分钟的采样均值，不是瞬时速率。"><span tabIndex={0}>近 1 分钟均值</span></AppTooltip></div>
          {nics.length ? <dl className="ph-nics">{nics.map(port => {
            const link = node.hw_links.find(item => item.iface === port.iface);
            return <div key={port.iface}><dt>{port.iface}</dt><dd>{port.active ? "已连接" : "未连接"}</dd><dd>{link?.up && link.speed_mbps !== null ? `${link.speed_mbps} Mbps` : "速率未读到"}</dd></div>;
          })}</dl> : <p className="ph-help">未读到物理网口信息。</p>}
          {node.hw_error && <p className="ph-help">硬件采集提示：{node.hw_error}</p>}
        </section>
      </div>
    </DialogContent>
  </Dialog>;
}
