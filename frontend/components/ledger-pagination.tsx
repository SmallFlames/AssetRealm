import { useEffect, useState } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { AppSelect } from "@/components/app-select";

export function LedgerPagination({ page, pages, size, total, setPage, setSize }: {
  page: number; pages: number; size: number; total: number;
  setPage: (page: number) => void; setSize: (size: number) => void;
}) {
  const [jump, setJump] = useState(String(page));
  useEffect(() => setJump(String(page)), [page]);
  const numbers = [...new Set([1, page - 1, page, page + 1, pages])].filter(n => n >= 1 && n <= pages).sort((a, b) => a - b);
  return <nav className="ledger-pagination" aria-label="台账分页">
    <span aria-live="polite">共 {total.toLocaleString()} 条{total > 0 ? ` · 第 ${(page - 1) * size + 1}–${Math.min(page * size, total)} 条` : ""}</span>
    <div className="ledger-page-controls">
      <AppSelect label="每页条数" value={String(size)} onChange={v => setSize(Number(v))} options={[20, 50, 100, 200].map(n => ({ value: String(n), label: `${n} 条 / 页` }))} />
      <Button variant="outline" size="icon-sm" aria-label="上一页" disabled={page <= 1 || !total} onClick={() => setPage(page - 1)}><ChevronLeft /></Button>
      {numbers.map((n, i) => <span key={n} className="ledger-page-number">{i > 0 && n - numbers[i - 1] > 1 && <span aria-hidden="true">…</span>}<Button variant={n === page ? "default" : "outline"} size="icon-sm" aria-label={`第 ${n} 页`} aria-current={n === page ? "page" : undefined} disabled={!total} onClick={() => setPage(n)}>{n}</Button></span>)}
      <Button variant="outline" size="icon-sm" aria-label="下一页" disabled={page >= pages || !total} onClick={() => setPage(page + 1)}><ChevronRight /></Button>
      <span>共 {total ? pages : 0} 页</span>
      {pages > 5 && <form className="ledger-page-jump" onSubmit={e => {
        e.preventDefault();
        const value = Number(jump);
        if (Number.isInteger(value) && value >= 1 && value <= pages) setPage(value);
      }}><Input aria-label="跳转页码" type="number" min={1} max={pages} required value={jump} onChange={e => setJump(e.target.value)} /><Button type="submit" variant="outline" size="sm">跳转</Button></form>}
    </div>
  </nav>;
}
