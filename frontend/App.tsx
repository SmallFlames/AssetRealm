import { Component, Suspense, lazy, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { BrowserRouter, Navigate, Outlet, Route, Routes, useLocation, useNavigate, useNavigationType } from "react-router-dom";
import AppShell from "@/components/AppShell";
import NotFound from "@/views/NotFound";
import Login from "@/views/Login";
import { clearSession, loadSession, SESSION_EXPIRED, verifySession, type SessionUser } from "@/lib/auth";
import { applyPrefs, loadPrefs, refreshPrefs } from "@/lib/ui-prefs";
import { fetchMenus, menusToNav, type ResolvedNav } from "@/lib/menus";
import { fetchNotifySummary, onNotifyChanged } from "@/lib/notifications";
import { PAGE_ROUTES, VIEW_KEYS, legacyRoutes, routeHref, routeInfo, safeReturnTo, type ViewKey, type ViewProps } from "@/lib/routes";

const VIEWS = {
  dashboard: lazy(() => import("@/views/Dashboard")),
  physicalhosts: lazy(() => import("@/views/PhysicalHosts")),
  ledger: lazy(() => import("@/views/Ledger")),
  audit: lazy(() => import("@/views/AuditRedesign")),
  liveness: lazy(() => import("@/views/Liveness")),
  pvehosts: lazy(() => import("@/views/PveHosts")),
  ipscan: lazy(() => import("@/views/IpScan")),
  segments: lazy(() => import("@/views/Segments")),
  recycle: lazy(() => import("@/views/Recycle")),
  notifications: lazy(() => import("@/views/Notifications")),
  masterdata: lazy(() => import("@/views/MasterData")),
  settings: lazy(() => import("@/views/Settings")),
};

function LoadingPlaceholder() {
  return <div role="status" className="grid min-h-52 place-items-center text-sm text-[var(--muted-foreground)]">正在加载页面…</div>;
}

class PageErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed ? <div className="grid min-h-64 place-content-center gap-4 text-center text-sm"><h2 className="font-semibold">页面暂时无法加载</h2><p className="text-[var(--muted-foreground)]">请刷新重试，或从侧栏进入其他页面。</p><button className="text-[var(--brand)]" onClick={() => window.location.reload()}>重新加载</button></div> : this.props.children;
  }
}

/** Replace redirects preserve search and hash, including old bookmarks and notification links. */
function Redirect({ to }: { to: string }) {
  const location = useLocation();
  return <Navigate replace to={to + location.search + location.hash} />;
}

function ProtectedRoute({ user, checking }: { user: SessionUser | null; checking: boolean }) {
  const location = useLocation();
  if (checking) return <LoadingPlaceholder />;
  if (!user) {
    const target = safeReturnTo(location.pathname + location.search + location.hash);
    return <Navigate replace to={`/login?${new URLSearchParams({ redirect: target })}`} />;
  }
  return <Outlet />;
}

function LoginRoute({ user, onLogin, checking }: { user: SessionUser | null; onLogin: (user: SessionUser) => void; checking: boolean }) {
  const location = useLocation();
  useEffect(() => { document.title = "登录 · 资界 AssetRealm"; }, []);
  if (checking) return <LoadingPlaceholder />;
  if (user) return <Navigate replace to={safeReturnTo(new URLSearchParams(location.search).get("redirect"))} />;
  return <Login onLogin={onLogin} />;
}

function RoutePage({ view }: { view: ViewKey }) {
  const location = useLocation();
  const navigate = useNavigate();
  const onGo: ViewProps["onGo"] = useCallback((key, search) => navigate(routeHref(key, search)), [navigate]);
  const info = routeInfo(location.pathname);
  const canonical = routeHref(view, "", info?.tab?.key);
  const Page = VIEWS[view];
  if (location.pathname !== canonical) return <Redirect to={canonical} />;
  return <PageErrorBoundary key={view}><Suspense fallback={<LoadingPlaceholder />}><Page onGo={onGo} /></Suspense></PageErrorBoundary>;
}

