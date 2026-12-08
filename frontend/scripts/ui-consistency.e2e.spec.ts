import { test, expect, type Locator, type Page, type Route } from "@playwright/test";

const surfaces = [
  { path: "/integrations/pve-hosts", api: "/pve/hosts", row: { id: 7, name: "QA 主机", api_addr: "10.0.0.7", port: 8006, realm: "pam", account: "qa", status: "connected", pve_version: "8.3", last_sync_at: null, last_probe_at: null, last_error: null, vm_count: 3, note: "" } },
  { path: "/network/segments", api: "/segments", row: { id: 7, cidr: "10.0.0.0/24", mask: "255.255.255.0", vlan_id: null, gateway: "10.0.0.1", alloc_start: "10.0.0.2", alloc_end: "10.0.0.254", purpose: "QA 网段", color: "#3b82f6", node_hint: null, status: 1, note: "", allocatable: 253, used: 3, free: 250, added_ips: [], removed_ips: [] } },
  { path: "/system/directory/users", api: "/users", row: { id: 7, username: "qa-user", display_name: "QA 用户", email: null, role: "viewer", role_label: "查看者", team_id: null, team_name: null, status: 1, pinned: 0, last_login_at: null, last_login_ip: null } },
  { path: "/system/directory/teams", api: "/teams", row: { id: 7, name: "QA 团队", leader: null, leader_user_id: null, note: "", status: 1, pinned: 0, members: 0, vm_count: 0, can_manage: true } },
  { path: "/system/directory/projects", api: "/projects", row: { id: 7, name: "QA 项目", leader: null, leader_user_id: null, note: "", status: 1, members: 0, vm_count: 0, member_ids: [], can_manage: true } },
];

async function theme(page: Page, mode: string, accent: string) {
  await page.evaluate(async ({ mode, accent }) => {
    const path = "/lib/ui-prefs.ts";
    const { applyPrefs } = await import(path);
    applyPrefs({ mode, accent, font: "auto", radius: "0.5", density: "comfort" });
  }, { mode, accent });
}

async function checkFocus(input: Locator) {
  await input.focus();
  // Check the settled visual token after the shared 150ms focus transition.
  await expect.poll(() => input.evaluate(e => {
    const frame = e.closest('[data-input-frame], [data-slot="input-group"], [data-slot="combobox-chips"]');
    return [...e.getAnimations(), ...(frame?.getAnimations() ?? [])].filter(a => a instanceof CSSTransition).length;
  })).toBe(0);
  return input.evaluate(e => {
    const frame = e.closest('[data-input-frame], [data-slot="input-group"], [data-slot="combobox-chips"]') ?? e;
    const css = getComputedStyle(frame);
    return { outline: css.outlineStyle, width: css.outlineWidth, color: css.outlineColor, border: css.borderColor,
      shadow: css.boxShadow, innerShadow: frame === e ? null : getComputedStyle(e).boxShadow };
  });
}

