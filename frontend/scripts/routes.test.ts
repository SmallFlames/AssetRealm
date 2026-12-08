import assert from "node:assert/strict";
import test from "node:test";
import { PAGE_ROUTES, VIEW_KEYS, legacyRoutes, listRouteState, positiveInteger, routeHref, routeInfo, safeReturnTo } from "../lib/routes.ts";

test("every view has a unique canonical route and every child resolves", () => {
  const urls = new Set<string>();
  for (const view of VIEW_KEYS) {
    const route = PAGE_ROUTES[view];
    for (const tab of route.tabs ?? [undefined]) {
      const url = routeHref(view, "", tab?.key);
      assert.equal(urls.has(url), false, url); urls.add(url);
      assert.equal(routeInfo(url)?.view, view);
      assert.equal(routeInfo(url)?.tab?.key, tab?.key);
      assert.equal(routeInfo(url.toUpperCase() + "/")?.view, view);
    }
  }
});
test("old links migrate without replacing canonical routes", () => {
  const routes = legacyRoutes({ ledger: "/custom/inventory", settings: "/assets/virtual-machines", audit: "/login", ipscan: "https://evil.example" });
  assert.equal(routes.find(row => row.from === "/inventory")?.to, "/assets/virtual-machines");
  assert.equal(routes.find(row => row.from === "/custom/inventory")?.to, "/assets/virtual-machines");
  assert.equal(routes.find(row => row.from === "/settings")?.to, "/system/settings/collection");
  assert.equal(routes.some(row => row.from === "/login" || row.from.startsWith("https:") || row.from === "/assets/virtual-machines"), false);
  assert.equal(routeInfo("/assets/virtual-machines/unregistered-child"), null);
});
test("unsafe menu aliases cannot become route patterns or API routes", () => {
  for (const value of ["/api", "/api/vms", "/login/foo", "//evil", "/foo/*", "/foo/:id", "/x?q=1", "/x#frag"]) {
    assert.equal(legacyRoutes({ ledger: value }).some(row => row.from === value), false, value);
  }
});
test("login return URLs preserve deep links, query and hash and reject external destinations", () => {
  const target = "/assets/virtual-machines?q=%E6%B5%8B%E8%AF%95&page=2#records";
  assert.equal(safeReturnTo(target), target);
  for (const value of ["https://evil.example", "//evil.example", "/\\evil.example", "/%2f%2fevil.example", "/login", "/login?redirect=/login", "/foo/../login", "/%5Cevil", "/bad%", "javascript:alert(1)"]) {
    assert.equal(safeReturnTo(value), "/overview", value);
  }
});
test("query builder accepts encoded parameters without duplicating question marks", () => {
  assert.equal(routeHref("ledger", "?q=a%20b"), "/assets/virtual-machines?q=a%20b");
  assert.equal(routeHref("settings", "", "theme"), "/system/settings/appearance");
});
test("pagination handles invalid values and clamps display without mutating deep links", () => {
  for (const value of ["-1", "0", "Infinity", "abc", "1.2", "9007199254740999"]) assert.equal(positiveInteger(value), 1);
  const params = new URLSearchParams("page=99&pageSize=20&q=a");
  assert.deepEqual(listRouteState(params, 41), { size: 20, pages: 3, page: 3, total: 41 });
  assert.equal(params.get("page"), "99");
  assert.equal(listRouteState(new URLSearchParams("pageSize=999999"), 80).size, 50);
});
