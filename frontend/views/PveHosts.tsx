import { useCallback, useEffect, useMemo, useState } from "react";
import { useRouteQuery } from "@/lib/route-state";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Field, FieldGroup, FieldLabel } from "@/components/ui/field";
import { Textarea } from "@/components/ui/textarea";
import { AppTooltip } from "@/components/app-tooltip";
import { NetworkHeading, NetworkSearch, NetworkFilter, NetworkPagination, NetworkEmpty, useNetworkPage } from "@/components/network-ui";
import "@/views/hosts.css";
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
import { FieldError, ToastHost, useToast } from "@/components/bits";
import { Sweep, TableSkeleton } from "@/components/skeleton";
import { ApiError } from "@/lib/client";
import { loadSession } from "@/lib/auth";
import { HOST_STATUS } from "@/lib/status";
import { cn } from "@/lib/utils";
import {
  createHost,
  deleteHost,
  fetchHosts,
  probeHost,
  setHostEnabled,
  testHost,
  updateHost,
  type HostPayload,
  type HostRow,
} from "@/lib/pvehosts";
import {
  CheckCircle2,
  Loader2,
  SquarePen,
  PlugZap,
  Plus,
  ShieldCheck,
  Trash2,
  XCircle,
  Server,
  RotateCcw,
  CircleAlert,
} from "lucide-react";
import { StatusActionIcon } from "@/components/status-action-icon";

const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$/;
// 与后端 pvehosts.py 的备注上限一致：输入框直接封住，别等提交才告诉用户超了
const NOTE_MAX = 255;

interface Form {
  name: string;
  api: string;
  port: string;
  realm: string;
  account: string;
  password: string;
  note: string;
}

const EMPTY: Form = { name: "", api: "", port: "8006", realm: "pam", account: "asset-sync", password: "", note: "" };

type Probe = { phase: "idle" | "testing" | "ok" | "fail"; text: string };

// 与 backend/app/pvehosts.py 的必填与正则口径保持一致，只为即时红框、不必等一次往返
function validate(form: Form, editing: boolean): Partial<Record<keyof Form, string>> {
  const errs: Partial<Record<keyof Form, string>> = {};
  if (!form.name.trim()) errs.name = "请填写节点名称";
  else if (!NAME_RE.test(form.name.trim())) errs.name = "字母或数字开头，可含字母、数字、点、下划线、短横线";
  if (!form.api.trim()) errs.api = "请填写 API 地址（IP 或主机名）";
  const port = Number(form.port);
  if (!Number.isInteger(port) || port < 1 || port > 65535) errs.port = "端口要在 1-65535 之间";
  if (!form.realm.trim()) errs.realm = "请填写认证域";
  if (!form.account.trim()) errs.account = "请填写只读账户（不带 @）";
  if (!editing && !form.password) errs.password = "请填写只读账户的密码";
  return errs;
}

function ConnCell({ host }: { host: HostRow }) {
  const s = HOST_STATUS[host.status] ?? HOST_STATUS.unverified;
  return (
    <div className="host-connection">
      <Badge variant="outline" className={`host-status host-status--${host.status}`}>
        <span className="host-status-dot" aria-hidden="true" />
        {s.label}
      </Badge>
      {host.status === "failed" && host.last_error && (
        <AppTooltip content={host.last_error}><span tabIndex={0} className="host-connection-error">{host.last_error}</span></AppTooltip>
      )}
    </div>
  );
}

// 上一次读回的主机清单留在模块里：再进这页先摊缓存、后台静默刷新，不再摆骨架
let hostsCache: HostRow[] | null = null;

