import { useEffect, useState, type ReactNode } from "react";
import { Activity, ChevronLeft, ChevronRight, Search, X, type LucideIcon } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { InputGroup, InputGroupAddon, InputGroupButton, InputGroupInput } from "@/components/ui/input-group";
import { AppSelect } from "@/components/app-select";
import { Bone } from "@/components/skeleton";
import { cn } from "@/lib/utils";
import { useImeSafeInput } from "@/lib/route-state";
import { AppTooltip as NetworkTooltip } from "@/components/app-tooltip";
export { AppTooltip as NetworkTooltip } from "@/components/app-tooltip";
import { segColorHex } from "@/lib/segColor";
import "@/views/network.css";

type Metric = { label: string; value: number | string; detail?: string; icon: LucideIcon; tone?: "brand" | "positive" | "warning" | "danger" | "neutral" };

export function networkTagStyle(color: string | null | undefined): React.CSSProperties {
  const hex = segColorHex(color);
  return { "--network-tag-color": hex, backgroundColor: `color-mix(in srgb, ${hex} 12%, var(--card))`, borderColor: `color-mix(in srgb, ${hex} 40%, var(--border))`, color: `color-mix(in srgb, ${hex} 24%, var(--foreground))` } as React.CSSProperties;
}

export function NetworkTag({ color, children }: { color?: string | null; children: string }) {
  return <NetworkTooltip content={children}><span tabIndex={0} className="network-tag" style={networkTagStyle(color)}><span className="network-tag-dot" aria-hidden="true" /><span className="truncate">{children}</span></span></NetworkTooltip>;
}

export function NetworkOverview({ title, metrics, loading, unavailable, children }: { title: string; metrics: Metric[]; loading: boolean; unavailable?: boolean; children?: ReactNode }) {
  return <Card className="network-overview" aria-busy={loading}>
    <CardHeader className="network-overview-heading"><Activity aria-hidden="true" /><CardTitle>{title}</CardTitle><span>{loading ? "正在加载" : unavailable ? "数据暂不可用" : "实时统计"}</span>{children}</CardHeader>
    <CardContent className="network-metrics" style={{ "--metric-count": metrics.length } as React.CSSProperties}>
      {metrics.map(({ label, value, detail, icon: Icon, tone = "brand" }) => <div className="network-metric" key={label}>
        <span className={cn("network-metric-icon", `network-tone-${tone}`)} aria-hidden="true"><Icon /></span>
        <div className="network-metric-copy"><strong>{loading ? <Bone className="h-8 w-16" /> : unavailable ? "—" : typeof value === "number" ? value.toLocaleString() : value}</strong><span>{label}</span><small>{detail}</small></div>
      </div>)}
    </CardContent>
  </Card>;
}

export function NetworkHeading({ title, description, icon: Icon, children }: { title: string; description?: string; icon: LucideIcon; children?: ReactNode }) {
  return <div className="network-panel-heading"><div className="network-heading-copy"><span className="network-heading-icon"><Icon aria-hidden="true" /></span><div><h2>{title}</h2>{description && <p>{description}</p>}</div></div>{children}</div>;
}

export function NetworkSearch({ value, onChange, placeholder }: { value: string; onChange: (value: string) => void; placeholder: string }) {
  const ime = useImeSafeInput(value, onChange);
  return <InputGroup className="network-search"><InputGroupAddon><Search aria-hidden="true" /></InputGroupAddon><InputGroupInput aria-label={placeholder} placeholder={placeholder} {...ime} />{ime.value && <InputGroupAddon align="inline-end"><InputGroupButton size="icon-xs" aria-label="清空搜索" onClick={() => onChange("")}><X /></InputGroupButton></InputGroupAddon>}</InputGroup>;
}

export function NetworkFilter({ label, value, onChange, options }: { label: string; value: string; onChange: (value: string) => void; options: { value: string; label: string }[] }) {
  return <AppSelect label={label} value={value} onChange={onChange} options={options} />;
}

// Pagination is presentation-only. Always slice complete records before expanding grouped rows.
export function useNetworkPage<T>(rows: T[], resetKey: string, initialSize = 10) {
  const [state, setState] = useState({ page: 1, size: initialSize, key: resetKey });
  const pages = Math.max(1, Math.ceil(rows.length / state.size));
  const page = state.key === resetKey ? Math.min(state.page, pages) : 1;
  useEffect(() => { setState(previous => previous.key !== resetKey ? { ...previous, page: 1, key: resetKey } : previous.page > pages ? { ...previous, page: pages } : previous); }, [resetKey, pages]);
  return { page, pages, size: state.size, total: rows.length, rows: rows.slice((page - 1) * state.size, page * state.size),
    setPage: (next: number) => setState({ ...state, page: next, key: resetKey }),
    setSize: (size: number) => setState({ page: 1, size, key: resetKey }) };
}

export function NetworkPagination({ page, pages, size, total, setPage, setSize }: ReturnType<typeof useNetworkPage>) {
  return <nav className="network-pagination" aria-label="列表分页"><span aria-live="polite">共 {total} 条{total ? ` · 第 ${(page - 1) * size + 1}–${Math.min(page * size, total)} 条` : ""}</span><div><NetworkFilter label="每页条数" value={String(size)} onChange={v => setSize(Number(v))} options={[10, 20, 50].map(n => ({ value: String(n), label: `${n} 条 / 页` }))} /><Button variant="outline" size="icon-sm" aria-label="上一页" disabled={page <= 1 || !total} onClick={() => setPage(page - 1)}><ChevronLeft /></Button><span className="network-page-number">{total ? page : 0} / {total ? pages : 0}</span><Button variant="outline" size="icon-sm" aria-label="下一页" disabled={page >= pages || !total} onClick={() => setPage(page + 1)}><ChevronRight /></Button></div></nav>;
}

export function NetworkEmpty({ title, detail, children }: { title: string; detail: string; children?: ReactNode }) {
  return <div className="network-empty"><Search aria-hidden="true" /><strong>{title}</strong><p>{detail}</p>{children}</div>;
}

export function NetworkUsage({ used, total, free }: { used: number; total: number; free: number }) {
  const percent = total > 0 ? Math.max(0, Math.min(100, used / total * 100)) : 0;
  return <div className={cn("network-usage", total > 0 && free === 0 && "network-usage-full")}><div><span><b>{used.toLocaleString()}</b> / {total.toLocaleString()}</span><small>可用 {free.toLocaleString()}</small></div><div className="network-usage-track" role="meter" aria-label="地址占用率" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(percent)}><span style={{ width: `${percent}%` }} /></div></div>;
}
