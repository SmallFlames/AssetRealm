// 每用户界面偏好。库是唯一真相，localStorage 只是首帧缓存：
// 等一次接口再把列收窄，用户看到的就是"整表闪一下"，内部工具里这一下最掉价。
import { req } from "@/lib/client";

export const LEDGER_COLUMNS_KEY = "ledger.columns";

// 缓存按账号分键，不按浏览器：同一台电脑换个账号登录，上个账号藏掉的列
// 既不该在新账号的首帧里闪一下，也不该被新账号顺手写进别人的视图里
const CACHE_PREFIX = "assetrealm.prefs.v1";
const cacheKey = (user: string) => `${CACHE_PREFIX}.${user}`;

/**
 * 列显隐的两份清单，按栏位的默认可见性分工，一个栏位只会落在其中一份里：
 *   hidden —— 默认摊开的栏，用户关掉才记
 *   shown  —— 默认收着的栏（如 MAC），用户打开才记
 * 为什么非要第二份：只存 hidden 的话，"没存过" 和 "存过但里面没有这一栏" 长得一样，
 * 老行里不含新加的默认收起栏，一升级就替用户把它摊开了——那不是他的选择。
 */
export interface LedgerCols {
  hidden: string[];
  shown: string[];
}

export const EMPTY_COLS: LedgerCols = { hidden: [], shown: [] };

export const fetchPreferences = () => req<Record<string, unknown>>("/me/preferences");
export const savePreferences = (prefs: Record<string, unknown>) =>
  req<Record<string, unknown>>("/me/preferences", { method: "PUT", body: JSON.stringify({ prefs }) });

const asStrings = (a: unknown) =>
  Array.isArray(a) ? a.filter((k): k is string => typeof k === "string") : [];

/**
 * 只认形状不认语义：两份清单各自是字符串数组，缺的那份按空处理
 * （库里升级前的老行只有 hidden，那是合法值，不是坏数据）。
 * 形状不合返回 null，调用方按"没配过"处理。
 */
export function parseLedgerCols(value: unknown): LedgerCols | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const o = value as { hidden?: unknown; shown?: unknown };
  for (const k of ["hidden", "shown"] as const) {
    if (o[k] !== undefined && !Array.isArray(o[k])) return null;
  }
  return { hidden: asStrings(o.hidden), shown: asStrings(o.shown) };
}

// 缓存里只放这一份，形状不合（手改过 localStorage / 旧版本残留）就当没缓存
export function readCachedCols(user: string): LedgerCols | null {
  if (!user) return null;
  try {
    const raw = localStorage.getItem(cacheKey(user));
    if (!raw) return null;
    return parseLedgerCols((JSON.parse(raw) as { columns?: unknown } | null)?.columns);
  } catch {
    return null;
  }
}

export function writeCachedCols(cols: LedgerCols, user: string): void {
  if (!user) return;
  try {
    localStorage.setItem(cacheKey(user), JSON.stringify({ columns: cols }));
  } catch {
    // 隐私模式或配额满：偏好照样能在本次会话里用，只是不留到下次，不该打扰用户
  }
}

// 另一个标签页改了列，这一页跟着改：localStorage 的 storage 事件只在别的页签里触发，
// 键里带着账号，所以只有同一个账号的另一页会惊动这一页
export function subscribeCachedCols(user: string, onChange: (cols: LedgerCols) => void): () => void {
  const handler = (e: StorageEvent) => {
    if (e.key !== cacheKey(user)) return;
    const cached = readCachedCols(user);
    if (cached) onChange(cached);
  };
  window.addEventListener("storage", handler);
  return () => window.removeEventListener("storage", handler);
}
