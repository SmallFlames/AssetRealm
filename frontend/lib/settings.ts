// 「采集与探测」那三栏（系统设置页）。值与值域都来自 `backend/app/settings.py`，
// 而每一栏背后都跟着一个真读者（backend/app/jobs.py）：两个周期由排程进程每 20 秒重读一次，
// 超时那一档是一轮认证真拿去当预算的那几秒——页面上存的就是实际用的那一个数。
// `null` 只有一种意思：库里那一行没配过或存了值域外的数，那是「没数」，不是 0。
import { req } from "@/lib/client";

export type ProbeField = "pve_sync_minutes" | "probe_interval_seconds" | "probe_timeout_seconds";

export interface ProbeSettings {
  pve_sync_minutes: number | null;
  probe_interval_seconds: number | null;
  probe_timeout_seconds: number | null;
  limits: Record<ProbeField, [number, number]>;
  updated_by: string | null;
  updated_at: string | null;
}

export const fetchProbeSettings = () => req<ProbeSettings>("/settings/probe");

export const saveProbeSettings = (body: Record<ProbeField, number>) =>
  req<ProbeSettings>("/settings/probe", { method: "PUT", body: JSON.stringify(body) });

// 「到期提醒」那一栏（通知与告警页）。提前天数存库、名单由后端现算，这一页只配窗口。
// `null` 同样是「库里没配过」，不是 0。`station_enabled` 是「平台站内用户级通知」那枚开关
// 在库里的值——它不是页内状态：关掉之后后端就不再把到期名单画进通知中心。
export interface Reminders {
  days_before: number | null;
  days_updated_by: string | null;
  days_updated_at: string | null;
  station_enabled: boolean;
}

export const fetchReminders = () => req<Reminders>("/settings/reminders");

export const saveReminders = (days_before: number, station_enabled: boolean) =>
  req<Reminders>("/settings/reminders", {
    method: "PUT",
    body: JSON.stringify({ days_before, station_enabled }),
  });

// SMTP 那一卡（通知与告警页下半）。五栏的读者是 backend/app/mail.py 的发送入口：
// 开关是总闸（关掉连测试发送都拒），另外四栏每封信现读，存下去下一封就用上。
// `credential` 只在人重新输入时才带——这一栏存进去就再也读不回来，所以既不能回填、
// 也不许用空串去"保留"（后端会把空串 422 拒掉），干脆省略这一栏。
export type EmailField = "port";

export interface EmailSettings {
  enabled: boolean;
  host: string | null;
  port: number | null;
  from_addr: string | null;
  has_credential: boolean;
  missing: string[];
  limits: Record<EmailField, [number, number]>;
  updated_by: string | null;
  updated_at: string | null;
}

export interface EmailInput {
  enabled: boolean;
  host: string;
  port: number;
  from_addr: string;
  credential?: string;
}

export const fetchEmailSettings = () => req<EmailSettings>("/settings/email");

export const saveEmailSettings = (body: EmailInput) =>
  req<EmailSettings>("/settings/email", { method: "PUT", body: JSON.stringify(body) });

// 「运行概况」与「调度时序」的真数（GET /settings/schedule，只读）。
// 判据一处都不在这份类型里：那颗「运行正常」= 心跳新鲜 AND 每一栏没迟发，是后端
// `jobs.state()` 与 `jobs.schedule_gap()` 算出来的，页面只贴它给的句子与时刻。
// `null` 一律是"没数"（那一栏的周期读不出、进程还没起来过），不是 0。
export type RunStatus = "running" | "ok" | "failed";

export interface ScheduleRun {
  id: number;
  started_at: string;
  finished_at: string | null;
  duration_ms: number | null;
  status: RunStatus;
  rows_written: number | null;
  error: string | null;
}

export interface ScheduleJob {
  job_key: string;
  label: string | null;
  period: number | null;
  unit_sec: number;
  last_started_at: string | null;
  /** 这一栏周期最后一次被改的时刻 = 「调度计划何时变化」那枚标记 */
  changed_at: string | null;
  base_at: string | null;
  waited_sec: number | null;
  next_due_at: string | null;
  on_time: boolean;
  reason: string | null;
  /** 窗口内真跑过的流水；`skipped` 后端就不给（没发出去的轮次画上去是假格子） */
  runs: ScheduleRun[];
}

export interface Schedule {
  healthy: boolean;
  alive: boolean;
  last_heartbeat_at: string | null;
  heartbeat_age_sec: number | null;
  heartbeat_stale_sec: number;
  heartbeat_seconds: number;
  tick_seconds: number;
  grace_sec: number;
  hours: number;
  scheduler_pid: number | null;
  scheduler_hostname: string | null;
  scheduler_started_at: string | null;
  reason: string | null;
  in_flight: { job_key: string; label: string | null; started_at: string }[];
  jobs: ScheduleJob[];
  stats: { tasks: number; today_runs: number; today_failures: number };
}

export type ScheduleHours = 1 | 6 | 24;

export const fetchSchedule = (hours: ScheduleHours) =>
  req<Schedule>(`/settings/schedule?hours=${hours}`);
