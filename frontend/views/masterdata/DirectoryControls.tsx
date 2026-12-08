import { useEffect, useState, type ComponentProps, type ReactNode } from "react";
import { Check, ChevronLeft, ChevronRight, Search, ShieldCheck, Users, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { InputGroup, InputGroupAddon, InputGroupButton, InputGroupInput } from "@/components/ui/input-group";
import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { AppTooltip } from "@/components/app-tooltip";
import { Bone } from "@/components/skeleton";
import { cn } from "@/lib/utils";
import type { TeamRow, UserRow } from "@/lib/masterdata";

export const ALL = "__all__";

// Both hooks live in the page, so switching tabs does not reset filters or pagination.
export function useDirectoryView<T>(items: T[], matches: (item: T, query: string, filters: Record<string, string>) => boolean, initialPageSize: number) {
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [filters, setFilters] = useState<Record<string, string>>({});
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(initialPageSize);
  useEffect(() => {
    const timer = window.setTimeout(() => { setQuery(search.trim().toLowerCase()); setPage(1); }, 250);
    return () => window.clearTimeout(timer);
  }, [search]);
  const filtered = items.filter((item) => matches(item, query, filters));
  const totalPages = Math.max(1, Math.ceil(filtered.length / pageSize));
  const currentPage = Math.min(page, totalPages);
  // A successful deletion can remove the final page; retain the corrected page afterwards.
  useEffect(() => { setPage((value) => Math.min(value, totalPages)); }, [totalPages]);
  return {
    search, setSearch, filters, page: currentPage, pageSize, totalPages, total: filtered.length,
    rows: filtered.slice((currentPage - 1) * pageSize, currentPage * pageSize),
    setPage,
    setPageSize: (value: number) => { setPageSize(value); setPage(1); },
    setFilter: (key: string, value: string) => { setFilters((previous) => ({ ...previous, [key]: value })); setPage(1); },
    clear: () => { setSearch(""); setQuery(""); setFilters({}); setPage(1); },
    hasFilters: !!search.trim() || Object.values(filters).some((value) => value !== ALL),
  };
}

export function DirectoryStatistics({ users, teams, loading, unavailable }: { users: UserRow[]; teams: TeamRow[]; loading: boolean; unavailable: boolean }) {
  const metrics = [
    { label: "用户总数", value: users.length, icon: Users, tone: "users" },
    { label: "团队总数", value: teams.length, icon: ShieldCheck, tone: "teams" },
    { label: "启用用户", value: users.filter((user) => user.status === 1).length, icon: Check, tone: "enabled" },
  ];
  return <section className="directory-statistics" aria-label="平台用户与团队统计" aria-busy={loading}>
    {metrics.map(({ label, value, icon: Icon, tone }) => <Card className="directory-statistic" key={label}>
      <div className={cn("directory-statistic-icon", `directory-statistic-icon--${tone}`)} aria-hidden="true"><Icon /></div>
      <div className="directory-statistic-copy">
        <CardHeader><CardTitle>{label}</CardTitle></CardHeader>
        <CardContent>{loading ? <Bone className="h-8 w-12" /> : <span>{unavailable ? "—" : value}</span>}</CardContent>
      </div>
    </Card>)}
  </section>;
}

export function DirectorySearch({ value, onChange, placeholder }: { value: string; onChange: (value: string) => void; placeholder: string }) {
  return <InputGroup className="directory-search">
    <InputGroupAddon><Search aria-hidden="true" /></InputGroupAddon>
    <InputGroupInput aria-label={placeholder} value={value} onChange={(event) => onChange(event.target.value)} placeholder={placeholder} />
    {value && <InputGroupAddon align="inline-end"><InputGroupButton size="icon-xs" aria-label="清空搜索" onClick={() => onChange("")}><X /></InputGroupButton></InputGroupAddon>}
  </InputGroup>;
}

export function DirectoryFilter({ label, value, onChange, options }: { label: string; value: string; onChange: (value: string) => void; options: { value: string; label: string }[] }) {
  return <Select value={value} onValueChange={onChange}>
    <SelectTrigger className="directory-filter" aria-label={label}><SelectValue /></SelectTrigger>
    <SelectContent><SelectGroup>{options.map((option) => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectGroup></SelectContent>
  </Select>;
}

export function DirectoryPagination({ page, totalPages, total, pageSize, setPage, setPageSize }: {
  page: number; totalPages: number; total: number; pageSize: number;
  setPage: (page: number) => void; setPageSize: (size: number) => void;
}) {
  const pages = Array.from(new Set([1, page - 1, page, page + 1, totalPages])).filter((value) => value >= 1 && value <= totalPages).sort((a, b) => a - b);
  return <nav className="directory-pagination" aria-label="列表分页">
    <span className="directory-page-summary" aria-live="polite">共 {total} 条{total > 0 ? ` · 第 ${(page - 1) * pageSize + 1}–${Math.min(page * pageSize, total)} 条` : ""}</span>
    <div className="directory-page-controls">
      <DirectoryFilter label="每页条数" value={String(pageSize)} onChange={(value) => setPageSize(Number(value))} options={[5, 10, 20, 50].map((value) => ({ value: String(value), label: `${value} 条 / 页` }))} />
      <Button variant="outline" size="icon" aria-label="上一页" disabled={page === 1 || total === 0} onClick={() => setPage(page - 1)}><ChevronLeft /></Button>
      {pages.map((value, index) => <span className="directory-page-number" key={value}>
        {index > 0 && value - pages[index - 1] > 1 && <span className="directory-page-ellipsis">…</span>}
        <Button variant={value === page ? "default" : "outline"} size="icon" aria-label={`第 ${value} 页`} aria-current={value === page ? "page" : undefined} disabled={total === 0} onClick={() => setPage(value)}>{value}</Button>
      </span>)}
      <Button variant="outline" size="icon" aria-label="下一页" disabled={page === totalPages || total === 0} onClick={() => setPage(page + 1)}><ChevronRight /></Button>
      <span className="directory-page-total">共 {total === 0 ? 0 : totalPages} 页</span>
    </div>
  </nav>;
}

export function DirectoryAction({ title, children, className, ...props }: ComponentProps<typeof Button> & { title: string; children: ReactNode }) {
  return <AppTooltip content={title}><Button {...props} aria-label={props["aria-label"] || title} className={cn(className, "directory-row-action")}>{children}</Button></AppTooltip>;
}

export function DirectoryStatus({ status }: { status: number }) {
  return <Badge variant="outline" className={cn("directory-status", status === 1 ? "directory-status--enabled" : "directory-status--disabled")}>{status === 1 ? "启用" : "停用"}</Badge>;
}

export function loginTime(value: string | null) {
  if (!value) return "从未登录";
  // The API already formats local time; do not reinterpret it in the browser timezone.
  const match = value.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/);
  return match ? `${match[1]} ${match[2]}` : value;
}
