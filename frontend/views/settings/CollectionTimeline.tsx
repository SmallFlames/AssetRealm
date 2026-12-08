import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Check, Clock, LoaderCircle, Settings2, X } from "lucide-react";
import type { Schedule, ScheduleJob } from "@/lib/settings";
import { cn } from "@/lib/utils";
import { timelineTicks, timelineWindow, type TimelineTick as Tick } from "./scheduleTimeline";

export const SCHEDULE_RANGES = [
  { id: "1h", label: "最近 1 小时", hours: 1 },
  { id: "6h", label: "最近 6 小时", hours: 6 },
  { id: "24h", label: "最近 24 小时", hours: 24 },
] as const;
export type RangeId = (typeof SCHEDULE_RANGES)[number]["id"];
const STATUS_TEXT = { ok: "成功", failed: "失败", running: "执行中", planned: "计划", pending: "待启动" };
const PRIORITY = { planned: 0, ok: 1, pending: 2, running: 3, failed: 4 };
const hm = (t: number) => new Date(t).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false });
const stamp = (t: number) => new Date(t).toLocaleString("zh-CN", { hour12: false });

function JobTrack({ job, inFlight, start, end, now, width }: {
  job: ScheduleJob; inFlight: Schedule["in_flight"]; start: number; end: number; now: number; width: number;
}) {
  const ticks = timelineTicks(job, inFlight, start, end, now);
  const dense = ticks.length > Math.max(6, width / 58);
  // Pixel buckets retain failures and active runs when long ranges get crowded.
  const buckets = new Map<number, Tick[]>();
  for (const tick of ticks) {
    const key = dense ? Math.floor((tick.t - start) / (end - start) * width / 9) : tick.t;
    const bucket = buckets.get(key) ?? [];
    bucket.push(tick);
    buckets.set(key, bucket);
  }
  const period = job.period === null ? null : job.period * job.unit_sec;
  const changed = job.changed_at ? Date.parse(job.changed_at) : NaN;
  return (
    <div className="collection-job" data-job-key={job.job_key}>
      <div className="collection-job-label" title={job.reason ?? undefined}>
        <strong>{job.label ?? job.job_key}</strong>
        <span>{period === null ? "周期未配置" : period % 60 === 0 ? `每 ${period / 60} 分钟` : `每 ${period} 秒`}</span>
      </div>
      <div className="collection-track">
        <div className="collection-track-rule" />
        {[...buckets.values()].map(group => {
          const tick = group.reduce((a, b) => PRIORITY[b.status] > PRIORITY[a.status] ? b : a);
          const description = group.length === 1
            ? `${stamp(tick.t)} · ${STATUS_TEXT[tick.status]}${tick.note ? `：${tick.note}` : ""}`
            : `${hm(group[0].t)}–${hm(group[group.length - 1].t)} · ${group.length} 次记录\n${group.map(t => `${hm(t.t)} ${STATUS_TEXT[t.status]}${t.note ? `：${t.note}` : ""}`).join("\n")}`;
          return (
            <span key={tick.t} tabIndex={0} aria-label={description} title={description} data-time={tick.t} data-status={tick.status}
              className={cn("collection-tick", dense && "collection-tick--dense")}
              style={{ left: `${(tick.t - start) / (end - start) * 100}%` }}>
              <span className={cn("collection-tick-icon", `collection-tick--${tick.status}`)}>
                {tick.status === "ok" ? <Check /> : tick.status === "failed" ? <X /> : tick.status === "running" ? <LoaderCircle /> : <Clock />}
              </span>
              {!dense && <span className="collection-tick-time">{hm(tick.t)}</span>}
            </span>
          );
        })}
        {changed > start && changed < end && (
          <span tabIndex={0} className="collection-change" style={{ left: `${(changed - start) / (end - start) * 100}%` }}
            aria-label={`${job.label ?? job.job_key}周期调整于 ${stamp(changed)}`}>
            <span className="collection-change-label"><Settings2 aria-hidden="true" />周期调整</span>
            <span className="collection-change-tooltip" role="tooltip">{job.label ?? job.job_key} · 周期调整<br />{stamp(changed)}<br />当前周期：{period === null ? "未配置" : `${period} 秒`}</span>
          </span>
        )}
      </div>
    </div>
  );
}

