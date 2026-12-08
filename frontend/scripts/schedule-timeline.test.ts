import assert from "node:assert/strict";
import test from "node:test";
import { timelineTicks, timelineWindow, scheduleRefreshDelay } from "../views/settings/scheduleTimeline.ts";
import type { Schedule, ScheduleJob, ScheduleRun } from "../lib/settings.ts";

const due = Date.parse("2026-11-22T14:30:00+08:00");
const iso = (time: number) => new Date(time).toISOString();
const job: ScheduleJob = {
  job_key: "sync", label: "PVE 资源同步", period: 10, unit_sec: 60,
  next_due_at: iso(due), last_started_at: iso(due - 600_000), changed_at: null,
  base_at: iso(due - 600_000), waited_sec: 599, on_time: true, reason: null, runs: [],
};
const run: ScheduleRun = { id: 1, started_at: iso(due + 2_000), finished_at: null,
  duration_ms: null, status: "running", rows_written: null, error: null };
const ticks = (item: ScheduleJob, now: number, flight: Schedule["in_flight"] = []) =>
  timelineTicks(item, flight, due - 1800_000, due + 1800_000, now);
const schedule = (item = job): Schedule => ({
  healthy: true, alive: true, last_heartbeat_at: iso(due), heartbeat_age_sec: 0,
  heartbeat_stale_sec: 60, heartbeat_seconds: 20, tick_seconds: 20, grace_sec: 40,
  hours: 1, scheduler_pid: null, scheduler_hostname: null, scheduler_started_at: null,
  reason: null, in_flight: [], jobs: [item], stats: { tasks: 1, today_runs: 0, today_failures: 0 },
});

test("a due marker remains visible until the server confirms execution", () => {
  assert.equal(ticks(job, due - 1).find(t => t.t === due)?.status, "planned");
  for (const now of [due, due + 1_000, due + 20_000, due + 60_000]) {
    assert.equal(ticks(job, now).find(t => t.t === due)?.status, "pending");
    assert.equal(ticks(job, now).some(t => t.status === "running"), false);
  }
});

test("server execution replaces pending, then transitions to the completed result", () => {
  const running = { ...job, runs: [run], next_due_at: iso(due + 602_000) };
  assert.equal(ticks(running, due + 3_000).filter(t => t.status === "running").length, 1);
  assert.equal(ticks(running, due + 3_000).some(t => t.status === "pending"), false);
  const completed = { ...running, runs: [{ ...run, status: "failed" as const, error: "连接超时" }] };
  assert.equal(ticks(completed, due + 4_000).find(t => t.t === due + 2_000)?.note, "连接超时");
});

test("newer in-flight evidence fills history lag without duplicating runs", () => {
  const flight = [{ job_key: job.job_key, label: job.label, started_at: run.started_at }];
  assert.equal(ticks(job, due + 3_000, flight).filter(t => t.status === "running").length, 1);
  assert.equal(ticks(job, due + 3_000, flight).some(t => t.status === "pending"), false);
  assert.equal(ticks({ ...job, runs: [run] }, due + 3_000, flight).filter(t => t.status === "running").length, 1);
  assert.equal(ticks(job, due + 3_000, [{ ...flight[0], job_key: "other" }]).some(t => t.status === "running"), false);
});

test("long overdue schedules retain one pending marker, without invented historical executions", () => {
  const result = ticks(job, due + 1200_001);
  assert.deepEqual(result.filter(t => t.t <= due + 1200_001).map(t => [t.t, t.status]), [[due, "pending"]]);
});

test("the live viewport never recenters or jumps backward at the former reset boundary", () => {
  for (const hours of [1, 6, 24]) {
    const duration = hours * 3600_000;
    const boundary = due + duration / 10;
    const before = timelineWindow(due, boundary - 1_000, duration);
    const at = timelineWindow(due, boundary, duration);
    const after = timelineWindow(due, boundary + 1_000, duration);
    assert.ok(before.currentPct < at.currentPct);
    assert.equal(at.currentPct, 60);
    assert.equal(after.currentPct, 60);
    assert.equal(after.start - at.start, 1_000);
    assert.equal(timelineWindow(due, boundary + duration * 2, duration).currentPct, 60);
  }
});

test("refresh accelerates near the due time and during execution, and backs off on stale/error data", () => {
  assert.equal(scheduleRefreshDelay(schedule(), due - 60_000), 10_000);
  assert.equal(scheduleRefreshDelay(schedule(), due - 5_000), 5_000);
  assert.equal(scheduleRefreshDelay(schedule(), due + 1_000), 2_000);
  assert.equal(scheduleRefreshDelay(schedule({ ...job, runs: [run] }), due + 60_000), 2_000);
  assert.equal(scheduleRefreshDelay(schedule(), due + 120_000), 10_000);
  assert.equal(scheduleRefreshDelay(null, due), 10_000);
});
