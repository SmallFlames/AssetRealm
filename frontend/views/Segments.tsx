import { useCallback, useEffect, useMemo, useState } from "react";
import { useRouteQuery } from "@/lib/route-state";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { NetworkOverview, NetworkHeading, NetworkSearch, NetworkFilter, NetworkPagination, NetworkEmpty, NetworkUsage, useNetworkPage, networkTagStyle, NetworkTag, NetworkTooltip } from "@/components/network-ui";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { EntityPicker, FieldError, ToastHost, useToast, type PickerOption } from "@/components/bits";
import { Sweep, TableSkeleton } from "@/components/skeleton";
import { ApiError } from "@/lib/client";
import { loadSession } from "@/lib/auth";
import { fetchHosts, type HostRow, type HostStatus } from "@/lib/pvehosts";
import {
  createSegment,
  deleteSegment,
  fetchSegments,
  saveIpOverrides,
  setSegmentEnabled,
  updateSegment,
  type SegmentPayload,
  type SegmentRow,
} from "@/lib/segments";
import { Check, Loader2, Map, SquarePen, Plus, Trash2, X, Network, Database, ChartNoAxesCombined, Layers3, RotateCcw, CircleAlert } from "lucide-react";
import { StatusActionIcon } from "@/components/status-action-icon";
import { SEG_COLORS, segColorHex } from "@/lib/segColor";
import { ColorPicker } from "@/components/color-picker";
import { cn } from "@/lib/utils";

const actionBtn = "h-7 px-2 text-xs";
const headCell = "text-[11px] font-semibold uppercase tracking-wide text-slate-500";
const NO_NODE = "__none__";
// 逗号与空格只当输入时的分隔符（粘贴一整串进来也能一枚枚认出来），落成 token 之后
// 框里存的、发出去的就是一枚枚地址——和后端 `segments._override_tokens` 同一条规矩。
const SPLIT_RE = /[，,;；\s]+/;
const QUAD_RE = /^\d{1,3}(\.\d{1,3}){3}$/;
const HOST_STATE: Record<HostStatus, string> = {
  connected: "已连接",
  failed: "连接失败",
  unverified: "未验证",
  disabled: "已停用",
};
// 与后端 segments.py 的栏位规则一致（改一边必须同步另一边）：说明 255 就是列宽；
// 标签按"汉字算 2、其他算 1"计宽，封顶 20，即 10 个汉字或 20 个 ASCII。
const NOTE_MAX = 255;
const LABEL_MAX = 20;
const LABEL_RE = /^[一-鿿A-Za-z0-9_-]+$/;
const labelWidth = (s: string) =>
  [...s].reduce((n, c) => n + ((c.codePointAt(0) ?? 0) > 0x2e80 ? 2 : 1), 0);

interface Form {
  cidr: string;
  vlan: string;
  gateway: string;
  allocStart: string;
  allocEnd: string;
  purpose: string;
  color: string;
  nodeHint: string;
  note: string;
}

const EMPTY: Form = {
  cidr: "",
  vlan: "",
  gateway: "",
  allocStart: "",
  allocEnd: "",
  purpose: "",
  color: segColorHex(null),
  nodeHint: "",
  note: "",
};

// CIDR / 网关 / 可分配范围的合法性由后端用 ipaddress 判定，前端只拦空值、标签格式与栏位长度
function validate(form: Form): Partial<Record<keyof Form, string>> {
  const errs: Partial<Record<keyof Form, string>> = {};
  const label = form.purpose.trim();
  if (!form.cidr.trim()) errs.cidr = "请填写网段 CIDR，例如 192.0.2.0/24";
  if (label && !LABEL_RE.test(label)) errs.purpose = "标签只能用中文、字母、数字与中划线/下划线，不含空格";
  else if (labelWidth(label) > LABEL_MAX) errs.purpose = `标签最多 ${LABEL_MAX} 个字符（汉字按 2 个算）`;
  if (form.note.trim().length > NOTE_MAX) errs.note = `说明最多 ${NOTE_MAX} 字`;
  return errs;
}

