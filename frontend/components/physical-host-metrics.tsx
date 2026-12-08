import type { ReactNode } from "react";
import { AppTooltip } from "@/components/app-tooltip";
import { Badge } from "@/components/ui/badge";
import { humanBytes, type NodeRow, type StoragePool } from "@/lib/nodes";
import { poolAvailable, supportsVmDisks, usagePercent, validNumber } from "@/lib/physical-host-view";
import { cn } from "@/lib/utils";

export function UsageBar({ value, label }: { value: number | null; label: string }) {
  const pct = validNumber(value) ? value : null;
  return <div className={cn("ph-meter", pct === null && "ph-meter--unknown", pct !== null && pct >= 85 && "ph-meter--high", pct !== null && pct >= 70 && pct < 85 && "ph-meter--warn")}
    role="meter" aria-label={label} aria-valuemin={0} aria-valuemax={100}
    aria-valuenow={pct === null ? undefined : Math.min(pct, 100)} aria-valuetext={pct === null ? "暂无有效数据" : `已使用 ${pct}%`}>
    {pct !== null && <span style={{ width: `${Math.min(pct, 100)}%` }} />}
  </div>;
}

export function ResourceMetric({ value, label, primary, secondary, caption }: {
  value: number | null; label: string; primary?: ReactNode; secondary?: ReactNode; caption?: ReactNode;
}) {
  return <div className="ph-resource">
    <div className="ph-resource-value"><strong>{primary ?? (value === null ? "—" : `${value}%`)}</strong>
      <span className={cn(value !== null && value >= 85 && "ph-resource-caption--high")}>{caption ?? (value !== null && value >= 85 ? "占用偏高" : "")}</span></div>
    <UsageBar value={value} label={label} />
    <div className="ph-resource-sub">{secondary ?? "暂无有效数据"}</div>
  </div>;
}

export function PoolMetric({ pool, name, readable = true }: { pool?: StoragePool; name: string; readable?: boolean }) {
  const pct = pool && readable && pool.active && pool.enabled ? usagePercent(pool.used_bytes, pool.total_bytes) : null;
  const free = pool && readable ? poolAvailable(pool) : null;
  const state = !pool ? "本次未读到" : !pool.enabled ? "已禁用" : !pool.active ? "未激活" : !readable ? "指标不可用" : !pool.total_bytes ? "容量未知" : "";
  return <div className="ph-pool">
    <div className="ph-pool-heading">
      <AppTooltip content={pool ? `${name} · ${pool.stype} · 内容：${pool.content || "未提供"}` : `${name}：已关注，但本次采样未返回该存储`}>
        <span className="ph-pool-name truncate" tabIndex={0}>{name}</span>
      </AppTooltip>
      <span className="ph-pool-type">{pool?.stype}</span>
      {pool && !supportsVmDisks(pool) && <span className="ph-pool-purpose">非虚拟磁盘</span>}
      <span className="ph-pool-percent">{state || (pct === null ? "—" : `${pct}%`)}</span>
    </div>
    <UsageBar value={pct} label={`${name} 存储使用率`} />
    <div className="ph-pool-capacity"><span>剩余 <strong>{humanBytes(free)}</strong></span><span>总计 {humanBytes(pool?.total_bytes || null)}</span></div>
  </div>;
}

export function NodeStatus({ node }: { node: NodeRow }) {
  const online = !!node.node && node.node_status === "online";
  const label = node.error ? "采集异常" : online ? "在线" : node.node ? "离线"
    : node.host_status === "disabled" ? "已停用" : node.host_status === "unverified" ? "未验证" : "未读到节点";
  return <Badge variant="outline" className={cn("ph-status", online && !node.error && "ph-status--online", node.error && "ph-status--error")}>
    <span aria-hidden="true" />{label}
  </Badge>;
}
