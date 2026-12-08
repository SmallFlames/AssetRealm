import { useState } from "react";
import { Link } from "react-router-dom";
import { routeHref, type ViewKey } from "@/lib/routes";
import { AppTooltip } from "@/components/app-tooltip";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { Bell, Cpu, LayoutDashboard, LogOut, Menu, Map, Plug, Radar, Recycle as RecycleIcon, ScrollText, Server, Settings, Users, X, Activity } from "lucide-react";

export type { ViewKey, ViewProps } from "@/lib/routes";

interface NavItem {
  key: ViewKey;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
  badge?: number;
  desc?: string;
}

interface NavGroup {
  title: string;
  items: NavItem[];
}

export type { NavGroup, NavItem };

// DB 里存图标名，前端持有组件引用：映射表必须留在前端
export const ICON_MAP: Record<string, React.ComponentType<{ className?: string }>> = {
  LayoutDashboard, Cpu, Server, Plug, Radar, Map, ScrollText, Activity,
  Recycle: RecycleIcon, Bell, Users, Settings,
};

export function resolveIcon(name?: string | null) {
  return (name && ICON_MAP[name]) || Server;
}

export const NAV_GROUPS: NavGroup[] = [
  { title: "资产", items: [{ key: "dashboard", label: "总览", icon: LayoutDashboard }, { key: "physicalhosts", label: "物理机面板", icon: Cpu }, { key: "ledger", label: "虚拟机台账", icon: Server }] },
  { title: "数据源", items: [{ key: "pvehosts", label: "主机接入", icon: Plug }] },
  { title: "网络", items: [{ key: "ipscan", label: "地址探测", icon: Radar }, { key: "segments", label: "网段规划", icon: Map }] },
  { title: "合规", items: [{ key: "audit", label: "审计日志", icon: ScrollText }, { key: "liveness", label: "存活检测", icon: Activity }] },
  { title: "生命周期", items: [{ key: "recycle", label: "回收清单", icon: RecycleIcon }, { key: "notifications", label: "通知中心", icon: Bell }] },
  { title: "系统", items: [{ key: "masterdata", label: "用户管理", icon: Users }, { key: "settings", label: "系统设置", icon: Settings }] },
];

export const VIEW_META: Record<ViewKey, { title: string; desc: string }> = {
  dashboard: { title: "总览", desc: "全局资产与资源态势，呈现基础设施的规模、构成与变化" },
  physicalhosts: { title: "物理机面板", desc: "对比 PVE 节点的 CPU、内存与关注存储余量，按需查看主机与硬件详情" },
  ledger: { title: "虚拟机台账", desc: "自动采集技术字段 + 人工登记业务属性；Root 密码加密存储、掩码展示、访问留痕，定时 SSH 认证探测" },
  audit: { title: "审计日志", desc: "虚拟机全量变更留痕：采集差异 / 人工登记 / 状态跃迁 / 密码访问，仅记录不处置" },
  liveness: { title: "存活检测", desc: "多信号综合判定与状态留痕，仅记录不处置" },
  pvehosts: { title: "主机接入", desc: "以 PVE 账户密码获取 API Token，后端只读拉取节点与虚拟机信息，不做任何写操作" },
  ipscan: { title: "地址探测", desc: "只读扫描网段占用，交叉比对台账识别冲突与僵尸 IP，输出可直接分配的可用 IP" },
  segments: { title: "网段规划", desc: "CIDR / VLAN / 网关 / 可分配范围，由管理员统一维护" },
  recycle: { title: "回收清单", desc: "管理到期资产，跟踪回收处置进度，确保资产生命周期闭环" },
  notifications: { title: "通知中心", desc: "站内用户级通知 + 邮件告警双通道" },
  masterdata: { title: "用户管理", desc: "团队清单、用户档案与录入责任人；成员由各团队负责人自助维护" },
  settings: { title: "系统设置", desc: "同步周期、探测阈值、到期提醒与通知渠道可视化配置" },
};

// 已接真实库的视图：顶栏不再挂"演示数据"标记
// 地址探测这一页第五十一轮起五张卡全部现算（可分配/占用/可用来自池子，冲突与僵尸来自实扫结论
// × 今天的台账），页面上没有再留着写死的演示值，所以标记一并摘掉——徽标的判据是"整页都是真数据"
// 审计日志同理：第五十七轮起事件流、按 VM 聚合与顶部计数全部读 vm_change_logs，导出也是库里的全量
// 系统设置同理：第九十一轮起「采集与探测」的运行概况与调度时序读 GET /api/settings/schedule，
// 三栏周期读 GET/PUT /api/settings/probe，通知页那两卡读 reminders 与 email——整页没有写死的值了
// 通知中心同理：第九十五轮起名单、五枚角标、三格统计、通道状态全读 GET /api/notifications
// 总览第一百零一轮起读 GET /api/overview：台账规模、物理节点、规划网段、已登记 IP、电源构成、
// 资产标签、地址空间、近 30 天规模曲线全为现算真数。唯一没接的是「资源运行态势」那一块
// （节点指标现读不落库，库里没有历史采样），那块面板自己在第一百零一轮带了一枚「演示数据」
// 小标并把原因写在标旁——徽标原本的作用是"整页没有写死的值"，这一页由面板自己说哪一格还没接
const LIVE_DATA_VIEWS = new Set<ViewKey>(["masterdata", "pvehosts", "segments", "ledger", "physicalhosts", "ipscan", "audit", "recycle", "liveness", "settings", "notifications", "dashboard"]);

interface Props {
  view: ViewKey | null;
  unread: number;
  user: string;
  roleLabel: string;
  onLogout: () => void;
  groups?: NavGroup[];
  children: React.ReactNode;
}

