/** Frontend route contract. Menu labels/order may change; these URLs stay stable. */
export type ViewKey = "dashboard" | "physicalhosts" | "ledger" | "audit" | "liveness" | "pvehosts" | "ipscan" | "segments" | "recycle" | "notifications" | "masterdata" | "settings";
export type ViewProps = { onGo: (key: ViewKey, search?: string) => void };
export interface RouteTab { key: string; slug: string; label: string }
export interface PageRoute { path: string; group: string; label: string; legacy: string[]; tabs?: RouteTab[] }
export const PAGE_ROUTES: Record<ViewKey, PageRoute> = {
  dashboard: { path: "/overview", group: "首页", label: "总览", legacy: ["/", "/dashboard"] },
  physicalhosts: { path: "/assets/physical-hosts", group: "资产", label: "物理机面板", legacy: ["/hostpanel"] },
  ledger: { path: "/assets/virtual-machines", group: "资产", label: "虚拟机台账", legacy: ["/inventory"] },
  pvehosts: { path: "/integrations/pve-hosts", group: "数据源", label: "主机接入", legacy: ["/hosts"] },
  segments: { path: "/network/segments", group: "网络", label: "网段规划", legacy: ["/segments"] },
  ipscan: { path: "/network/discovery", group: "网络", label: "地址探测", legacy: ["/ipscan"], tabs: [
    { key: "free", slug: "pools", label: "可用 IP 池" }, { key: "overview", slug: "segments", label: "网段概览" },
  ] },
  audit: { path: "/operations/audit", group: "合规", label: "审计日志", legacy: ["/audit"] },
  liveness: { path: "/operations/liveness", group: "合规", label: "存活检测", legacy: ["/liveness"], tabs: [
    { key: "timeline", slug: "timeline", label: "状态时间线" }, { key: "history", slug: "history", label: "探测历史" },
  ] },
  recycle: { path: "/lifecycle/recycle", group: "生命周期", label: "回收清单", legacy: ["/recycle"] },
  notifications: { path: "/notifications", group: "生命周期", label: "通知中心", legacy: [] },
  masterdata: { path: "/system/directory", group: "系统", label: "用户管理", legacy: ["/userdata"], tabs: [
    { key: "users", slug: "users", label: "用户档案" }, { key: "teams", slug: "teams", label: "团队管理" }, { key: "projects", slug: "projects", label: "项目管理" },
  ] },
  settings: { path: "/system/settings", group: "系统", label: "系统设置", legacy: ["/settings"], tabs: [
    { key: "sync", slug: "collection", label: "采集与探测" }, { key: "notify", slug: "notifications", label: "通知与告警" }, { key: "theme", slug: "appearance", label: "主题与风格" },
  ] },
};
export const VIEW_KEYS = Object.keys(PAGE_ROUTES) as ViewKey[];
export function positiveInteger(value: string | null, fallback = 1) {
  const parsed = Number(value);
  return value && /^\d+$/.test(value) && Number.isSafeInteger(parsed) && parsed > 0 ? parsed : fallback;
}
export function listRouteState(params: URLSearchParams, total: number, initialSize = 50, allowedSizes = [20, 50, 100, 200]) {
  const requestedSize = positiveInteger(params.get("pageSize"), initialSize);
  const size = allowedSizes.includes(requestedSize) ? requestedSize : initialSize;
  const pages = Math.max(1, Math.ceil(total / size));
  return { size, pages, page: Math.min(positiveInteger(params.get("page")), pages), total };
}
export function routeHref(view: ViewKey, search = "", tabKey?: string): string {
  const route = PAGE_ROUTES[view];
  const tab = route.tabs?.find(tab => tab.key === tabKey) ?? route.tabs?.[0];
  return route.path + (tab ? `/${tab.slug}` : "") + (search ? `?${search.replace(/^\?/, "")}` : "");
}
export function routeInfo(path: string) {
  const normalized = path.replace(/\/+$/, "").toLowerCase() || "/";
  for (const view of VIEW_KEYS) {
    const route = PAGE_ROUTES[view];
    if (normalized === route.path) return { view, route, tab: route.tabs?.[0] };
    const tab = route.tabs?.find(tab => normalized === `${route.path}/${tab.slug}`);
    if (tab) return { view, route, tab };
  }
  return null;
}
/** Same-origin return URLs only. Do not permit protocol-relative URLs or login loops. */
export function safeReturnTo(value: string | null | undefined): string {
  if (!value || !value.startsWith("/") || value.startsWith("//") || /[\\\u0000-\u0020]/.test(value)) return routeHref("dashboard");
  try {
    const decoded = decodeURIComponent(value.split(/[?#]/)[0]);
    if (decoded.startsWith("//") || /[\\\u0000-\u0020]/.test(decoded) || /^\/login\/?$/i.test(decoded)) return routeHref("dashboard");
    const url = new URL(value, "https://assetrealm.invalid");
    return url.origin === "https://assetrealm.invalid" && !/^\/login\/?$/i.test(url.pathname) ? url.pathname + url.search + url.hash : routeHref("dashboard");
  } catch { return routeHref("dashboard"); }
}
export const GROUP_LANDING: Record<string, ViewKey> = {
  "/assets": "ledger", "/integrations": "pvehosts", "/network": "ipscan", "/operations": "audit", "/lifecycle": "recycle", "/system": "masterdata",
};
export function legacyRoutes(custom: Partial<Record<ViewKey, string>> = {}) {
  const aliases = new Map<string, string>();
  for (const view of VIEW_KEYS) for (const old of PAGE_ROUTES[view].legacy) aliases.set(old, routeHref(view));
  for (const [path, view] of Object.entries(GROUP_LANDING)) aliases.set(path, routeHref(view));
  for (const view of VIEW_KEYS) {
    const path = custom[view]?.replace(/\/+$/, "").toLowerCase();
    // Backend-provided URLs are legacy aliases only, never route patterns or external destinations.
    if (!path || !/^\/[a-z0-9/_-]+$/.test(path) || path.startsWith("//") || /^\/(api|login|assets\/.*\.)($|\/)/.test(path)) continue;
    if (routeInfo(path) || aliases.has(path) || path === "/login") continue;
    aliases.set(path, routeHref(view));
  }
  return [...aliases].map(([from, to]) => ({ from, to }));
}
