import { test, expect, type Route } from "@playwright/test";
import type { Schedule } from "../lib/settings";

test("timeline switches complete ranges without intermediate rescaling, and ignores stale responses", async ({ page, context }) => {
  await page.emulateMedia({ reducedMotion: "no-preference" });
  const now = Date.parse("2026-11-26T14:00:00+08:00");
  await page.clock.setFixedTime(now);
  const iso = (t: number) => new Date(t).toISOString();
  const schedule = (hours: number): Schedule => ({
    healthy: true, alive: true, last_heartbeat_at: iso(now), heartbeat_age_sec: 0,
    heartbeat_stale_sec: 60, heartbeat_seconds: 20, tick_seconds: 20, grace_sec: 40,
    hours, scheduler_pid: null, scheduler_hostname: null, scheduler_started_at: null,
    reason: null, in_flight: [], stats: { tasks: 2, today_runs: 80, today_failures: 1 },
    jobs: [10, 15].map((period, index) => ({
      job_key: `job-${index}`, label: index ? "存活探测" : "PVE 资源同步", period, unit_sec: 60,
      next_due_at: iso(now + 300_000), last_started_at: iso(now - 300_000),
      changed_at: null, base_at: iso(now - 300_000), waited_sec: 300, on_time: true, reason: null,
      runs: Array.from({ length: hours * 60 / period }, (_, i) => ({
        id: i + 1, started_at: iso(now - 300_000 - i * period * 60_000),
        finished_at: iso(now - 295_000 - i * period * 60_000), duration_ms: 5000,
        status: i === 1 ? "failed" : "ok", rows_written: 1, error: null,
      })),
    })),
  });
  await context.addInitScript(() => {
    localStorage.setItem("assetrealm_token", "timeline-test-token");
    localStorage.setItem("assetrealm_user", JSON.stringify({ username: "timeline-test", role: "admin", role_label: "管理员" }));
  });
  const errors: string[] = [];
  page.on("pageerror", e => errors.push(e.message));
  const pending: { hours: number; route: Route }[] = [];
  let holdResponses = false;
  await context.route("**/api/**", async route => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/settings/schedule") {
      const hours = Number(url.searchParams.get("hours"));
      if (!holdResponses) return route.fulfill({ json: schedule(hours) });
      pending.push({ hours, route });
      return;
    }
    const data = url.pathname === "/api/menus" ? []
      : url.pathname === "/api/notifications/summary" ? { unread: 0 }
      : url.pathname === "/api/settings/probe" ? {
        pve_sync_minutes: 10, probe_interval_seconds: 60, probe_timeout_seconds: 10,
        limits: { pve_sync_minutes: [1, 60], probe_interval_seconds: [10, 600], probe_timeout_seconds: [1, 60] },
        updated_by: null, updated_at: null,
      } : {};
    await route.fulfill({ json: data });
  });
  const request = async (hours: number) => {
    await page.getByRole("button", { name: `最近 ${hours} 小时`, exact: true }).click();
    await expect.poll(() => pending.some(p => p.hours === hours)).toBe(true);
    return pending.splice(pending.findIndex(p => p.hours === hours), 1)[0].route;
  };
  const chart = page.locator(".collection-timeline");
  const scroller = page.locator(".collection-timeline-scroll");
  await page.goto("/system/settings/collection");
  await expect(chart).toHaveAttribute("data-hours", "1");
  holdResponses = true;
  const box = await chart.boundingBox();
  let shown = 1;
  for (const hours of [6, 24, 1, 24, 6, 1]) {
    const count = await chart.locator(".collection-tick").count();
    const response = await request(hours);
    await expect(scroller).toHaveAttribute("aria-busy", "true");
    // Hold the network response across animation frames: old geometry and data
    // must remain paired throughout the pending state, not just at the end.
    await page.waitForTimeout(150);
    await expect(chart).toHaveAttribute("data-hours", String(shown));
    await expect(chart.locator(".collection-tick")).toHaveCount(count);
    expect(await chart.boundingBox()).toEqual(box);
    await response.fulfill({ json: schedule(hours) });
    await expect(chart).toHaveAttribute("data-hours", String(hours));
    await expect(scroller).toHaveAttribute("aria-busy", "false");
    expect(await chart.boundingBox()).toEqual(box);
    expect(await chart.evaluate(e => e.getAnimations({ subtree: true }).filter(a => a instanceof CSSTransition && a.transitionProperty === "left").length)).toBe(0);
    shown = hours;
  }
  const old = await request(6);
  const latest = await request(24);
  await latest.fulfill({ json: schedule(24) });
  await expect(chart).toHaveAttribute("data-hours", "24");
  await old.fulfill({ json: schedule(6) });
  await page.waitForTimeout(100);
  await expect(chart).toHaveAttribute("data-hours", "24");
  const failed = await request(1);
  await failed.fulfill({ status: 503, json: { detail: "测试：调度暂不可用" } });
  await expect(scroller).toHaveAttribute("aria-busy", "false");
  await expect(page.locator(".collection-refresh-error")).toBeVisible();
  await expect(chart).toHaveAttribute("data-hours", "24");
  const retryRequest = page.waitForRequest(r => r.url().includes("/settings/schedule?hours=1"));
  await page.getByRole("button", { name: "重试", exact: true }).click();
  await retryRequest;
  await expect.poll(() => pending.some(p => p.hours === 1)).toBe(true);
  await pending.splice(pending.findIndex(p => p.hours === 1), 1)[0].route.fulfill({ json: schedule(1) });
  await expect(chart).toHaveAttribute("data-hours", "1");
  await expect(page.locator(".collection-refresh-error")).toHaveCount(0);
  expect(errors).toEqual([]);
  if (process.env.TIMELINE_SCREENSHOT_DIR) {
    await page.screenshot({ path: `${process.env.TIMELINE_SCREENSHOT_DIR}/timeline-desktop.png`, fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    const mobileResponse = await request(6);
    await mobileResponse.fulfill({ json: schedule(6) });
    await expect(chart).toHaveAttribute("data-hours", "6");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({ path: `${process.env.TIMELINE_SCREENSHOT_DIR}/timeline-mobile.png`, fullPage: true });
  }
});
