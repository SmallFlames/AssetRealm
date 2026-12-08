// 侧边栏菜单从后端 nav_menus 读取；后端不可达或数据异常时回落前端内置菜单。
import { VIEW_META, resolveIcon, type NavGroup, type ViewKey } from "@/components/AppShell";
import { getToken } from "@/lib/auth";

export interface MenuApiItem {
  key: string;
  label: string;
  icon: string | null;
  route_path: string | null;
  desc: string | null;
}

export interface MenuApiGroup {
  key: string;
  label: string;
  items: MenuApiItem[];
}

export interface ResolvedNav {
  groups: NavGroup[];
  // Legacy bookmark aliases only. Standard route URLs are owned by lib/routes.ts.
  pathByView: Partial<Record<ViewKey, string>>;
}

// 组件映射表在前端：DB 里出现但前端不认识的 key 直接忽略
const KNOWN_KEYS = new Set<string>(Object.keys(VIEW_META));

export async function fetchMenus(): Promise<MenuApiGroup[] | null> {
  const token = getToken();
  if (!token) return null;
  try {
    const res = await fetch("/api/menus", { headers: { Authorization: `Bearer ${token}` } });
    if (!res.ok) return null;
    const data = await res.json();
    return Array.isArray(data) ? (data as MenuApiGroup[]) : null;
  } catch {
    return null;
  }
}

export function menusToNav(data: MenuApiGroup[] | null): ResolvedNav | null {
  if (!data) return null;
  const pathByView: Partial<Record<ViewKey, string>> = {};
  const groups: NavGroup[] = [];

  for (const g of data) {
    const items: NavGroup["items"] = [];
    for (const item of g.items ?? []) {
      if (!KNOWN_KEYS.has(item.key)) {
        console.warn("[menus] 前端无对应组件，已忽略:", item.key);
        continue;
      }
      const key = item.key as ViewKey;
      items.push({
        key,
        label: item.label || VIEW_META[key].title,
        icon: resolveIcon(item.icon),
        desc: item.desc || undefined,
      });
      if (item.route_path) pathByView[key] = item.route_path;
    }
    if (items.length) groups.push({ title: g.label, items });
  }

  return groups.length ? { groups, pathByView } : null;
}