function toPayload(form: Form): SegmentPayload {
  const vlan = form.vlan.trim();
  return {
    cidr: form.cidr.trim(),
    vlan_id: vlan ? Number(vlan) : null,
    gateway: form.gateway.trim() || null,
    alloc_start: form.allocStart.trim() || null,
    alloc_end: form.allocEnd.trim() || null,
    purpose: form.purpose.trim() || null,
    color: segColorHex(form.color),
    node_hint: form.nodeHint.trim() || null,
    note: form.note.trim() || null,
  };
}

function toForm(seg: SegmentRow): Form {
  return {
    cidr: seg.cidr,
    vlan: seg.vlan_id == null ? "" : String(seg.vlan_id),
    gateway: seg.gateway ?? "",
    allocStart: seg.alloc_start ?? "",
    allocEnd: seg.alloc_end ?? "",
    purpose: seg.purpose ?? "",
    color: segColorHex(seg.color),
    nodeHint: seg.node_hint ?? "",
    note: seg.note ?? "",
  };
}

/** 一枚 token 输入框：敲进来或粘贴进来的地址落成带 × 的 token，× 只摘这一枚。
 *  容器靠 `min-h-9` + `flex-wrap` 长高，不内滚也不裁切——清单看不见就等于没登记。 */
function TokenInput({
  id,
  label,
  placeholder,
  values,
  chip,
  onChange,
}: {
  id: string;
  label: string;
  placeholder: string;
  values: string[];
  /** 补录那一份描这条规划的配色（与列表页标签同一只 `chipStyle` 出口）；移除给 undefined = 中性灰 */
  chip?: React.CSSProperties;
  onChange: (next: string[]) => void;
}) {
  const [draft, setDraft] = useState("");

  // 逗号只在这里当分隔符：拆完就是一枚一枚，落进框里之后没有"逗号"这回事
  const commit = (raw: string) => {
    const parts = raw.split(SPLIT_RE).map((s) => s.trim()).filter(Boolean);
    if (!parts.length) return;
    const seen = new Set(values);
    const next = [...values];
    for (const p of parts) if (!seen.has(p)) { seen.add(p); next.push(p); }
    onChange(next);
    setDraft("");
  };

  return (
    <div className="space-y-1.5">
      <Label htmlFor={id} className="text-xs">{label}</Label>
      <div
        data-input-frame
        className="flex min-h-9 flex-wrap items-center gap-1.5 rounded-md border border-input bg-transparent px-2.5 py-1 shadow-xs transition-[color,box-shadow]"
        onClick={() => document.getElementById(id)?.focus()}
      >
        {values.map((v, i) => (
          <NetworkTooltip key={v} content={`取消 ${v}`}><button
            type="button"
            aria-label={`取消 ${v}`}
            onClick={() => onChange(values.filter((_, j) => j !== i))}
            style={chip}
            className={cn(
              "flex h-6 items-center gap-1 rounded-full border py-0 pl-2 pr-1.5 text-[11px] hover:opacity-80",
              !chip && "border-slate-200 text-slate-600"
            )}
          >
            <span className="font-mono">{v}</span>
            <X className="h-3 w-3 shrink-0" />
          </button></NetworkTooltip>
        ))}
        <input
          id={id}
          className="h-6 min-w-24 flex-1 bg-transparent text-xs outline-none"
          placeholder={values.length ? "" : placeholder}
          value={draft}
          onChange={(e) => {
            const v = e.target.value;
            if (SPLIT_RE.test(v)) commit(v);
            else setDraft(v);
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              commit(draft);
            } else if (e.key === "Backspace" && !draft && values.length) {
              onChange(values.slice(0, -1));
            }
          }}
          onBlur={() => commit(draft)}
        />
      </div>
    </div>
  );
}

// 上一次读回的规划清单留在模块里：再进这页先摊缓存、后台静默刷新，不再摆骨架
let segCache: SegmentRow[] | null = null;