function Brand() {
  return (
    <div className="flex items-center gap-2.5 px-1">
      <img src="/logo-mark.svg" alt="资界 AssetRealm" className="h-9 w-9" />
      <div className="text-[15px] font-semibold tracking-tight text-slate-900">资界 AssetRealm</div>
    </div>
  );
}

export default function AppShell({ view, unread, user, roleLabel, onLogout, groups, children }: Props) {
  const [mobileOpen, setMobileOpen] = useState(false);
  const navGroups = groups?.length ? groups : NAV_GROUPS;
  const nav = (
    <nav className="nav-scroll no-scrollbar flex-1 space-y-5 overflow-y-auto px-3 pt-4 pb-8">
      {navGroups.map((group) => (
        <div key={group.title}>
          <div className="px-2 pb-1.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400">{group.title}</div>
          <div className="space-y-0.5">
            {group.items.map((item) => {
              const Icon = item.icon;
              const active = view === item.key;
              return (
                <Link key={item.key} to={routeHref(item.key)} onClick={() => setMobileOpen(false)} aria-current={active ? "page" : undefined}
                  className={cn(
                    "flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-[13px] font-medium transition-colors duration-150 ease-out",
                    active
                      ? "bg-[var(--brand-soft)] text-[var(--brand)] shadow-[inset_2px_0_0_0_var(--brand)]"
                      : "text-slate-600 hover:bg-slate-100 hover:text-slate-900"
                  )}
                >
                  <Icon className={cn("h-4 w-4", active ? "text-[var(--brand)]" : "text-slate-400")} />
                  <span className="flex-1 text-left">{item.label}</span>
                  {(item.badge ?? (item.key === "notifications" ? unread : 0)) > 0 && (
                    <span className="grid h-4 min-w-4 place-items-center rounded-full bg-rose-500 px-1 text-[10px] font-semibold text-white">
                      {item.badge ?? unread}
                    </span>
                  )}
                </Link>
              );
            })}
          </div>
        </div>
      ))}
    </nav>
  );
  const activeItem = navGroups.flatMap((g) => g.items).find((i) => i.key === view);
  const fallback = view ? VIEW_META[view] : { title: "页面不存在", desc: "请检查页面地址，或从侧栏进入其他页面" };
  const meta = { title: activeItem?.label || fallback.title, desc: activeItem?.desc || fallback.desc };

  return (
    <div className="flex min-h-dvh bg-slate-50 text-slate-900">
      <aside className="fixed inset-y-0 left-0 z-30 hidden w-60 flex-col border-r border-slate-200 bg-white lg:flex">
        <div className="border-b border-slate-100 px-4 py-4"><Brand /></div>
        {nav}
        <div className="border-t border-slate-100 p-3">
          <div className="px-2 text-[11px] leading-relaxed text-slate-400">资界 AssetRealm · PVE 资产台账</div>
        </div>
      </aside>
      {mobileOpen && (
        <div className="fixed inset-0 z-50 lg:hidden">
          <div className="absolute inset-0 bg-black/50" onClick={() => setMobileOpen(false)} />
          <aside className="absolute inset-y-0 left-0 flex w-64 flex-col bg-white">
            <div className="flex items-center justify-between border-b border-slate-100 px-4 py-4"><Brand /><button onClick={() => setMobileOpen(false)} className="text-slate-400 hover:text-slate-700"><X className="h-5 w-5" /></button></div>
            {nav}
          </aside>
        </div>
      )}
      <div className="flex min-w-0 flex-1 flex-col lg:pl-60">
        <header className="sticky top-0 z-20 border-b border-slate-200 bg-white/85 backdrop-blur">
          <div className="flex items-center gap-3 px-4 py-3 sm:px-6">
            <button onClick={() => setMobileOpen(true)} className="rounded-md p-1.5 text-slate-500 hover:bg-slate-100 lg:hidden"><Menu className="h-5 w-5" /></button>
            <div className="min-w-0 flex-1"><h1 className="truncate text-[17px] font-semibold tracking-tight text-slate-900">{meta.title}</h1><p className="hidden truncate text-xs text-slate-500 sm:block">{meta.desc}</p></div>
            {view && !LIVE_DATA_VIEWS.has(view) && (
              <Badge variant="outline" className="border-amber-200 bg-amber-50 text-[11px] font-medium text-amber-700">演示数据</Badge>
            )}
            <Link to={routeHref("notifications")} aria-label="通知中心" className="relative rounded-md p-1.5 text-slate-500 hover:bg-slate-100">
              <Bell className="h-4.5 w-4.5" />
              {unread > 0 && <span className="absolute -right-0.5 -top-0.5 grid h-4 min-w-4 place-items-center rounded-full bg-rose-500 px-1 text-[10px] font-semibold text-white">{unread}</span>}
            </Link>
            <div className="flex items-center gap-2 border-l border-slate-200 pl-3">
              <div className="grid h-7 w-7 place-items-center rounded-full bg-[var(--brand)] text-[11px] font-semibold uppercase text-white">{user.slice(0, 2)}</div>
              <div className="hidden leading-tight sm:block"><div className="text-xs font-medium text-slate-800">{user}</div><div className="text-[10px] text-slate-500">{roleLabel}</div></div>
              <AppTooltip content="退出登录"><button onClick={onLogout} aria-label="退出登录" className="ml-1 rounded-md p-1.5 text-slate-400 transition hover:bg-rose-50 hover:text-rose-600">
                <LogOut className="h-4 w-4" />
              </button></AppTooltip>
            </div>
          </div>
        </header>
        <main className="flex-1 px-4 py-5 sm:px-6">{children}</main>
      </div>
    </div>
  );
}