for (const surface of surfaces) test(`consistent focus, edit and status actions: ${surface.path}`, async ({ page, context }) => {
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await context.addInitScript(() => {
    localStorage.setItem("assetrealm_token", "ui-test-token");
    localStorage.setItem("assetrealm_user", JSON.stringify({ username: "ui-test", role: "admin", role_label: "管理员" }));
  });
  let row = { ...surface.row };
  let mutation: Route | undefined;
  const errors: string[] = [];
  page.on("pageerror", e => errors.push(e.message));
  await context.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname.replace(/^\/api/, "");
    if (route.request().method() === "PATCH") { mutation = route; return; }
    const data = path === surface.api ? [row]
      : ["/menus", "/users", "/teams", "/projects", "/pve/hosts", "/segments", "/segments/pools", "/nodes"].includes(path) ? []
      : path === "/scan/risk" ? { scanned: false, addresses: 0, conflict: 0, zombie: 0 }
      : path === "/notifications/summary" ? { unread: 0 } : {};
    await route.fulfill({ json: data });
  });
  await page.goto(surface.path);
  const edit = page.getByRole("button", { name: /^编辑/ }).first();
  await expect(edit.locator("svg.lucide-square-pen")).toBeVisible();
  await edit.hover();
  await expect(page.getByRole("tooltip")).toHaveText("编辑");
  await expect(edit).not.toHaveAttribute("title");
  await edit.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  const field = dialog.locator('input:not([type="hidden"]):not(:disabled)').first();
  for (const [mode, accent] of [["light", "blue"], ["dark", "violet"], ["light", "green"]]) {
    await theme(page, mode, accent);
    const focused = await checkFocus(field);
    expect(focused.outline).toBe("solid");
    expect(focused.width).toBe("1px");
    expect(focused.shadow).toContain("3px");
    expect(focused.border).toBe(focused.color);
    if (focused.innerShadow !== null) expect(focused.innerShadow).toBe("none");
  }
  if (surface.api === "/pve/hosts" && process.env.UI_SCREENSHOT_DIR) {
    await theme(page, "dark", "violet");
    await field.focus();
    await page.screenshot({ path: `${process.env.UI_SCREENSHOT_DIR}/input-focus-dark.png`, fullPage: true });
  }
  if (surface.api === "/pve/hosts") {
    const normal = await checkFocus(field);
    const multiline = await checkFocus(dialog.locator("textarea"));
    expect(multiline.color).toBe(normal.color);
    expect(multiline.shadow).toBe(normal.shadow);
    await field.fill("");
    await dialog.getByRole("button", { name: "保存修改", exact: true }).click();
    await expect(field).toHaveAttribute("aria-invalid", "true");
    const invalid = await checkFocus(field);
    expect(invalid.color).not.toBe(normal.color);
    expect(invalid.border).toBe(invalid.color);
    expect(invalid.width).toBe("1px");
  }
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  const disable = page.getByRole("button", { name: /^停用/ }).first();
  await expect(disable.locator(".lucide-ban")).toBeVisible();
  await disable.click();
  await expect.poll(() => !!mutation).toBe(true);
  await expect(disable).toBeDisabled();
  await expect(disable.locator('.status-action-icon[data-action="busy"]')).toBeVisible();
  expect(await disable.locator("svg").evaluate(e => getComputedStyle(e).animationName)).toBe("status-action-spin");
  row = { ...row, status: surface.api === "/pve/hosts" ? "disabled" : 0 } as typeof row;
  await mutation!.fulfill({ json: row }); mutation = undefined;
  const enable = page.getByRole("button", { name: /^启用/ }).first();
  await expect(enable).toBeEnabled();
  await expect(enable.locator(".lucide-circle-play")).toBeVisible();
  await enable.click();
  await expect.poll(() => !!mutation).toBe(true);
  await mutation!.fulfill({ status: 500, json: { detail: "测试：操作失败" } }); mutation = undefined;
  await expect(enable).toBeEnabled();
  await expect(enable.locator(".lucide-circle-play")).toBeVisible();
  await enable.click();
  await expect.poll(() => !!mutation).toBe(true);
  row = { ...row, status: surface.api === "/pve/hosts" ? "unverified" : 1 } as typeof row;
  await mutation!.fulfill({ json: row });
  await expect(disable).toBeEnabled();
  await expect(disable.locator(".lucide-ban")).toBeVisible();
  await page.emulateMedia({ reducedMotion: "reduce" });
  expect(await disable.locator("svg").evaluate(e => getComputedStyle(e).animationName)).toBe("none");
  const search = page.locator('input[data-slot="input-group-control"]').first();
  if (await search.count()) {
    const focused = await checkFocus(search);
    expect(focused.width).toBe("1px");
    expect(focused.innerShadow).toBe("none");
    if (surface.api === "/users" && process.env.UI_SCREENSHOT_DIR) {
      await theme(page, "light", "blue");
      await page.screenshot({ path: `${process.env.UI_SCREENSHOT_DIR}/input-focus-actions.png`, fullPage: true });
    }
  }
  if (surface.api === "/segments") {
    await page.goto("/network/discovery/pools");
    const cidr = page.getByRole("textbox", { name: "输入 CIDR 网段" });
    const focused = await checkFocus(cidr);
    expect(focused.width).toBe("1px");
    expect(focused.innerShadow).toBe("none");
    await page.setViewportSize({ width: 390, height: 844 });
    await cidr.focus();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    if (process.env.UI_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.UI_SCREENSHOT_DIR}/input-focus-mobile.png`, fullPage: true });
  }
  expect(errors).toEqual([]);
});

test("login fields share the composite focus treatment with keyboard navigation", async ({ page }) => {
  await page.goto("/login");
  const account = page.getByPlaceholder("请输入账号");
  const password = page.getByPlaceholder("请输入密码");
  const a = await checkFocus(account);
  await page.keyboard.press("Tab");
  await expect(password).toBeFocused();
  const b = await checkFocus(password);
  expect(a).toEqual(b);
  expect(a.innerShadow).toBe("none");
  expect(a.width).toBe("1px");
});