function Timeline({ sched, hours, pending, pendingLabel }: { sched: Schedule; hours: number; pending: boolean; pendingLabel: string }) {
  const duration = hours * 3600_000;
  const [anchor] = useState(Date.now);
  const [now, setNow] = useState(Date.now);
  const [drag, setDrag] = useState<number | null>(null);
  const [returning, setReturning] = useState(false);
  const trackRef = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(800);
  useEffect(() => {
    const update = () => {
      setNow(Date.now());
    };
    const timer = window.setInterval(update, 1000);
    document.addEventListener("visibilitychange", update);
    return () => { clearInterval(timer); document.removeEventListener("visibilitychange", update); };
  }, []);
  useEffect(() => {
    if (!returning) return;
    const timer = window.setTimeout(() => setReturning(false), 500);
    return () => clearTimeout(timer);
  }, [returning]);
  useLayoutEffect(() => {
    const track = trackRef.current;
    if (!track) return;
    // Resolve marker density before the first paint, including after a range change.
    setWidth(track.getBoundingClientRect().width);
    const observer = new ResizeObserver(entries => setWidth(entries[0].contentRect.width));
    observer.observe(track);
    return () => observer.disconnect();
  }, []);
  const { start, end, currentPct } = timelineWindow(anchor, now, duration);
  const pct = drag ?? currentPct;
  const release = () => { if (drag !== null) { setReturning(true); setDrag(null); } };
  const pointAt = (clientX: number) => {
    const rect = trackRef.current?.getBoundingClientRect();
    if (rect) setDrag(Math.max(3, Math.min(97, (clientX - rect.left) / rect.width * 100)));
  };
  return (
    <div className="collection-timeline-scroll" tabIndex={0} aria-label="调度时间轴，可横向滚动查看" aria-busy={pending}>
      <span className="collection-range-status" role="status">{pending ? `正在加载${pendingLabel}…` : ""}</span>
      <div className="collection-timeline" data-hours={hours}>
        <div className="collection-timeline-meta">
          <span>历史执行与未来计划 · 最近 {hours} 小时</span>
          <div className="collection-legend">
            <span><i className="collection-tick--ok" />成功</span>
            <span><i className="collection-tick--failed" />失败</span>
            <span><i className="collection-tick--running" />执行中</span>
            <span><Clock className="collection-pending-legend" />待启动</span>
            <span><Clock />计划</span>
          </div>
        </div>
        <div className="collection-tracks">
          {sched.jobs.map(job => <JobTrack key={job.job_key} job={job} inFlight={sched.in_flight ?? []} start={start} end={end} now={now} width={width} />)}
          {sched.jobs.length === 0 && <div className="collection-empty">暂无调度任务</div>}
          <div ref={trackRef} className="collection-now-layer">
            <button type="button" role="slider" aria-label="当前时间，拖动查看时间，松开返回实时位置"
              aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(pct)}
              aria-valuetext={stamp(start + duration * pct / 100)}
              title="拖动查看时间，松开返回当前时间"
              className={cn("collection-now", drag !== null && "collection-now--dragging", returning && "collection-now--returning")}
              style={{ left: `${pct}%` }}
              onPointerDown={e => { if (e.button !== 0) return; setReturning(false); e.currentTarget.setPointerCapture(e.pointerId); pointAt(e.clientX); }}
              onPointerMove={e => { if (e.currentTarget.hasPointerCapture(e.pointerId)) pointAt(e.clientX); }}
              onPointerUp={e => { release(); if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId); }}
              onPointerCancel={release} onLostPointerCapture={release} onBlur={release}
              onKeyDown={e => {
                if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
                  e.preventDefault(); setReturning(false); setDrag(Math.max(3, Math.min(97, pct + (e.key === "ArrowLeft" ? -1 : 1))));
                } else if (e.key === "Escape" || e.key === "Home") { e.preventDefault(); release(); }
              }}
              onKeyUp={release}>
              <span className="collection-now-label">{drag === null ? "当前时间" : hm(start + duration * pct / 100)}</span>
            </button>
          </div>
        </div>
        <div className="collection-scale"><span>{hm(start)}</span><span>{hm(start + duration / 4)}</span><span>{hm(start + duration * 3 / 4)}</span><span>{hm(end)}</span></div>
      </div>
    </div>
  );
}

export function CollectionTimeline({ sched, range, onRange, loading }: { sched: Schedule; range: RangeId; onRange: (range: RangeId) => void; loading: boolean }) {
  const requested = SCHEDULE_RANGES.find(r => r.id === range)!;
  // Keep the last complete chart until its replacement arrives. Never project
  // old history onto the requested range while that request is still pending.
  const hours = sched.hours;
  const pending = loading && hours !== requested.hours;
  return (
    <section className="collection-timeline-section" aria-label="调度执行时间轴">
      <div className="collection-section-header">
        <h3 className="collection-section-title"><Clock />调度执行时间轴</h3>
        <div className="collection-ranges" role="group" aria-label="时间范围">
          {SCHEDULE_RANGES.map(r => <button key={r.id} type="button" aria-pressed={range === r.id} onClick={() => onRange(r.id)}>{r.label}</button>)}
        </div>
      </div>
      <Timeline key={hours} sched={sched} hours={hours} pending={pending} pendingLabel={requested.label} />
    </section>
  );
}
