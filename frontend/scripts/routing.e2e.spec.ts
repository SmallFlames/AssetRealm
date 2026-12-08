import { test, expect, type BrowserContext, type Page } from "@playwright/test";
import { PAGE_ROUTES, VIEW_KEYS, routeHref, type ViewKey } from "../lib/routes";

const user = { username: "routing-test", display_name: "路由验证", role: "admin", role_label: "管理员" };
const vms = Array.from({ length: 80 }, (_, i) => ({
  id: i + 1, vmid: 100 + i, node: "pve-01", source_host_id: 1, source_host: "测试来源", record_source: "sync",
  name: `vm-${String(i).padStart(3, "0")}`, cpu: 2, memory_mb: 2048, disk_gb: 20, power_state: "running",
  ip: `10.0.0.${i + 1}`, mac: null, net_kind: "pool", net_label: "测试网络", net_color: null, net_note: null,
  extra_ips: [], ip_source: null, created_at_pve: null, owner_type: "team", owner_object: "测试团队",
  owner_user_id: null, owner_user: "测试负责人", env: "test", importance: "normal", purpose: "路由验证",
  remark: null, plan_duration: "长期", expiry_date: null, asset_status: "in_use", missing_fields: [],
  registrar_id: null, registrar: null, has_credential: false, root_user: null, liveness: "unregistered", liveness_label: "未登记口令",
  pwd_checked_at: null, first_seen_sync_at: null, missing_since: null, superseded_at: null, last_seen_sync_at: null, created_at: null, updated_at: null,
}));

async function fixtures(context: BrowserContext, signedIn = true) {
  if (signedIn) await context.addInitScript(user => {
    localStorage.setItem("assetrealm_token", "routing-test-token");
    localStorage.setItem("assetrealm_user", JSON.stringify(user));
  }, user);
  const state = { expired: false, menusFail: false, alias: "/legacy-ledger", writes: [] as string[] };
  await context.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname.replace("/api", "");
    if (route.request().method() !== "GET") state.writes.push(path);
    if (path === "/auth/login") return route.fulfill({ json: { token: "routing-test-token", user } });
    if (state.expired && path === "/vms") return route.fulfill({ status: 401, json: { detail: "会话已过期" } });
    if (state.menusFail && path === "/menus") return route.fulfill({ status: 503, json: { detail: "测试菜单不可用" } });
    const zeroKinds = { alert: 0, due: 0, recycle: 0, todo: 0 };
    const data: Record<string, unknown> = {
      "/auth/me": user, "/me/preferences": {},
      "/menus": [{ key: "all", label: "页面", items: VIEW_KEYS.map(key => ({ key, label: PAGE_ROUTES[key].label, icon: null, desc: null, route_path: key === "ledger" ? state.alias : routeHref(key) })) }],
      "/notifications/summary": { unread: 0 }, "/nodes": [], "/pve/hosts": [], "/segments": [], "/segments/pools": [], "/teams": [], "/users": [], "/vms": vms,
      "/scan/risk": { scanned: false, scanned_at: null, addresses: 0, conflict: 0, zombie: 0 },
      "/liveness": { kpi: { total: 0, login_ok: 0, offline: 0, unregistered: 0, auth_failed: 0, unreachable: 0, key_changed: 0, auth_timeout: 0, powered_off: 0, unprobed: 0, provable: 0 }, rows: [], checked_at: null, synced_at: null, probed_at: null },
      "/liveness/history": { rows: [], total: 0 },
      "/recycle": { summary: { total: 0, pending: 0, disposed: 0, cancelled: 0, expired: 0, ownerless: 0, manual: 0 }, items: [], deadline_days: null, today: "2026-11-24" },
      "/notifications": { counts: { total: 0, unread: 0, read: 0, by_kind: zeroKinds, unread_by_kind: zeroKinds }, items: [], channel: { station_enabled: true, email_enabled: false, email_ready: false, email_missing: [] }, notice: null, station_disabled: false, truncated: [] },
      "/audit/events": { total: 80, items: [], kpi: { total: 80, types: {}, first_at: null, last_at: null }, facets: { types: [], cards: [], operators: [], types_by_category: {} }, stats: { total: 80, categories: ["access", "operation", "asset", "system"].map(key => ({ key, label: key, count: key === "asset" ? 80 : 0 })) } },
    };
    return Object.hasOwn(data, path) ? route.fulfill({ json: data[path] }) : route.fulfill({ status: 503, json: { detail: "测试环境未提供此模块数据" } });
  });
  return state;
}

