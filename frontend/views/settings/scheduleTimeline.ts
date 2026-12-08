import type { Schedule, ScheduleJob, RunStatus } from "@/lib/settings";

export type TickStatus = RunStatus | "planned" | "pending";
export type TimelineTick = { t: number; status: TickStatus; note?: string | null };

export function timelineTicks(job: ScheduleJob, inFlight: Schedule["in_flight"], start: number, end: number, now: number): TimelineTick[] {
  const ticks: TimelineTick[] = job.runs.map(run => ({ t: Date.parse(run.started_at), status: run.status, note: run.error }));
  // The running list can be newer than the per-job history in the same response.
  // Only server-confirmed runs are shown as executing; a due time is not evidence.
  for (const run of inFlight) {
    const t = Date.parse(run.started_at);
    if (run.job_key === job.job_key && !ticks.some(tick => tick.t === t)) ticks.push({ t, status: "running" });
  }
  const interval = (job.period ?? 0) * job.unit_sec * 1000;
  if (interval > 0 && job.next_due_at) {
    const due = Date.parse(job.next_due_at);
    const confirmed = ticks.some(tick => tick.t >= due);
    // Keep the authoritative due marker until the server reports its replacement.
    // Do not remove it merely because the client clock crossed its planned time.
    if (Number.isFinite(due) && !confirmed) {
      ticks.push({ t: due, status: due <= now ? "pending" : "planned", note: due <= now ? "已到计划时间，等待调度启动或执行状态更新" : null });
    }
    let projected = due + interval;
    if (projected <= now) projected += (Math.floor((now - projected) / interval) + 1) * interval;
    if (projected < start) projected += Math.ceil((start - projected) / interval) * interval;
    for (; projected <= end; projected += interval) ticks.push({ t: projected, status: "planned" });
  }
  return ticks.filter(tick => tick.t >= start && tick.t <= end).sort((a, b) => a.t - b.t);
}

export function timelineWindow(anchor: number, now: number, duration: number) {
  // Move right initially, then let the window continuously follow at 60%.
  // Unlike periodic re-centering this has no position discontinuity.
  const center = Math.max(anchor, now - duration / 10);
  const start = center - duration / 2;
  return { start, end: start + duration, currentPct: (now - start) / duration * 100 };
}

export function scheduleRefreshDelay(schedule: Schedule | null, now: number) {
  if (!schedule) return 10_000;
  if (schedule.in_flight?.length || schedule.jobs.some(job => job.runs.some(run => run.status === "running"))) return 2_000;
  let delay = 10_000;
  for (const job of schedule.jobs) {
    if (!job.next_due_at) continue;
    const untilDue = Date.parse(job.next_due_at) - now;
    if (untilDue >= -Math.max(40, schedule.grace_sec ?? 40) * 1000) {
      delay = Math.min(delay, Math.max(2_000, untilDue));
    }
  }
  return delay;
}
