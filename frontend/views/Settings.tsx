import { useCallback, useEffect, useRef, useState } from "react";
import { useRouteTab } from "@/lib/route-state";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Separator } from "@/components/ui/separator";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { ToastHost, useToast } from "@/components/bits";
import { Bone, Sweep } from "@/components/skeleton";
import {
  Calendar, CircleAlert, CircleCheck, Info, Layers,
  LoaderCircle, RotateCw, Save, Settings2,
} from "lucide-react";
import { loadSession } from "@/lib/auth";
import { ApiError } from "@/lib/client";
import {
  fetchProbeSettings,
  saveProbeSettings,
  fetchSchedule,
  type ProbeField,
  type ProbeSettings,
  type Schedule,
  type ScheduleHours,
} from "@/lib/settings";
import {
  applyPrefs, loadPrefs, refreshPrefs, savePrefs, type UiPrefs,
} from "@/lib/ui-prefs";
import { cn } from "@/lib/utils";
import { CollectionTimeline, SCHEDULE_RANGES as RANGES, type RangeId } from "./settings/CollectionTimeline";
import { scheduleRefreshDelay } from "./settings/scheduleTimeline";
import "./settings/collection.css";
import "./settings/preferences.css";
import { NotificationSettings } from "./settings/NotificationSettings";
import { AppearanceSettings } from "./settings/AppearanceSettings";

export default function Settings() {
  const [tab, setTab] = useRouteTab("settings");
  const username = loadSession()?.username ?? null;
  const [prefs, setPrefs] = useState<UiPrefs>(() => loadPrefs(username));
  const canEdit = ["admin", "editor"].includes(loadSession()?.role ?? "");

  // 首帧用的是缓存，进页后向服务器拉一次真值（换过设备/别的账号改过都以库为准）
  useEffect(() => {
    let alive = true;
    refreshPrefs(username).then((p) => {
      if (alive && p) setPrefs(p);
    });
    return () => {
      alive = false;
    };
  }, [username]);

  function update(patch: Partial<UiPrefs>) {
    const next = { ...prefs, ...patch };
    setPrefs(next);
    applyPrefs(next);
    savePrefs(username, next);
  }

  return (
    <div className="space-y-4">
      <Tabs value={tab} onValueChange={setTab} activationMode="manual">
        <TabsList variant="line">
          <TabsTrigger value="sync">采集与探测</TabsTrigger>
          <TabsTrigger value="notify">通知与告警</TabsTrigger>
          <TabsTrigger value="theme">主题与风格</TabsTrigger>
        </TabsList>
        <TabsContent value="sync">
          <SyncTab canEdit={canEdit} />
        </TabsContent>
        <TabsContent value="notify">
          <NotificationSettings canEdit={canEdit} />
        </TabsContent>
        <TabsContent value="theme">
          <AppearanceSettings prefs={prefs} onChange={update} />
        </TabsContent>
      </Tabs>
    </div>
  );
}

// ===== 采集与探测 =====

// 三栏的标签、单位与说明。值与值域由 `/settings/probe` 给：两个周期是排程进程
// 两轮之间的间隔，超时是一轮认证的预算。
const PROBE_ROWS: { field: ProbeField; label: string; unit: string; hint: string }[] = [
  { field: "pve_sync_minutes", label: "PVE 同步周期", unit: "分钟", hint: "全量同步各数据源资产台账" },
  { field: "probe_interval_seconds", label: "存活探测周期", unit: "秒", hint: "SSH 登录口令校验间隔" },
  { field: "probe_timeout_seconds", label: "探测超时阈值", unit: "秒", hint: "单台机器连接与认证总时限" },
];

type ProbeForm = Record<ProbeField, string>;

const EMPTY_PROBE_FORM: ProbeForm = { pve_sync_minutes: "", probe_interval_seconds: "", probe_timeout_seconds: "" };

const errText = (e: unknown, fallback: string) => (e instanceof ApiError ? e.message : fallback);
// 后端下发的是带时区的完整时刻，这一行只要"年月日 时:分:秒"
const fmtStamp = (iso: string | null) => (iso ? iso.slice(0, 19).replace("T", " ") : "-");

