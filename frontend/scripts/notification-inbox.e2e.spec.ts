import { test, expect } from "@playwright/test";

const user = { username: "notification-qa", display_name: "通知验收", role: "admin", role_label: "管理员" };

test("persistent notification inbox reads, claims, closes and filters an event", async ({ page, context }) => {
  await context.addInitScript(value => {
    localStorage.setItem("assetrealm_token", "notification-qa-token");
    localStorage.setItem("assetrealm_user", JSON.stringify(value));
  }, user);

  const state = { read: false, acknowledged: false, eventState: "open" as "open" | "claimed" | "closed", writes: [] as string[] };
  const item = () => ({
    id: 101, kind: "alert", kind_label: "告警", severity: "high", title: "PVE-01 存活异常（auth_failed）",
    detail: "登记的 Root 凭据被服务器拒绝。地址：10.0.0.21。", target: "PVE-01", vm_id: 9,
    occurred_at: "2026-11-30 16:00:00", state: state.eventState, origin: "live", read: state.read,
    claimed_by: state.eventState === "claimed" ? "通知验收" : null,
    claimed_at: state.eventState === "claimed" ? "2026-11-30 16:05:00" : null,
    email_status: "queued",
  });
  const counts = () => ({
    total: 1, unread: state.read ? 0 : 1, by_kind: { alert: 1, due: 0, recycle: 0, todo: 0 },
    by_state: { open: state.eventState === "open" ? 1 : 0, claimed: state.eventState === "claimed" ? 1 : 0, resolved: 0, closed: state.eventState === "closed" ? 1 : 0 },
    email_by_status: { queued: 1, sending: 0, sent: 0, failed: 0, blocked: 0 },
  });
  const detail = () => ({
    item: item(), can_manage: true, can_acknowledge: !state.acknowledged, can_close: state.eventState === "claimed",
    recipients: [{ name: "通知验收", role: "system_group", read_at: state.read ? "2026-11-30 16:01:00" : null, acknowledged_at: state.acknowledged ? "2026-11-30 16:05:00" : null, email_status: "queued", email_error: null }],
    actions: [{ action: "created", actor: "系统", note: "系统创建事件", at: "2026-11-30 16:00:00" }, ...(state.read ? [{ action: "read", actor: "通知验收", note: null, at: "2026-11-30 16:01:00" }] : []), ...(state.eventState === "claimed" ? [{ action: "acknowledged", actor: "通知验收", note: "随认领自动确认已知悉", at: "2026-11-30 16:05:00" }, { action: "claimed", actor: "通知验收", note: "已开始核验凭据", at: "2026-11-30 16:05:00" }] : []), ...(state.eventState === "closed" ? [{ action: "closed", actor: "通知验收", note: "已登记维护窗口", at: "2026-11-30 16:06:00" }] : [])],
  });

  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await context.route("**/api/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace(/^\/api/, "");
    if (request.method() !== "GET") state.writes.push(path);
    if (path === "/notifications/101/read") { state.read = true; return route.fulfill({ json: { ok: true } }); }
    if (path === "/notifications/101/claim") { state.eventState = "claimed"; state.acknowledged = true; return route.fulfill({ json: { ok: true } }); }
    if (path === "/notifications/101/close") { state.eventState = "closed"; return route.fulfill({ json: { ok: true } }); }
    if (path === "/notifications/101") return route.fulfill({ json: detail() });
    if (path === "/notifications") {
      const query = new URL(request.url()).searchParams;
      const matchesState = !query.get("state") || query.get("state") === state.eventState;
      const matchesUnread = query.get("unread") !== "true" || !state.read;
      const items = matchesState && matchesUnread ? [item()] : [];
      return route.fulfill({ json: { counts: counts(), pagination: { offset: Number(query.get("offset") ?? 0), limit: 50, total: items.length, has_more: false }, items } });
    }
    const data: Record<string, unknown> = {
      "/auth/me": user, "/me/preferences": {}, "/menus": [],
      "/notifications/summary": { unread: state.read ? 0 : 1, unread_by_kind: { alert: state.read ? 0 : 1, due: 0, recycle: 0, todo: 0 }, station_enabled: true, email_ready: false },
    };
    return Object.hasOwn(data, path) ? route.fulfill({ json: data[path] }) : route.fulfill({ json: {} });
  });

  await page.goto("/notifications");
  await expect(page.getByRole("heading", { name: "通知中心" })).toBeVisible();
  await page.getByRole("button", { name: /PVE-01 存活异常/ }).click();
  const drawer = page.getByRole("dialog");
  await expect(drawer).toContainText("事件时间线");
  await expect.poll(() => state.writes).toContain("/notifications/101/read");
  await expect(drawer.getByText("高等级事件认领时必须填写处理说明。")).toBeVisible();
  await expect(drawer.getByRole("button", { name: "认领事件" })).toBeDisabled();
  if (process.env.NOTIFICATION_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.NOTIFICATION_SCREENSHOT_DIR}/notification-inbox-drawer.png`, fullPage: true, animations: "disabled" });

  await drawer.locator("textarea").fill("已开始核验凭据");
  await drawer.getByRole("button", { name: "认领事件" }).click();
  await expect.poll(() => state.writes).toContain("/notifications/101/claim");
  await expect(drawer).toContainText("处理中");
  await expect(drawer.getByRole("button", { name: "确认已知悉" })).toHaveCount(0);

  await drawer.locator("textarea").fill("已登记维护窗口");
  await drawer.getByRole("button", { name: "人工关闭" }).click();
  await expect.poll(() => state.writes).toContain("/notifications/101/close");
  await expect(drawer).toContainText("已关闭");
  await drawer.getByRole("button", { name: "Close" }).click();

  await page.locator("#notification-state").selectOption("closed");
  await expect(page.locator(".notification-item").getByRole("heading", { name: "PVE-01 存活异常（auth_failed）" })).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  if (process.env.NOTIFICATION_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.NOTIFICATION_SCREENSHOT_DIR}/notification-inbox-mobile.png`, fullPage: true, animations: "disabled" });
  await page.locator("#notification-state").selectOption("all");
  await page.getByRole("button", { name: /^未读/ }).click();
  await expect(page.getByText("当前没有匹配的通知")).toBeVisible();
  expect(errors).toEqual([]);
});