function LegacyOrNotFound({ nav, settled }: { nav: ResolvedNav | null; settled: boolean }) {
  const location = useLocation();
  const navigate = useNavigate();
  const aliases = useMemo(() => legacyRoutes(nav?.pathByView), [nav]);
  const path = location.pathname.replace(/\/+$/, "").toLowerCase() || "/";
  const match = aliases.find(alias => alias.from === path);
  if (match) return <Redirect to={match.to} />;
  if (!settled) return <LoadingPlaceholder />;
  return <NotFound embedded onHome={() => navigate(routeHref("dashboard"))} />;
}

function Workspace({ user, onLogout }: { user: SessionUser; onLogout: () => void }) {
  const location = useLocation();
  const navigationType = useNavigationType();
  const info = routeInfo(location.pathname);
  const [nav, setNav] = useState<ResolvedNav | null>(null);
  const [settled, setSettled] = useState(false);
  const [unread, setUnread] = useState(0);
  const scrollPositions = useRef(new Map<string, number>());
  const previousView = useRef<ViewKey | null>(null);

  useEffect(() => {
    let active = true;
    fetchMenus().then(data => { if (active) { setNav(menusToNav(data)); setSettled(true); } });
    return () => { active = false; };
  }, [user.username, user.role]);

  useEffect(() => {
    let active = true;
    const refresh = () => fetchNotifySummary().then(value => { if (active) setUnread(value.unread); }).catch(() => {});
    refresh();
    const unsubscribe = onNotifyChanged(refresh);
    return () => { active = false; unsubscribe(); };
  }, [user.username, location.pathname]);

  useEffect(() => {
    const page = info ? [info.tab?.label, info.route.label].filter(Boolean).join(" · ") : "页面不存在";
    document.title = `${page} · 资界 AssetRealm`;
  }, [location.pathname]);

  useLayoutEffect(() => {
    const view = info?.view ?? null;
    const changedPage = previousView.current !== null && previousView.current !== view;
    if (navigationType === "POP") window.scrollTo(0, scrollPositions.current.get(location.key) ?? 0);
    else if (changedPage) window.scrollTo(0, 0);
    previousView.current = view;
    return () => { scrollPositions.current.set(location.key, window.scrollY); };
  }, [location.key, location.pathname, navigationType]);

  return <AppShell view={info?.view ?? null} unread={unread} user={user.username} roleLabel={user.role_label} onLogout={onLogout} groups={nav?.groups}>
    <Routes>
      {VIEW_KEYS.map(view => {
        const route = PAGE_ROUTES[view];
        return route.tabs ? <Route key={view} path={route.path}>
          <Route index element={<Redirect to={routeHref(view)} />} />
          {route.tabs.map(tab => <Route key={tab.key} path={tab.slug} element={<RoutePage view={view} />} />)}
        </Route> : <Route key={view} path={route.path} element={<RoutePage view={view} />} />;
      })}
      <Route path="*" element={<LegacyOrNotFound nav={nav} settled={settled} />} />
    </Routes>
  </AppShell>;
}

function AppRoutes() {
  const [user, setUser] = useState<SessionUser | null>(() => loadSession());
  const [checking, setChecking] = useState(() => !!loadSession());
  const navigate = useNavigate();
  useEffect(() => {
    let active = true;
    if (!user) { setChecking(false); return; }
    verifySession().then(ok => { if (active) { if (ok === false) setUser(null); setChecking(false); } });
    return () => { active = false; };
  }, [user?.username]);
  useEffect(() => {
    const expired = () => { setUser(null); setChecking(false); };
    window.addEventListener(SESSION_EXPIRED, expired);
    return () => window.removeEventListener(SESSION_EXPIRED, expired);
  }, []);
  useEffect(() => {
    const username = user?.username ?? null;
    applyPrefs(loadPrefs(username)); void refreshPrefs(username);
  }, [user?.username]);
  const logout = () => { clearSession(); setUser(null); navigate("/login", { replace: true }); };
  return <Routes>
    <Route path="/login" element={<LoginRoute user={user} checking={checking} onLogin={setUser} />} />
    <Route element={<ProtectedRoute user={user} checking={checking} />}>
      <Route path="/*" element={user ? <Workspace key={user.username} user={user} onLogout={logout} /> : null} />
    </Route>
  </Routes>;
}

export default function App() { return <BrowserRouter><AppRoutes /></BrowserRouter>; }