export default function Segments() {
  const isAdmin = loadSession()?.role === "admin";
  const [segments, setSegments] = useState<SegmentRow[]>(segCache ?? []);
  const [loading, setLoading] = useState(segCache === null);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // 启停只锁那一行：整页一个 busy 会把每一行的按钮一起置灰，看着像全表刷了一遍
  const [busyId, setBusyId] = useState<number | null>(null);
  const { params, update: updateRoute } = useRouteQuery();
  const query = params.get("q") ?? "";
  const setQuery = (value: string) => updateRoute({ q: value });
  const statusFilter = ["0", "1"].includes(params.get("status") ?? "") ? params.get("status")! : "all";
  const setStatusFilter = (value: string) => updateRoute({ status: value === "all" ? null : value });
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<SegmentRow | null>(null);
  const [form, setForm] = useState<Form>(EMPTY);
  const [errs, setErrs] = useState<Partial<Record<keyof Form, string>>>({});
  const [toDelete, setToDelete] = useState<SegmentRow | null>(null);
  // 特殊 IP 的清单摊在另一只小弹窗里：主弹窗只多一行入口，补录几十枚也不该把它撑大
  const [ovOpen, setOvOpen] = useState(false);
  const [ovSeg, setOvSeg] = useState<SegmentRow | null>(null);
  const [ovAdded, setOvAdded] = useState<string[]>([]);
  const [ovRemoved, setOvRemoved] = useState<string[]>([]);
  const [ovBusy, setOvBusy] = useState(false);
  const [ovErr, setOvErr] = useState<string | null>(null);
  const [hosts, setHosts] = useState<HostRow[]>([]);
  const [hostsErr, setHostsErr] = useState<string | null>(null);
  const [hostsLoading, setHostsLoading] = useState(false);
  const { items: toasts, show, dismiss } = useToast();

  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const data = await fetchSegments();
      segCache = data;
      setSegments(data);
      if (!silent) setLoadErr(null);
    } catch (e) {
      if (silent) throw e;
      setLoadErr(e instanceof Error ? e.message : "数据加载失败");
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    load(segCache !== null).catch(() => undefined);
  }, [load]);

  // 主要服务节点的候选来自"主机接入"的数据源清单：每次开弹窗重新拉，刚接入的节点不该等刷新页面才出现
  useEffect(() => {
    if (!open) return;
    setHostsLoading(true);
    fetchHosts()
      .then((hs) => {
        setHosts(hs);
        setHostsErr(null);
      })
      .catch((e) => setHostsErr(e instanceof ApiError ? e.message : "数据源清单加载失败"))
      .finally(() => setHostsLoading(false));
  }, [open]);

  const nodeOptions: PickerOption[] = [
    { value: NO_NODE, label: "不限节点", keywords: "不限 none 无 全部" },
    ...hosts
      .filter((h) => h.status !== "disabled" || h.name === form.nodeHint)
      .map((h) => ({
        value: h.name,
        label: h.name,
        sub: h.api_addr,
        hint: `${HOST_STATE[h.status]} · ${h.vm_count} 台`,
        keywords: `${h.name} ${h.api_addr}`,
      })),
  ];
  // 手工填过的、或数据源已删掉的节点必须留在候选里，否则编辑会把原值静默吞成"不限节点"
  if (form.nodeHint && !nodeOptions.some((o) => o.value === form.nodeHint)) {
    nodeOptions.push({
      value: form.nodeHint,
      label: form.nodeHint,
      hint: hostsLoading ? undefined : "不在数据源",
      keywords: form.nodeHint,
    });
  }

  const totals = useMemo(
    () =>
      segments.reduce(
        (acc, s) => ({
          allocatable: acc.allocatable + s.allocatable,
          used: acc.used + s.used,
          free: acc.free + s.free,
        }),
        { allocatable: 0, used: 0, free: 0 }
      ),
    [segments]
  );
  const filteredSegments = useMemo(() => {
    const term = query.trim().toLowerCase();
    return segments.filter(s => (statusFilter === "all" || String(s.status) === statusFilter) &&
      [s.cidr, s.purpose, s.node_hint, s.gateway, s.vlan_id, s.note].some(v => String(v ?? "").toLowerCase().includes(term)));
  }, [segments, query, statusFilter]);
  const segmentPage = useNetworkPage(filteredSegments, `${query}|${statusFilter}`);
  const enabledCount = segments.filter(s => s.status === 1).length;

  const set = (k: keyof Form, v: string) => {
    setForm((f) => ({ ...f, [k]: v }));
    setErrs((e) => ({ ...e, [k]: undefined }));
  };

  // 刚在小弹窗里存过就用那份回读，让主弹窗这一行的数字跟着真实走；否则读列表里那条记录
  const ovRow = ovSeg?.id === editing?.id ? ovSeg : editing;
  const ovText = !editing
    ? "先登记网段，再补录"
    : ovRow && (ovRow.added_ips.length || ovRow.removed_ips.length)
      ? `补录 ${ovRow.added_ips.length} 枚 · 移除 ${ovRow.removed_ips.length} 枚`
      : "暂无";

  const openDialog = (seg?: SegmentRow) => {
    setEditing(seg ?? null);
    setForm(seg ? toForm(seg) : EMPTY);
    setErrs({});
    setOpen(true);
  };

  async function save() {
    const found = validate(form);
    setErrs(found);
    if (Object.values(found).some(Boolean)) return;
    const payload = toPayload(form);
    setBusy(true);
    try {
      await (editing ? updateSegment(editing.id, payload) : createSegment(payload));
      await load(true);
      show("ok", editing ? "网段规划已更新" : "网段已登记");
      setOpen(false);
    } catch (e) {
      const detail = e instanceof ApiError ? e.message : "保存失败，请稍后重试";
      show("err", detail);
      // 后端一句中文已经指名了出错的地方，能对上栏位的就落回栏位，对不上只留提示条
      if (e instanceof ApiError && (e.status === 409 || e.status === 422)) {
        const field: keyof Form | null = /CIDR|前缀|网段地址/.test(detail)
          ? "cidr"
          : /^网关/.test(detail)
            ? "gateway"
            : /标签/.test(detail)
              ? "purpose"
              : /可分配|起始|结束/.test(detail)
                ? "allocStart"
                : null;
        if (field) setErrs({ [field]: detail } as Partial<Record<keyof Form, string>>);
      }
    } finally {
      setBusy(false);
    }
  }

  async function onToggle(seg: SegmentRow) {
    setBusyId(seg.id);
    try {
      await setSegmentEnabled(seg.id, seg.status !== 1);
      await load(true);
      show("ok", seg.status === 1 ? `已停用 ${seg.cidr}` : `已启用 ${seg.cidr}`);
    } catch (e) {
      show("err", e instanceof ApiError ? e.message : "操作失败，请稍后重试");
    } finally {
      setBusyId(null);
    }
  }

  async function onDelete(seg: SegmentRow) {
    setBusy(true);
    try {
      await deleteSegment(seg.id);
      await load(true);
      show("ok", `已删除 ${seg.cidr}`);
      setToDelete(null);
    } catch (e) {
      show("err", e instanceof ApiError ? e.message : "删除失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  }

  // 小弹窗每次从列表里那条记录重新取底稿：编辑到一半的主表单没保存，不该把它的地址一起写进库
  function openOverrides(seg: SegmentRow) {
    setOvSeg(seg);
    setOvAdded(seg.added_ips);
    setOvRemoved(seg.removed_ips);
    setOvErr(null);
    setOvOpen(true);
  }

  async function saveOverrides() {
    if (!ovSeg) return;
    const bad = [...ovAdded, ...ovRemoved].find((v) => !QUAD_RE.test(v));
    if (bad) {
      setOvErr(`「${bad}」不像一枚 IPv4 地址，请改成 192.0.2.20 这样的写法`);
      return;
    }
    setOvBusy(true);
    try {
      const row = await saveIpOverrides(ovSeg.id, ovAdded, ovRemoved);
      setOvSeg(row);
      setOvErr(null);
      await load(true);
      show("ok", `特殊 IP 已保存（${row.cidr}）`);
      setOvOpen(false);
    } catch (e) {
      // 后端那句中文已经点名是哪一枚、为什么不行，就让它说在这一栏下面，不另开一条重复的话
      setOvErr(e instanceof ApiError ? e.message : "保存失败，请稍后重试");
    } finally {
      setOvBusy(false);
    }
  }

  return (
    <div data-ui-surface="segments" className="network-page">
      <NetworkOverview title="网段资源概览" loading={loading && segments.length === 0} unavailable={!!loadErr && !segments.length} metrics={[
        { label: "规划网段", value: segments.length, detail: `启用 ${enabledCount} · 停用 ${segments.length - enabledCount}`, icon: Layers3 },
        { label: "可分配 IP", value: totals.allocatable, detail: "全部规划范围合计", icon: Network, tone: "neutral" },
        { label: "台账占用", value: totals.used, detail: "按虚拟机台账统计", icon: Database, tone: "warning" },
        { label: "剩余可分", value: totals.free, detail: "可分配范围内空闲", icon: ChartNoAxesCombined, tone: "positive" },
      ]} />

      {loadErr && (
        <div role="alert" className="network-notice network-notice--error">
          <CircleAlert />
          <span>请求失败（{loadErr}）</span>
          <Button variant="outline" size="sm" className={actionBtn} onClick={() => load()}>
            重试
          </Button>
        </div>
      )}

      <Card className={cn("network-panel", loading && segments.length === 0 && "relative overflow-hidden")}>
        <NetworkHeading title="网段清单" description="统一维护地址范围、标签与服务节点" icon={Map}>
          {isAdmin && (
            <Button size="sm" onClick={() => openDialog()}>
              <Plus data-icon="inline-start" /> 新增网段
            </Button>
          )}
        </NetworkHeading>
        <div className="network-toolbar">
          <NetworkSearch value={query} onChange={setQuery} placeholder="搜索 CIDR、标签、VLAN 或服务节点" />
          <NetworkFilter label="网段状态" value={statusFilter} onChange={setStatusFilter} options={[{ value: "all", label: "全部状态" }, { value: "1", label: "启用" }, { value: "0", label: "停用" }]} />
          {(query || statusFilter !== "all") && <Button variant="ghost" size="sm" onClick={() => { setQuery(""); setStatusFilter("all"); }}><RotateCcw data-icon="inline-start" />重置</Button>}
          <div className="network-toolbar-end"><span>共 {filteredSegments.length} 条</span></div>
        </div>
        <CardContent className="p-0">
          <Table className={cn("network-table network-segments-table", !loading && !filteredSegments.length && "network-table-empty")}>
            <TableHeader>
              <TableRow className="bg-slate-50">
                <TableHead className={`${headCell} w-10`}>序号</TableHead>
                <TableHead className={headCell}>网段 / 说明</TableHead>
                <TableHead className={headCell}>标签分类</TableHead>
                <TableHead className={headCell}>网络配置</TableHead>
                <TableHead className={headCell}>服务节点</TableHead>
                <TableHead className={headCell}>可分配范围</TableHead>
                <TableHead className={headCell}>台账占用</TableHead>
                <TableHead className={headCell}>状态</TableHead>
                {isAdmin && <TableHead className="network-actions text-right">操作</TableHead>}
              </TableRow>
            </TableHeader>
            <TableBody>
              {loading && segments.length === 0 ? (
                <TableSkeleton rows={6} cols={isAdmin ? 9 : 8} actions={isAdmin ? "icons" : undefined} />
              ) : filteredSegments.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={isAdmin ? 9 : 8}>
                    <NetworkEmpty title={loadErr ? "网段暂时无法加载" : segments.length ? "没有匹配的网段" : "还没有登记网段"} detail={loadErr ? "请点击上方重试重新读取。" : segments.length ? "尝试其他关键词或清除筛选条件。" : "登记网段后，可在这里维护地址范围与查看占用。"} />
                  </TableCell>
                </TableRow>
              ) : (
                segmentPage.rows.map((s, i) => (
                  <TableRow key={s.id}>
                    <TableCell className="text-slate-400">{(segmentPage.page - 1) * segmentPage.size + i + 1}</TableCell>
                    <TableCell className="font-medium text-slate-900">
                      <code className="network-cidr">{s.cidr}</code>
                      <NetworkTooltip content={s.note}><span tabIndex={s.note ? 0 : undefined} className="network-cell-sub max-w-40 truncate font-normal">{s.note || "暂无说明"}</span></NetworkTooltip>
                    </TableCell>
                    <TableCell>
                      {s.purpose ? (
                        <NetworkTag color={s.color}>{s.purpose}</NetworkTag>
                      ) : (
                        <span className="text-slate-300">-</span>
                      )}
                    </TableCell>
                    <TableCell className="text-slate-600"><span className="network-mono">{s.gateway ?? "未设网关"}</span><span className="network-cell-sub">VLAN {s.vlan_id ?? "—"}</span></TableCell>
                    <TableCell className="text-slate-600">{s.node_hint ?? "-"}</TableCell>
                    <TableCell className="text-slate-600">
                      {s.alloc_start && s.alloc_end ? <span className="network-mono">{s.alloc_start}<span className="network-cell-sub">至 {s.alloc_end}</span></span> : "整段可用主机位"}
                      {!!(s.added_ips.length || s.removed_ips.length) && <span className="network-cell-sub">补录 {s.added_ips.length} · 移除 {s.removed_ips.length}</span>}
                    </TableCell>
                    <TableCell className="text-slate-600">
                      <NetworkUsage used={s.used} total={s.allocatable} free={s.free} />
                    </TableCell>
                    <TableCell>
                      {/* 槽位固定宽度：两态都出徽标，宽度本来就一样，写死只是防某条标签把列撑开（CIDR 列不挂徽标，2026-10-11 用户要求） */}
                      <span className="block w-12">
                        <Badge
                          variant="outline"
                          className={
                            s.status === 1
                              ? "border-emerald-200 bg-emerald-50 text-[10px] text-emerald-700"
                              : "border-rose-200 bg-rose-50 text-[10px] text-rose-700"
                          }
                        >
                          {s.status === 1 ? "启用" : "停用"}
                        </Badge>
                      </span>
                    </TableCell>
                    {isAdmin && (
                      <TableCell className="network-actions text-right">
                        <div className="flex items-center justify-end gap-1">
                          <NetworkTooltip content="编辑"><Button
                            variant="ghost"
                            size="sm"
                            className={actionBtn}
                            disabled={busyId === s.id}
                            aria-label={`编辑 ${s.cidr}`}
                            onClick={() => openDialog(s)}
                          >
                            <SquarePen className="h-3.5 w-3.5" />
                          </Button></NetworkTooltip>
                          <NetworkTooltip content={s.status === 1 ? "停用" : "启用"}><Button
                            variant="ghost"
                            size="sm"
                            className={actionBtn}
                            disabled={busyId === s.id}
                            aria-label={`${s.status === 1 ? "停用" : "启用"} ${s.cidr}`}
                            onClick={() => onToggle(s)}
                          >
                            <StatusActionIcon enabled={s.status === 1} busy={busyId === s.id} />
                          </Button></NetworkTooltip>
                          <NetworkTooltip content="删除"><Button
                            variant="ghost"
                            size="sm"
                            className={`${actionBtn} text-rose-600 hover:bg-rose-50`}
                            disabled={busyId === s.id}
                            aria-label={`删除 ${s.cidr}`}
                            onClick={() => setToDelete(s)}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </Button></NetworkTooltip>
                        </div>
                      </TableCell>
                    )}
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        </CardContent>
        <NetworkPagination {...segmentPage} />
        {loading && segments.length === 0 && <Sweep />}
      </Card>

      <Dialog open={open} onOpenChange={v => !busy && setOpen(v)}>
        <DialogContent data-ui-surface="segments" className="network-dialog" showCloseButton={!busy}>
          <DialogHeader>
            <DialogTitle>{editing ? `编辑网段 ${editing.cidr}` : "新增网段"}</DialogTitle>
            <DialogDescription className="text-xs">
              网关与可分配范围都必须落在该网段内；可分配范围与其他网段重叠会被拒绝；标签全局唯一
            </DialogDescription>
          </DialogHeader>
          <form onSubmit={e => { e.preventDefault(); if (!busy) void save(); }}>
            <div className="network-dialog-body">
              <fieldset className="network-form-section" disabled={busy}>
                <legend>网络配置</legend>
                <div className="network-form-grid">
                  <div className="network-field">
                    <Label htmlFor="segment-cidr">网段 CIDR <span className="text-destructive">*</span></Label>
                    <Input id="segment-cidr" placeholder="192.0.2.0/24" value={form.cidr} aria-invalid={!!errs.cidr} aria-describedby={errs.cidr ? "segment-cidr-error" : undefined} onChange={e => set("cidr", e.target.value)} />
                    <div id="segment-cidr-error"><FieldError msg={errs.cidr} /></div>
                  </div>
                  <div className="network-field">
                    <Label htmlFor="segment-vlan">VLAN</Label>
                    <Input id="segment-vlan" placeholder="1–4094，可留空" inputMode="numeric" value={form.vlan} onChange={e => set("vlan", e.target.value)} />
                  </div>
                  <div className="network-field">
                    <Label htmlFor="segment-gateway">网关</Label>
                    <Input id="segment-gateway" placeholder="192.0.2.1" value={form.gateway} aria-invalid={!!errs.gateway} onChange={e => set("gateway", e.target.value)} />
                    <FieldError msg={errs.gateway} />
                  </div>
                  <div className="network-field">
                    <Label>主要服务节点</Label>
                    <EntityPicker options={nodeOptions} value={form.nodeHint || NO_NODE} onChange={v => set("nodeHint", v === NO_NODE ? "" : v)} placeholder="选择数据源节点" searchPlaceholder="搜索节点名或地址" emptyText={hostsLoading ? "正在读取数据源清单…" : hosts.length ? "没有匹配的节点" : "请先到「主机接入」接入数据源"} />
                    {hostsErr && <FieldError msg={hostsErr} />}
                  </div>
                </div>
              </fieldset>
              <fieldset className="network-form-section" disabled={busy}>
                <legend>地址分配</legend>
                <div className="network-form-grid">
                  <div className="network-field">
                    <Label htmlFor="segment-start">可分配起始</Label>
                    <Input id="segment-start" placeholder="如 192.0.2.10" value={form.allocStart} aria-invalid={!!errs.allocStart} onChange={e => set("allocStart", e.target.value)} />
                  </div>
                  <div className="network-field">
                    <Label htmlFor="segment-end">可分配结束</Label>
                    <Input id="segment-end" placeholder="如 192.0.2.250" value={form.allocEnd} aria-invalid={!!errs.allocEnd} onChange={e => set("allocEnd", e.target.value)} />
                  </div>
                  <div className="network-field network-field-wide">
                    <FieldError msg={errs.allocStart ?? errs.allocEnd} />
                    <p className="network-field-hint">起始与结束地址需成对填写；全部留空时，使用整段可用主机位。</p>
                    <div className="network-form-summary">
                      <div><span className="font-medium">特殊 IP</span><p className="network-field-hint">{ovText}</p></div>
                      <Button type="button" variant="outline" size="sm" disabled={!editing} onClick={() => editing && openOverrides(editing)}>补录与移除</Button>
                    </div>
                  </div>
                </div>
              </fieldset>
              <fieldset className="network-form-section" disabled={busy}>
                <legend>分类与备注</legend>
                <div className="network-form-grid">
                  <div className="network-field network-field-wide">
                    <Label htmlFor="segment-purpose">标签分类</Label>
                    <Input id="segment-purpose" placeholder="如 生产-数据库" maxLength={LABEL_MAX} value={form.purpose} aria-invalid={!!errs.purpose} onChange={e => set("purpose", e.target.value)} onBlur={() => setErrs(e => ({ ...e, purpose: validate(form).purpose }))} />
                    <FieldError msg={errs.purpose} />
                    <span className="network-field-hint">标签全局唯一，最多 10 个汉字或 20 个英文字符 · {labelWidth(form.purpose)}/{LABEL_MAX}</span>
                  </div>
                  <div className="network-field network-field-wide">
                    <Label>标签配色</Label>
                    <div className="network-color-panel">
                      <div className="network-color-heading"><span>{SEG_COLORS.find(c => c.hex === form.color)?.label ?? "自定义颜色"}</span><code>{form.color.toUpperCase()}</code></div>
                      <div className="network-swatches" role="group" aria-label="标签预设颜色">
                        {SEG_COLORS.map(c => <NetworkTooltip key={c.key} content={`${c.label} · ${c.hex.toUpperCase()}`}><button type="button" aria-label={c.label} aria-pressed={form.color === c.hex} onClick={() => set("color", c.hex)} style={{ "--swatch-color": c.hex } as React.CSSProperties}><span style={{ backgroundColor: c.hex }} />{form.color === c.hex && <Check aria-hidden="true" />}</button></NetworkTooltip>)}
                      </div>
                      <div className="network-color-preview"><div><span className="network-field-hint">标签预览</span><NetworkTag color={form.color}>{form.purpose.trim() || "标签名称"}</NetworkTag></div><ColorPicker value={form.color} onChange={hex => set("color", hex)} sample={form.purpose.trim()} /></div>
                    </div>
                    <p className="network-field-hint">此配色将同步用于网段标签、扫描选择与地址池标识。</p>
                  </div>
                  <div className="network-field network-field-wide">
                    <Label htmlFor="segment-note">说明</Label>
                    <Textarea id="segment-note" placeholder="补充网段用途、分配约束或维护说明" maxLength={NOTE_MAX} value={form.note} aria-invalid={!!errs.note} onChange={e => set("note", e.target.value)} />
                    <FieldError msg={errs.note} />
                    <span className="network-field-hint text-right">{form.note.length}/{NOTE_MAX}</span>
                  </div>
                </div>
              </fieldset>
            </div>
            <DialogFooter>
              <Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => setOpen(false)}>取消</Button>
              <Button type="submit" size="sm" disabled={busy}>{busy && <Loader2 data-icon="inline-start" className="animate-spin" />}{editing ? "保存修改" : "登记网段"}</Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      {/* 特殊 IP 的小弹窗：与主弹窗同一只 Dialog 骨架、同样的栅格与按钮尺寸，只是内容换成两份清单 */}
      <Dialog open={ovOpen} onOpenChange={v => !ovBusy && setOvOpen(v)}>
        <DialogContent data-ui-surface="segments" className="network-dialog" showCloseButton={!ovBusy}>
          <DialogHeader>
            <DialogTitle>特殊 IP · {ovSeg?.cidr}</DialogTitle>
            <DialogDescription className="text-xs">
              补录的算进这条规划的可分配范围，移除的从范围里除掉；逗号与空格只当分隔符，一枚一个标签
            </DialogDescription>
          </DialogHeader>
          <fieldset className="network-dialog-body" disabled={ovBusy}>
            <div className="network-form-summary"><span>补录 <b>{ovAdded.length}</b> 个</span><span>移除 <b>{ovRemoved.length}</b> 个</span></div>
            <TokenInput
              id="ov-added"
              label="特殊 IP 补录（可分配范围之外）"
              placeholder="如 192.0.2.60，可用逗号或回车分隔"
              values={ovAdded}
              chip={networkTagStyle(ovSeg?.color ?? null)}
              onChange={setOvAdded}
            />
            <TokenInput
              id="ov-removed"
              label="特殊 IP 移除（可分配范围之内）"
              placeholder="如 192.0.2.12，可用逗号或回车分隔"
              values={ovRemoved}
              onChange={setOvRemoved}
            />
            <FieldError msg={ovErr ?? undefined} />
          </fieldset>
          <DialogFooter>
            <Button variant="outline" size="sm" disabled={ovBusy} onClick={() => setOvOpen(false)}>
              取消
            </Button>
            <Button size="sm" className="h-8 text-xs" disabled={ovBusy} onClick={saveOverrides}>
              {ovBusy ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : null}
              保存清单
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={!!toDelete} onOpenChange={(v) => !v && !busy && setToDelete(null)}>
        <AlertDialogContent data-ui-surface="segments" className="network-dialog">
          <AlertDialogHeader>
            <AlertDialogTitle>删除「{toDelete?.cidr}」？</AlertDialogTitle>
            <AlertDialogDescription className="text-xs">
              只删除这条规划记录，不会动任何虚拟机。该网段下的 IP 探测结果会一并清除，台账里已用这些地址的机器不受影响。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={busy}>取消</AlertDialogCancel>
            <AlertDialogAction
              className="h-8 bg-rose-600 text-xs hover:bg-rose-700"
              disabled={busy}
              onClick={e => { e.preventDefault(); if (toDelete) void onDelete(toDelete); }}
            >
              确认删除
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <ToastHost items={toasts} onClose={dismiss} />
    </div>
  );
}