export default function PveHosts() {
  const isAdmin = loadSession()?.role === "admin";
  const [hosts, setHosts] = useState<HostRow[]>(hostsCache ?? []);
  const [loading, setLoading] = useState(hostsCache === null);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const { params, update: updateRoute } = useRouteQuery();
  const query = params.get("q") ?? "";
  const setQuery = (value: string) => updateRoute({ q: value });
  const status = Object.hasOwn(HOST_STATUS, params.get("status") ?? "") ? params.get("status")! : "all";
  const setStatus = (value: string) => updateRoute({ status: value === "all" ? null : value });
  // 启停只锁那一行：整页一个 busy 会把每一行的按钮一起置灰，看着像全部主机都刷了一遍
  const [busyId, setBusyId] = useState<number | null>(null);
  const [testing, setTesting] = useState<Record<number, boolean>>({});
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<HostRow | null>(null);
  const [form, setForm] = useState<Form>(EMPTY);
  const [errs, setErrs] = useState<Partial<Record<keyof Form, string>>>({});
  const [probe, setProbe] = useState<Probe>({ phase: "idle", text: "" });
  const [toDelete, setToDelete] = useState<HostRow | null>(null);
  const { items: toasts, show, dismiss } = useToast();

  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const data = await fetchHosts();
      hostsCache = data;
      setHosts(data);
      setLoadErr(null);
    } catch (e) {
      if (silent) throw e;
      setLoadErr(e instanceof Error ? e.message : "数据加载失败");
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    load(hostsCache !== null).catch(() => undefined);
  }, [load]);

  const set = (k: keyof Form, v: string) => {
    setForm((f) => ({ ...f, [k]: v }));
    setErrs((e) => ({ ...e, [k]: undefined }));
    setProbe({ phase: "idle", text: "" });
  };

  const openDialog = (host?: HostRow) => {
    setEditing(host ?? null);
    setForm(
      host
        ? {
            name: host.name,
            api: host.api_addr,
            port: String(host.port),
            realm: host.realm,
            account: host.account,
            password: "",
            note: host.note ?? "",
          }
        : EMPTY
    );
    setErrs({});
    setProbe({ phase: "idle", text: "" });
    setOpen(true);
  };

  async function runProbe() {
    if (busy || probe.phase === "testing") return;
    const found = validate(form, !!editing);
    if (found.api || found.port || found.realm || found.account) {
      setErrs(found);
      return;
    }
    setProbe({ phase: "testing", text: "正在认证并读取节点清单…" });
    try {
      const r = await probeHost({
        api_addr: form.api.trim(),
        port: Number(form.port),
        realm: form.realm.trim(),
        account: form.account.trim(),
        password: form.password,
      });
      setProbe(
        r.ok
          ? {
              phase: "ok",
              text: `认证成功 · PVE ${r.version} · ${r.online_count}/${r.node_count} 节点在线 · ${r.vm_count} 台虚拟机`,
            }
          : { phase: "fail", text: r.error || "连接失败" }
      );
    } catch (e) {
      setProbe({ phase: "fail", text: e instanceof ApiError ? e.message : "测试失败，请稍后重试" });
    }
  }

  async function save() {
    if (busy || probe.phase === "testing") return;
    const found = validate(form, !!editing);
    setErrs(found);
    if (Object.values(found).some(Boolean)) return;
    const payload: HostPayload = {
      name: form.name.trim(),
      api_addr: form.api.trim(),
      port: Number(form.port),
      realm: form.realm.trim(),
      account: form.account.trim(),
      password: form.password,
      note: form.note.trim() || null,
    };
    setBusy(true);
    try {
      await (editing ? updateHost(editing.id, payload) : createHost(payload));
      await load(true);
      show("ok", editing ? "已保存修改，连接状态需重新验证" : "主机已接入，请测试连接确认凭据");
      setOpen(false);
    } catch (e) {
      const detail = e instanceof ApiError ? e.message : "保存失败，请稍后重试";
      show("err", detail);
      // 重名是唯一索引冲突，落回名称格，别让用户在弹窗里瞎猜
      if (/^节点名称已存在/.test(detail)) setErrs({ name: detail });
    } finally {
      setBusy(false);
    }
  }

  async function onTest(host: HostRow) {
    setTesting((t) => ({ ...t, [host.id]: true }));
    try {
      const fresh = await testHost(host.id);
      await load(true);
      if (fresh.status === "connected") {
        show("ok", `「${fresh.name}」连接正常 · PVE ${fresh.pve_version} · 读到 ${fresh.vm_count} 台虚拟机`);
      } else {
        show("err", `「${fresh.name}」连接失败：${fresh.last_error ?? "原因未知"}`);
      }
    } catch (e) {
      show("err", e instanceof ApiError ? e.message : "测试失败，请稍后重试");
    } finally {
      setTesting((t) => ({ ...t, [host.id]: false }));
    }
  }

  async function onToggle(host: HostRow) {
    setBusyId(host.id);
    try {
      await setHostEnabled(host.id, host.status === "disabled");
      await load(true);
      show("ok", host.status === "disabled" ? `「${host.name}」已启用，需重新测试连接` : `「${host.name}」已停用`);
    } catch (e) {
      show("err", e instanceof ApiError ? e.message : "操作失败，请稍后重试");
    } finally {
      setBusyId(null);
    }
  }

  async function onDelete(host: HostRow) {
    setBusy(true);
    try {
      await deleteHost(host.id);
      await load(true);
      show("ok", `已删除「${host.name}」`);
      setToDelete(null);
    } catch (e) {
      show("err", e instanceof ApiError ? e.message : "删除失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  }

  const canProbe = form.password.length > 0;
  const formLocked = busy || probe.phase === "testing";
  const filteredHosts = useMemo(() => {
    const term = query.trim().toLowerCase();
    return hosts.filter(h => (status === "all" || h.status === status) &&
      [h.name, h.api_addr, h.port, h.realm, h.account, h.note, h.pve_version].some(v => String(v ?? "").toLowerCase().includes(term)));
  }, [hosts, query, status]);
  const hostPage = useNetworkPage(filteredHosts, `${query}|${status}`);
  const unavailable = !!loadErr && !hosts.length;

  return (
    <div data-ui-surface="hosts" className="network-page host-page">
      <ToastHost items={toasts} onClose={dismiss} />
      {loadErr && <div role="alert" className="network-notice network-notice--error"><CircleAlert /><span>主机清单读取失败：{loadErr}</span><Button variant="outline" size="sm" disabled={loading} onClick={() => load()}>重试</Button></div>}

      <Card className={cn("network-panel", loading && !hosts.length && "relative overflow-hidden")}>
        <NetworkHeading title="数据源" description="维护 PVE 数据源与只读认证信息" icon={Server}>
          {isAdmin && <Button size="sm" onClick={() => openDialog()}><Plus data-icon="inline-start" />接入主机</Button>}
        </NetworkHeading>
        <div className="network-toolbar">
          <NetworkSearch value={query} onChange={setQuery} placeholder="搜索节点、管理地址或备注" />
          <NetworkFilter label="连接状态" value={status} onChange={setStatus} options={[{ value: "all", label: "全部连接状态" }, ...Object.entries(HOST_STATUS).map(([value, s]) => ({ value, label: s.label }))]} />
          {(query || status !== "all") && <Button variant="ghost" size="sm" onClick={() => { setQuery(""); setStatus("all"); }}><RotateCcw data-icon="inline-start" />重置</Button>}
          <span className="network-toolbar-end">{loading && !hosts.length ? "正在读取主机…" : unavailable ? "数据暂不可用" : `共 ${hosts.length} 台 · 已连接 ${hosts.filter(h => h.status === "connected").length} 台`}</span>
        </div>
        <div className="host-access-note"><ShieldCheck aria-hidden="true" /><p>使用专用只读账户，授予 <code>Datacenter.Audit</code> / <code>VM.Audit</code> 权限。平台仅读取清单，密码加密保存且不回显。</p></div>
        <CardContent className="p-0">
          <Table className={cn("network-table host-table", !loading && !filteredHosts.length && "network-table-empty")}>
            <TableHeader><TableRow>
              {["序号", "节点与备注", "管理地址", "认证账户", "连接状态", "纳管资源", "最近探测"].map(h => <TableHead key={h}>{h}</TableHead>)}
              {isAdmin && <TableHead className="network-actions text-right">操作</TableHead>}
            </TableRow></TableHeader>
            <TableBody>
              {loading && !hosts.length ? <TableSkeleton rows={6} cols={isAdmin ? 8 : 7} /> :
                !filteredHosts.length ? <TableRow><TableCell colSpan={isAdmin ? 8 : 7}><NetworkEmpty title={unavailable ? "主机清单暂时无法加载" : hosts.length ? "没有匹配的主机" : "尚未接入主机"} detail={unavailable ? "请点击上方重试。" : hosts.length ? "尝试其他关键词或调整连接状态。" : isAdmin ? "点击「接入主机」，填写节点管理地址与只读账户。" : "接入后，这里会显示节点清单与连接状态。"} /></TableCell></TableRow> :
                hostPage.rows.map((h, i) => {
                  const rowBusy = busyId === h.id || !!testing[h.id];
                  const endpoint = `https://${h.api_addr}:${h.port}`;
                  return <TableRow key={h.id}>
                    <TableCell className="text-muted-foreground">{(hostPage.page - 1) * hostPage.size + i + 1}</TableCell>
                    <TableCell><AppTooltip content={h.name}><span tabIndex={0} className="host-name">{h.name}</span></AppTooltip><AppTooltip content={h.note}><span tabIndex={h.note ? 0 : undefined} className="network-cell-sub host-note">{h.note || "暂无备注"}</span></AppTooltip></TableCell>
                    <TableCell><AppTooltip content={endpoint}><span tabIndex={0} className="network-mono host-endpoint">{endpoint}</span></AppTooltip></TableCell>
                    <TableCell><AppTooltip content={`${h.account}@${h.realm}`}><span tabIndex={0} className="network-mono host-account">{h.account}@{h.realm}</span></AppTooltip></TableCell>
                    <TableCell><ConnCell host={h} /></TableCell>
                    <TableCell><span className="host-resource">{h.vm_count.toLocaleString()} <small>台 VM</small></span><span className="network-cell-sub">{h.pve_version ? `PVE ${h.pve_version}` : "版本未获取"}</span></TableCell>
                    <TableCell className="host-probe-time">{h.last_probe_at ? <AppTooltip content={h.last_probe_at}><span tabIndex={0}>{h.last_probe_at.slice(0, 10)}<span className="network-cell-sub">{h.last_probe_at.slice(11, 19)}</span></span></AppTooltip> : <span className="text-muted-foreground">尚未探测</span>}</TableCell>
                    {isAdmin && <TableCell className="network-actions"><div>
                      <AppTooltip content={h.status === "disabled" ? "已停用，启用后可测试连接" : "使用已保存的凭据测试连接"}><span className="host-test-trigger" tabIndex={h.status === "disabled" ? 0 : undefined}><Button variant="outline" size="sm" className="host-test-button" aria-label={`测试连接 ${h.name}`} disabled={rowBusy || h.status === "disabled"} onClick={() => onTest(h)}>{testing[h.id] ? <Loader2 data-icon="inline-start" className="animate-spin" /> : <PlugZap data-icon="inline-start" />}{testing[h.id] ? "测试中…" : "测试连接"}</Button></span></AppTooltip>
                      <AppTooltip content="编辑"><Button variant="ghost" size="icon-sm" disabled={rowBusy} aria-label={`编辑 ${h.name}`} onClick={() => openDialog(h)}><SquarePen /></Button></AppTooltip>
                      <AppTooltip content={h.status === "disabled" ? "启用" : "停用"}><Button variant="ghost" size="icon-sm" disabled={rowBusy} aria-label={`${h.status === "disabled" ? "启用" : "停用"} ${h.name}`} onClick={() => onToggle(h)}><StatusActionIcon enabled={h.status !== "disabled"} busy={busyId === h.id} /></Button></AppTooltip>
                      <AppTooltip content="删除"><Button variant="ghost" size="icon-sm" className="host-delete" disabled={rowBusy} aria-label={`删除 ${h.name}`} onClick={() => setToDelete(h)}><Trash2 /></Button></AppTooltip>
                    </div></TableCell>}
                  </TableRow>;
                })}
            </TableBody>
          </Table>
        </CardContent>
        <NetworkPagination {...hostPage} />
        {loading && !hosts.length && <Sweep />}
      </Card>

      <Dialog open={open} onOpenChange={v => !formLocked && setOpen(v)}>
        <DialogContent data-ui-surface="hosts" className="network-dialog host-dialog" showCloseButton={!formLocked}>
          <DialogHeader><DialogTitle>{editing ? `编辑主机 · ${editing.name}` : "接入 PVE 主机"}</DialogTitle><DialogDescription>{editing ? "修改连接信息后，状态将回到未验证，请重新测试连接。" : "填写节点管理地址与只读账户，可先测试连接再保存。"}</DialogDescription></DialogHeader>
          <form onSubmit={e => { e.preventDefault(); void save(); }}>
            <div className="network-dialog-body">
              <fieldset className="network-form-section" disabled={formLocked}>
                <legend>节点信息</legend>
                <FieldGroup className="network-form-grid">
                  <Field className="network-field network-field-wide" data-invalid={!!errs.name}>
                    <FieldLabel htmlFor="host-name">节点名称</FieldLabel><Input id="host-name" placeholder="与 PVE 节点名称一致，如 pve-node-01" value={form.name} maxLength={64} aria-invalid={!!errs.name} aria-describedby={errs.name ? "host-name-error" : undefined} onChange={e => set("name", e.target.value)} /><div id="host-name-error"><FieldError msg={errs.name} /></div>
                  </Field>
                  <Field className="network-field" data-invalid={!!errs.api}>
                    <FieldLabel htmlFor="host-api">API 地址</FieldLabel><Input id="host-api" placeholder="IP 或主机名，如 192.0.2.6" value={form.api} aria-invalid={!!errs.api} aria-describedby="host-api-help" onChange={e => set("api", e.target.value)} /><div id="host-api-help"><FieldError msg={errs.api} /><p className="network-field-hint">填写 IP 或主机名，无需 https://。</p></div>
                  </Field>
                  <Field className="network-field" data-invalid={!!errs.port}>
                    <FieldLabel htmlFor="host-port">端口</FieldLabel><Input id="host-port" inputMode="numeric" value={form.port} aria-invalid={!!errs.port} aria-describedby={errs.port ? "host-port-error" : undefined} onChange={e => set("port", e.target.value)} /><div id="host-port-error"><FieldError msg={errs.port} /></div>
                  </Field>
                </FieldGroup>
              </fieldset>
              <fieldset className="network-form-section" disabled={formLocked}>
                <legend>认证凭据</legend>
                <FieldGroup className="network-form-grid">
                  <Field className="network-field" data-invalid={!!errs.account}>
                    <FieldLabel htmlFor="host-account">只读账户</FieldLabel><Input id="host-account" placeholder="账户名，不含 @认证域" autoComplete="off" value={form.account} aria-invalid={!!errs.account} aria-describedby={errs.account ? "host-account-error" : undefined} onChange={e => set("account", e.target.value)} /><div id="host-account-error"><FieldError msg={errs.account} /></div>
                  </Field>
                  <Field className="network-field" data-invalid={!!errs.realm}>
                    <FieldLabel htmlFor="host-realm">认证域</FieldLabel><Input id="host-realm" placeholder="如 pam 或 pve" value={form.realm} aria-invalid={!!errs.realm} aria-describedby={errs.realm ? "host-realm-error" : undefined} onChange={e => set("realm", e.target.value)} /><div id="host-realm-error"><FieldError msg={errs.realm} /></div>
                  </Field>
                  <Field className="network-field network-field-wide" data-invalid={!!errs.password}>
                    <FieldLabel htmlFor="host-password">账户密码</FieldLabel><Input id="host-password" type="password" autoComplete="new-password" placeholder={editing ? "留空保留当前密码" : "填写只读账户密码"} value={form.password} aria-invalid={!!errs.password} aria-describedby="host-password-help" onChange={e => set("password", e.target.value)} /><div id="host-password-help"><FieldError msg={errs.password} /><p className="network-field-hint">{editing ? "保存时留空将沿用原密码；在此测试连接需重新输入密码。" : "密码加密保存，保存后不再回显。"}</p></div>
                  </Field>
                </FieldGroup>
              </fieldset>
              <div className="host-probe-panel">
                <div className="host-probe-heading"><div><strong>连接验证</strong><p className="network-field-hint">测试当前填写的凭据，不保存配置。</p></div><Button type="button" variant="outline" size="sm" disabled={!canProbe || formLocked || !form.api.trim() || !form.account.trim()} onClick={runProbe}>{probe.phase === "testing" ? <Loader2 data-icon="inline-start" className="animate-spin" /> : <PlugZap data-icon="inline-start" />}{probe.phase === "testing" ? "测试中…" : "测试连接"}</Button></div>
                <div className={cn("host-probe-result", `host-probe-result--${probe.phase}`)} role={probe.phase === "fail" ? "alert" : "status"} aria-live="polite">
                  {probe.phase === "ok" ? <CheckCircle2 /> : probe.phase === "fail" ? <XCircle /> : probe.phase === "testing" ? <Loader2 className="animate-spin" /> : null}
                  <span>{probe.phase === "idle" ? canProbe ? "已填写密码，可以测试连接。" : "填写密码后可测试连接。" : probe.text}</span>
                </div>
              </div>
              <fieldset className="network-form-section" disabled={formLocked}>
                <Field className="network-field"><FieldLabel htmlFor="host-note">备注</FieldLabel><Textarea id="host-note" placeholder="补充节点用途、环境或维护说明" maxLength={NOTE_MAX} value={form.note} onChange={e => set("note", e.target.value)} /><p className="network-field-hint text-right">{form.note.length}/{NOTE_MAX}</p></Field>
              </fieldset>
            </div>
            <DialogFooter><Button type="button" variant="outline" size="sm" disabled={formLocked} onClick={() => setOpen(false)}>取消</Button><Button type="submit" size="sm" disabled={formLocked}>{busy && <Loader2 data-icon="inline-start" className="animate-spin" />}{editing ? "保存修改" : "保存接入"}</Button></DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <AlertDialog open={!!toDelete} onOpenChange={v => !v && !busy && setToDelete(null)}>
        <AlertDialogContent data-ui-surface="hosts" className="network-dialog host-dialog">
          <AlertDialogHeader><AlertDialogTitle>删除「{toDelete?.name}」？</AlertDialogTitle><AlertDialogDescription>仅删除此数据源配置，不影响 PVE 上的虚拟机。已关联台账的节点无法删除。</AlertDialogDescription></AlertDialogHeader>
          <AlertDialogFooter><AlertDialogCancel disabled={busy}>取消</AlertDialogCancel><AlertDialogAction variant="destructive" disabled={busy} onClick={e => { e.preventDefault(); if (toDelete) void onDelete(toDelete); }}>{busy && <Loader2 data-icon="inline-start" className="animate-spin" />}{busy ? "正在删除…" : "确认删除"}</AlertDialogAction></AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