function SyncTab({ canEdit }: { canEdit: boolean }) {
  const [data, setData] = useState<ProbeSettings | null>(null);
  const [sched, setSched] = useState<Schedule | null>(null);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [scheduleErr, setScheduleErr] = useState<string | null>(null);
  const [scheduleLoading, setScheduleLoading] = useState(false);
  const scheduleRequest = useRef(0);
  const activeHours = useRef<ScheduleHours>(1);
  const [range, setRange] = useState<RangeId>("1h");
  const hours = (RANGES.find((r) => r.id === range) ?? RANGES[0]).hours;
  const { items: toasts, show, dismiss } = useToast();

  const load = useCallback(async () => {
    try {
      setData(await fetchProbeSettings());
      setLoadErr(null);
    } catch (e) {
      setLoadErr(errText(e, "采集与探测配置读取失败"));
    }
  }, []);

  // A newer request wins (range changes, saves and manual refresh may overlap).
  const loadSched = useCallback(async (h: ScheduleHours) => {
    const request = ++scheduleRequest.current;
    setScheduleLoading(true);
    try {
      const result = await fetchSchedule(h);
      if (request !== scheduleRequest.current || h !== activeHours.current) return null;
      setSched(result);
      setScheduleErr(null);
      return result;
    } catch (e) {
      if (request === scheduleRequest.current && h === activeHours.current) {
        setScheduleErr(errText(e, "运行状态刷新失败，请稍后重试"));
      }
      return null;
    } finally {
      if (request === scheduleRequest.current) setScheduleLoading(false);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);
  useEffect(() => {
    activeHours.current = hours;
    let disposed = false;
    let polling = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      if (polling || disposed) return;
      clearTimeout(timer);
      polling = true;
      const latest = document.hidden ? null : await loadSched(hours);
      polling = false;
      if (!disposed) timer = setTimeout(poll, scheduleRefreshDelay(latest, Date.now()));
    };
    const onVisible = () => { if (!document.hidden) void poll(); };
    void poll();
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      disposed = true;
      ++scheduleRequest.current;
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [hours, loadSched]);

  // 保存后立即重取计划与周期调整标记；轮询只更新调度，避免覆盖未保存的配置。
  function saved(r: ProbeSettings) {
    setData(r);
    loadSched(hours);
  }

  async function refresh() {
    await Promise.all([load(), loadSched(hours)]);
  }

  return (
    <div data-ui-surface="collection" className="collection-page space-y-4">
      <ToastHost items={toasts} onClose={dismiss} />
      {scheduleErr && <div role="status" className="collection-refresh-error">{scheduleErr} · <button type="button" onClick={() => loadSched(hours)}>重试</button></div>}
      {loadErr ? (
        <Card className="border-slate-200 py-0">
          <CardContent className="p-4 text-xs text-rose-700">{loadErr}</CardContent>
        </Card>
      ) : !data || !sched ? (
        // 骨架按真布局摆：状态卡独立，时间轴与调度配置融成一张卡
        <div className="space-y-2">
          <Card className="relative overflow-hidden border-slate-200 py-0">
            <CardContent className="space-y-4 p-4">
              <div className="flex items-center gap-2.5">
                <Bone className="h-7 w-7 shrink-0 rounded-md" />
                <div className="space-y-1.5">
                  <Bone className="h-4 w-20" />
                  <Bone className="h-3 w-28" />
                </div>
                <div className="ml-auto flex items-center gap-2.5">
                  <Bone className="h-5 w-16 rounded-full" />
                  <Bone className="h-7 w-7 rounded-md" />
                </div>
              </div>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-3 sm:gap-3">
                {[0, 1, 2].map((i) => (
                  <div key={i} className="flex min-h-16 items-center gap-3 rounded-lg border border-slate-100 bg-slate-50/70 px-3 py-2.5">
                    <Bone className="h-8 w-8 shrink-0 rounded-md" />
                    <div className="min-w-0 space-y-1.5">
                      <Bone className="h-3 w-14" />
                      <Bone className="h-5 w-9" />
                    </div>
                  </div>
                ))}
              </div>
            </CardContent>
            <Sweep />
          </Card>
          <Card className="relative overflow-hidden border-slate-200 py-0">
            <CardContent className="p-0">
              <div className="space-y-4 p-4">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="flex items-center gap-2.5">
                    <Bone className="h-7 w-7 shrink-0 rounded-md" />
                    <Bone className="h-4 w-16" />
                  </div>
                  <Bone className="h-6 w-44 rounded-lg" />
                </div>
                <div className="rounded-lg border border-slate-100 bg-gradient-to-b from-slate-50/80 to-card px-4 pb-3 pt-3">
                  <Bone className="h-3 w-28" />
                  <div className="mt-4 space-y-5">
                    {[0, 1].map((i) => (
                      <div key={i} className="flex items-center gap-4">
                        <div className="w-32 shrink-0 space-y-1.5">
                          <Bone className="h-4 w-24" />
                          <Bone className="h-3 w-14" />
                        </div>
                        <div className="relative h-10 min-w-0 flex-1">
                          <div className="absolute inset-x-0 top-2.5 h-px bg-slate-100" />
                          {[8, 28, 50, 72, 94].map((pct) => (
                            <Bone key={pct} className="absolute top-0 h-5 w-5 -translate-x-1/2 rounded-full" style={{ left: `${pct}%` }} />
                          ))}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              </div>
              <Separator />
              <div className="space-y-4 p-4">
                <div className="flex items-center gap-2.5">
                  <Bone className="h-7 w-7 shrink-0 rounded-md" />
                  <Bone className="h-4 w-16" />
                </div>
                <div className="flex flex-col gap-3 sm:flex-row sm:items-center">
                  <div className="min-w-0 flex-1 rounded-lg border border-slate-100 bg-slate-50/40 p-4">
                    <div className="grid grid-cols-1 gap-4 sm:grid-cols-3 sm:gap-0 sm:divide-x sm:divide-slate-100">
                      {[0, 1, 2].map((i) => (
                        <div key={i} className="sm:px-4 sm:first:pl-0 sm:last:pr-0">
                          <div className="flex items-center justify-between gap-2">
                            <Bone className="h-4 w-20" />
                            <Bone className="h-6 w-16 rounded-full" />
                          </div>
                          <Bone className="mt-2.5 h-3 w-40" />
                        </div>
                      ))}
                    </div>
                  </div>
                  <Bone className="h-8 w-24 shrink-0" />
                </div>
                <Bone className="h-3 w-56" />
              </div>
            </CardContent>
            <Sweep />
          </Card>
        </div>
      ) : (
        // 状态、时间轴和配置使用相同的间距与标题层级。
        <div className="space-y-2">
          <Card className="border-slate-200 py-0">
            <CardContent className="p-4">
              <StatusSection sched={sched} onRefresh={refresh} />
            </CardContent>
          </Card>
          <Card className="border-slate-200 py-0">
            <CardContent className="p-0">
              <div className="p-4">
                <CollectionTimeline sched={sched} range={range} onRange={setRange} loading={scheduleLoading} />
              </div>
              <Separator />
              <div className="p-4">
                <ConfigSection canEdit={canEdit} data={data} onSaved={saved} show={show} />
              </div>
            </CardContent>
          </Card>
        </div>
      )}
    </div>
  );
}

// 三张统计读 `sched.stats`：`tasks` 是登记的周期栏有几格（后端数 `jobs.PERIODIC`，
// 不数流水里出现过的 key），后两栏是**今日**真发出去的轮次与其中的失败数——
// 今日口径与时间轴那个「最近 N 小时」窗口是两件事，谁也不替谁。
const statsOf = (s: Schedule) => [
  { label: "调度任务", value: String(s.stats.tasks), icon: Calendar, tone: "text-[var(--brand-ring)]" },
  { label: "今日执行", value: String(s.stats.today_runs), icon: CircleCheck, tone: "text-emerald-600" },
  { label: "执行失败", value: String(s.stats.today_failures), icon: CircleAlert, tone: "text-rose-600" },
];

function StatusSection({ sched, onRefresh }: { sched: Schedule; onRefresh: () => Promise<void> }) {
  const [spinning, setSpinning] = useState(false);

  async function refresh() {
    setSpinning(true);
    await onRefresh();
    setSpinning(false);
  }

  return (
    <div className="collection-status">
      <div className="flex items-center gap-2.5">
        <span className="collection-overview-icon">
          <Layers className="h-4 w-4" strokeWidth={2.25} />
        </span>
        <div>
          <h2 className="collection-overview-title">运行概况</h2>
          <div className="collection-subtitle">任务数量与今日执行状态</div>
        </div>
        <div className="ml-auto flex items-center gap-2.5">
          <span
            title={sched.healthy ? "排程进程在跑，每一栏都按点在发" : undefined}
            className={cn(
              "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-medium",
              sched.healthy
                ? "border-emerald-100 bg-emerald-50 text-emerald-700"
                : "border-rose-100 bg-rose-50 text-rose-700"
            )}
          >
            <span
              className={cn(
                "h-1.5 w-1.5 rounded-full",
                sched.healthy
                  ? "bg-emerald-500 shadow-[0_0_0_2px_rgba(16,185,129,0.12)]"
                  : "bg-rose-500 shadow-[0_0_0_2px_rgba(244,63,94,0.12)]"
              )}
            />
            {sched.healthy ? "运行正常" : "运行异常"}
          </span>
          <button
            type="button"
            onClick={refresh}
            disabled={spinning}
            aria-label="刷新采集与探测状态"
            title="刷新状态"
            className="grid h-7 w-7 place-items-center rounded-md border border-slate-200 bg-white text-slate-400 transition-colors duration-150 ease-out hover:border-[var(--brand-border)] hover:bg-[var(--brand-soft)] hover:text-[var(--brand)] disabled:opacity-60"
          >
            <RotateCw className={cn("h-3.5 w-3.5", spinning && "animate-spin")} />
          </button>
        </div>
      </div>
      <div className="collection-stats">
        {statsOf(sched).map((s) => (
          <div key={s.label} className="collection-stat">
            <span className={cn("collection-stat-icon", s.tone)}>
              <s.icon className="h-4 w-4" strokeWidth={2.25} />
            </span>
            <div className="min-w-0">
              <div className="collection-stat-label">{s.label}</div>
              <div className="collection-stat-value">{s.value}</div>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

function ConfigSection({ canEdit, data, onSaved, show }: {
  canEdit: boolean;
  data: ProbeSettings;
  onSaved: (r: ProbeSettings) => void;
  show: (kind: "ok" | "err", text: string) => void;
}) {
  const [form, setForm] = useState<ProbeForm>(EMPTY_PROBE_FORM);
  const [busy, setBusy] = useState(false);

  // data 只在加载/保存成功后换：那时把表单回填成库里那份
  useEffect(() => {
    setForm({
      pve_sync_minutes: data.pve_sync_minutes === null ? "" : String(data.pve_sync_minutes),
      probe_interval_seconds: data.probe_interval_seconds === null ? "" : String(data.probe_interval_seconds),
      probe_timeout_seconds: data.probe_timeout_seconds === null ? "" : String(data.probe_timeout_seconds),
    });
  }, [data]);

  async function save() {
    const body = Object.fromEntries(
      PROBE_ROWS.map((r) => [r.field, Number(form[r.field])])
    ) as Record<ProbeField, number>;
    setBusy(true);
    try {
      onSaved(await saveProbeSettings(body));
      show("ok", "调度配置已保存");
    } catch (e) {
      show("err", errText(e, "调度配置保存失败"));
    } finally {
      setBusy(false);
    }
  }

  const incomplete = PROBE_ROWS.some((r) => form[r.field].trim() === "");

  return (
    <div className="collection-config">
      <h3 className="collection-section-title"><Settings2 />调度配置</h3>
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center">
        <div className="collection-config-fields">
          <div className="collection-config-grid">
        {PROBE_ROWS.map((r) => {
          const [lo, hi] = data.limits[r.field];
          return (
            <div key={r.field} className="collection-config-field">
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-medium">{r.label}</span>
                <div className="collection-config-input" data-input-frame>
                  <Input
                    type="number"
                    aria-label={r.label}
                    className="h-6 w-12 border-0 bg-transparent p-0 text-center text-sm shadow-none focus-visible:ring-0"
                    min={lo}
                    max={hi}
                    disabled={!canEdit}
                    value={form[r.field]}
                    onChange={(e: any) => setForm({ ...form, [r.field]: e.target.value })}
                  />
                  <span className="text-[11px] text-slate-400">{r.unit}</span>
                </div>
              </div>
              <div className="collection-field-hint">{r.hint}</div>
            </div>
          );
          })}
          </div>
        </div>
        {canEdit && (
          <Button size="sm" className="collection-save shrink-0" disabled={busy || incomplete} onClick={save}>
            {busy
              ? <LoaderCircle className="mr-1.5 h-3.5 w-3.5 animate-spin" />
              : <Save className="mr-1.5 h-3.5 w-3.5" />}
            保存配置
          </Button>
        )}
      </div>
      <div className="collection-saved">
        <Info className="h-3.5 w-3.5 shrink-0 text-[var(--brand)]" />
        {data.updated_by === null
          ? "尚未保存过"
          : `上次保存：${data.updated_by} · ${fmtStamp(data.updated_at)}`}
      </div>
    </div>
  );
}