async function pageReady(page: Page, view: ViewKey) {
  await expect(page.locator("h1")).toHaveText(PAGE_ROUTES[view].label);
  await expect(page.getByText("正在加载页面…", { exact: true })).toHaveCount(0);
  await expect(page.getByText("页面暂时无法加载", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("navigation", { name: "面包屑" })).toHaveCount(0);
}

test("every canonical page and tab loads directly and keeps a valid selected menu", async ({ page, context }) => {
  await fixtures(context);
  const errors: string[] = []; page.on("pageerror", e => errors.push(e.message));
  for (const view of VIEW_KEYS) {
    for (const tab of PAGE_ROUTES[view].tabs ?? [undefined]) {
      await page.goto(routeHref(view, "", tab?.key)); await pageReady(page, view);
      if (tab) await expect(page.getByRole("tab", { name: new RegExp(tab.label) })).toHaveAttribute("data-state", "active");
      await expect(page.locator('aside a[aria-current="page"]')).toHaveAttribute("href", routeHref(view));
      expect(await page.title()).toContain(PAGE_ROUTES[view].label);
    }
  }
  expect(errors).toEqual([]);
});

test("old URLs and backend custom aliases redirect with query and hash", async ({ page, context }) => {
  await fixtures(context);
  for (const view of VIEW_KEYS) for (const old of PAGE_ROUTES[view].legacy) {
    await page.goto(`${old}?marker=keep#anchor`);
    await expect(page).toHaveURL(`${routeHref(view, "marker=keep")}#anchor`);
  }
  await page.goto("/legacy-ledger?q=vm-0#records");
  await expect(page).toHaveURL("/assets/virtual-machines?q=vm-0#records");
  await expect(page.getByRole("textbox", { name: "搜索名称、IP、数据源或负责人" })).toHaveValue("vm-0");
  await page.goto("/ASSETS/VIRTUAL-MACHINES/?q=vm-001");
  await expect(page).toHaveURL("/assets/virtual-machines?q=vm-001");
});

test("tabs survive refresh and browser history; links support opening a new tab", async ({ page, context }, testInfo) => {
  await fixtures(context);
  await page.goto("/system/settings/appearance"); await pageReady(page, "settings");
  await page.screenshot({ path: testInfo.outputPath("routing-desktop.png"), fullPage: true, animations: "disabled" });
  await page.getByRole("tab", { name: "通知与告警" }).click();
  await expect(page).toHaveURL("/system/settings/notifications");
  await page.reload(); await expect(page.getByRole("tab", { name: "通知与告警" })).toHaveAttribute("data-state", "active");
  await page.goBack(); await expect(page).toHaveURL("/system/settings/appearance");
  await expect(page.getByRole("tab", { name: "主题与风格" })).toHaveAttribute("data-state", "active");
  await page.goForward(); await expect(page).toHaveURL("/system/settings/notifications");
  const [popup] = await Promise.all([context.waitForEvent("page"), page.locator("aside").getByRole("link", { name: "总览", exact: true }).click({ modifiers: ["Control"] })]);
  await popup.waitForLoadState(); await pageReady(popup, "dashboard"); await popup.close();
});

test("ledger search, filters and pagination stay synchronized with the URL", async ({ page, context }) => {
  await fixtures(context);
  await page.goto("/assets/virtual-machines?q=vm-&power=running&page=2&pageSize=20#records");
  await expect(page.locator('[aria-label="台账分页"]')).toContainText("第 21–40 条");
  await page.getByRole("button", { name: "下一页", exact: true }).click();
  expect(new URL(page.url()).searchParams.get("page")).toBe("3");
  await page.goBack(); await expect(page.locator('[aria-label="台账分页"]')).toContainText("第 21–40 条");
  const search = page.getByRole("textbox", { name: "搜索名称、IP、数据源或负责人" });
  await search.fill("vm-01");
  await expect.poll(() => new URL(page.url()).searchParams.get("page")).toBeNull();
  expect(new URL(page.url()).searchParams.get("power")).toBe("running");
  expect(new URL(page.url()).hash).toBe("#records");
  await page.reload(); await expect(search).toHaveValue("vm-01");
  await expect(page.locator('[aria-label="台账分页"]')).toContainText("共 10 条");
  await page.locator("aside").getByRole("link", { name: "总览", exact: true }).click();
  await page.goBack(); await expect(search).toHaveValue("vm-01");
  await page.getByRole("button", { name: "清空搜索", exact: true }).click();
  await expect.poll(() => new URL(page.url()).searchParams.get("q")).toBeNull();
  expect(new URL(page.url()).searchParams.get("power")).toBe("running");
});

test("audit deep-link pagination is not reset on mount", async ({ page, context }) => {
  await fixtures(context);
  await page.goto("/operations/audit?q=test&category=asset&page=2&pageSize=20");
  await pageReady(page, "audit");
  await expect(page.getByRole("textbox", { name: "搜索审计事件" })).toHaveValue("test");
  await page.waitForTimeout(350); // Existing search debounce must not replace the deep-link page.
  expect(new URL(page.url()).searchParams.get("page")).toBe("2");
});

test("login retains a deep link across refresh, then returns to it", async ({ page, context }) => {
  const state = await fixtures(context, false);
  const target = "/assets/virtual-machines?q=vm-001#records";
  await page.goto(target); await expect(page).toHaveURL(/\/login\?redirect=/);
  expect(new URL(page.url()).searchParams.get("redirect")).toBe(target);
  await page.reload();
  await page.getByPlaceholder("请输入账号").fill("routing-test");
  await page.getByPlaceholder("请输入密码").fill("fixture-only");
  await page.locator('button[type="submit"]').click();
  await expect(page).toHaveURL(target); await pageReady(page, "ledger");
  expect(state.writes).toEqual(["/auth/login"]);
});

test("401 returns to login with the current URL without a document reload", async ({ page, context }) => {
  const state = await fixtures(context); state.expired = true;
  let documents = 0; page.on("request", request => { if (request.isNavigationRequest() && request.frame() === page.mainFrame()) documents++; });
  await page.goto("/assets/virtual-machines?q=vm-001");
  await expect(page).toHaveURL(/\/login\?redirect=/);
  expect(new URL(page.url()).searchParams.get("redirect")).toBe("/assets/virtual-machines?q=vm-001");
  expect(documents).toBe(1);
});

test("menu failures do not break canonical routes; unknown children show 404", async ({ page, context }) => {
  const state = await fixtures(context); state.menusFail = true;
  await page.goto("/system/settings/appearance"); await pageReady(page, "settings");
  await page.goto("/system/settings/not-a-tab");
  await expect(page.getByText("404", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "返回总览", exact: true }).click(); await pageReady(page, "dashboard");
  await page.goto("/login?redirect=%2F%2Fevil.example"); await expect(page).toHaveURL("/overview");
});

test("mobile and dark-theme route chrome keeps navigation without breadcrumbs", async ({ page, context }, testInfo) => {
  await fixtures(context); await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/system/settings/appearance"); await pageReady(page, "settings");
  await page.evaluate(async () => {
    const modulePath = "/lib/ui-prefs.ts";
    const { applyPrefs } = await import(modulePath);
    applyPrefs({ mode: "dark", accent: "violet", font: "auto", radius: "0.75", density: "comfort" });
  });
  await expect(page.getByRole("navigation", { name: "面包屑" })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("routing-mobile-dark.png"), fullPage: true, animations: "disabled" });
});
