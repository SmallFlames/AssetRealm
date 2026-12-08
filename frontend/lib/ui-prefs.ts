// 界面偏好（系统设置 → 主题与风格）：库是唯一真相，localStorage 只是首帧缓存。
// 首帧同步应用缓存防闪，随后向 /me/preferences 拉真值覆盖；每次改动缓存先落、
// 服务器异步跟上。缓存与库都按登录账号分键——同一台电脑换个账号登录，
// 既不闪上个账号的主题，也写不进别人的偏好。
import { loadSession } from "./auth";
import { fetchPreferences, savePreferences } from "./prefs";

export type ThemeMode = "system" | "light" | "dark";
export type FontPref = "auto" | "sans" | "serif";
export type RadiusPref = "0" | "0.3" | "0.5" | "0.75" | "1";
export type Density = "compact" | "comfort" | "roomy" | "xlarge";

export interface UiPrefs {
  mode: ThemeMode;
  accent: string;
  font: FontPref;
  radius: RadiusPref;
  density: Density;
}

export interface AccentPreset {
  id: string;
  name: string;
  color: string;
  soft: string;
  border: string;
  strong: string;
  ring: string;
}

export const ACCENTS: AccentPreset[] = [
  { id: "blue", name: "商务蓝", color: "#1e40af", soft: "#eff6ff", border: "#bfdbfe", strong: "#1e3a8a", ring: "#3b82f6" },
  { id: "indigo", name: "靛蓝", color: "#3730a3", soft: "#eef2ff", border: "#c7d2fe", strong: "#312e81", ring: "#6366f1" },
  { id: "cyan", name: "海青", color: "#0e7490", soft: "#ecfeff", border: "#a5f3fc", strong: "#155e75", ring: "#06b6d4" },
  { id: "slate", name: "石墨", color: "#334155", soft: "#f1f5f9", border: "#cbd5e1", strong: "#1e293b", ring: "#64748b" },
  { id: "green", name: "墨绿", color: "#047857", soft: "#ecfdf5", border: "#a7f3d0", strong: "#065f46", ring: "#10b981" },
  { id: "violet", name: "绛紫", color: "#7c3aed", soft: "#f5f3ff", border: "#ddd6fe", strong: "#6d28d9", ring: "#8b5cf6" },
  { id: "orange", name: "暖橙", color: "#c2410c", soft: "#fff7ed", border: "#fed7aa", strong: "#9a3412", ring: "#f97316" },
  { id: "rose", name: "玫瑰", color: "#be123c", soft: "#fff1f2", border: "#fecdd3", strong: "#9f1239", ring: "#fb7185" },
];

export const DENSITIES: { id: Density; name: string }[] = [
  { id: "compact", name: "紧凑" },
  { id: "comfort", name: "默认" },
  { id: "roomy", name: "宽松" },
  { id: "xlarge", name: "超大" },
];

export const FONTS: { id: FontPref; name: string }[] = [
  { id: "auto", name: "Auto" },
  { id: "sans", name: "Sans" },
  { id: "serif", name: "Serif" },
];

export const RADII: { id: RadiusPref; name: string }[] = [
  { id: "0", name: "0" },
  { id: "0.3", name: "0.3" },
  { id: "0.5", name: "0.5" },
  { id: "0.75", name: "0.75" },
  { id: "1", name: "1.0" },
];

export const MODES: { id: ThemeMode; name: string }[] = [
  { id: "system", name: "系统" },
  { id: "light", name: "浅色" },
  { id: "dark", name: "深色" },
];

export const DEFAULT_PREFS: UiPrefs = {
  mode: "system",
  accent: "blue",
  font: "auto",
  radius: "0.5",
  density: "comfort",
};

// 圆角档位 → 全局 --radius。默认档 0.5 = 0.625rem，与 design token 的默认值一致
const RADIUS_PX: Record<RadiusPref, string> = {
  "0": "0.0625rem",
  "0.3": "0.5rem",
  "0.5": "0.625rem",
  "0.75": "0.75rem",
  "1": "0.875rem",
};

export const FONT_STACKS: Record<FontPref, string> = {
  auto: `"Inter", "Inter Fallback", system-ui, -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif`,
  sans: `system-ui, -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif`,
  serif: `Georgia, "Times New Roman", "Songti SC", SimSun, serif`,
};

const CACHE_PREFIX = "assetrealm.ui-prefs.v1";
const keyOf = (username: string | null) => `${CACHE_PREFIX}.${username ?? "guest"}`;

export function accentOf(id: string): AccentPreset {
  return ACCENTS.find((a) => a.id === id) ?? ACCENTS[0];
}

const oneOf = <T extends string>(v: unknown, list: readonly T[], fallback: T): T =>
  list.includes(v as T) ? (v as T) : fallback;

/**
 * 只认形状不认语义：必须是对象、五个字段只要出现就得是字符串，
 * 取值不在枚举里的字段按默认档回退（后端只校验形状，语义垃圾到这里消化）。
 * 形状不合返回 null，调用方按"没配过"处理。
 */
export function parseUiPrefs(value: unknown): UiPrefs | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const p = value as Record<string, unknown>;
  for (const k of ["mode", "accent", "font", "radius", "density"] as const) {
    if (p[k] !== undefined && typeof p[k] !== "string") return null;
  }
  return {
    mode: oneOf(p.mode, ["system", "light", "dark"] as const, DEFAULT_PREFS.mode),
    accent: ACCENTS.some((a) => a.id === p.accent) ? String(p.accent) : DEFAULT_PREFS.accent,
    font: oneOf(p.font, ["auto", "sans", "serif"] as const, DEFAULT_PREFS.font),
    radius: oneOf(p.radius, ["0", "0.3", "0.5", "0.75", "1"] as const, DEFAULT_PREFS.radius),
    density: oneOf(p.density, ["compact", "comfort", "roomy", "xlarge"] as const, DEFAULT_PREFS.density),
  };
}

// 首帧缓存读：形状不合（手改过 localStorage / 旧版本残留）就当没配过
export function loadPrefs(username: string | null): UiPrefs {
  let raw: unknown = null;
  try {
    raw = JSON.parse(localStorage.getItem(keyOf(username)) ?? "null");
  } catch {
    raw = null;
  }
  return parseUiPrefs(raw) ?? { ...DEFAULT_PREFS };
}

function writeCachedPrefs(username: string | null, prefs: UiPrefs): void {
  if (!username) return;
  try {
    localStorage.setItem(keyOf(username), JSON.stringify(prefs));
  } catch {
    // 隐私模式或配额满：偏好照样在本次会话里生效，只是不留到下次，不该打扰用户
  }
}

// 保存：缓存立即落（下次首帧不闪），服务器异步跟（库是唯一真相）。
// 同步失败只记日志：本地本次会话照常生效，下一次保存会再试；
// 点一张卡片不该被网络抖动打断，代价是换设备后可能拿不到这最后一次改动
export function savePrefs(username: string | null, prefs: UiPrefs): void {
  writeCachedPrefs(username, prefs);
  if (!username) return;
  void savePreferences({ "ui.theme": prefs }).catch((e) => {
    console.warn("界面偏好同步到服务器失败", e);
  });
}

// 启动/换账号/打开设置页时向服务器拉真值并覆盖本地；形状不合或拿不到就当没配过（沿用缓存那份）
export async function refreshPrefs(username: string | null): Promise<UiPrefs | null> {
  if (!username) return null;
  try {
    const data = await fetchPreferences();
    const p = parseUiPrefs(data["ui.theme"]);
    if (!p) return null;
    writeCachedPrefs(username, p);
    applyPrefs(p);
    return p;
  } catch {
    return null;
  }
}

// 把偏好写进 <html>：主题色/圆角/字体走内联 CSS 变量（覆盖 :root 默认档），密度走 data 属性。
// 必须在 React 首次渲染前调用，避免首帧闪回默认档。
export function applyPrefs(prefs: UiPrefs) {
  const a = accentOf(prefs.accent);
  const root = document.documentElement;
  const dark = resolveDark(prefs.mode);
  if (dark) {
    // 深色下浅色档位没法用：品牌主色提亮（前景文字/图标），soft/border 换成同色相的半透明暗调
    root.style.setProperty("--brand", `color-mix(in srgb, ${a.color} 55%, #cbd5e1)`);
    root.style.setProperty("--brand-soft", `color-mix(in srgb, ${a.color} 22%, transparent)`);
    root.style.setProperty("--brand-border", `color-mix(in srgb, ${a.color} 45%, transparent)`);
    root.style.setProperty("--brand-strong", `color-mix(in srgb, ${a.color} 72%, white)`);
    root.style.setProperty("--brand-ring", a.ring);
    root.style.setProperty("--primary", a.color);
    root.style.setProperty("--accent", `color-mix(in srgb, ${a.color} 18%, transparent)`);
    root.style.setProperty("--accent-foreground", `color-mix(in srgb, ${a.color} 55%, #cbd5e1)`);
    root.style.setProperty("--ring", a.ring);
    root.style.setProperty("--sidebar-primary", a.color);
    root.style.setProperty("--sidebar-accent", `color-mix(in srgb, ${a.color} 18%, transparent)`);
    root.style.setProperty("--sidebar-accent-foreground", `color-mix(in srgb, ${a.color} 55%, #cbd5e1)`);
    root.style.setProperty("--sidebar-ring", a.ring);
    root.dataset.theme = "dark";
  } else {
    root.style.setProperty("--brand", a.color);
    root.style.setProperty("--brand-soft", a.soft);
    root.style.setProperty("--brand-border", a.border);
    root.style.setProperty("--brand-strong", a.strong);
    root.style.setProperty("--brand-ring", a.ring);
    root.style.setProperty("--primary", a.color);
    root.style.setProperty("--accent", a.soft);
    root.style.setProperty("--accent-foreground", a.color);
    root.style.setProperty("--ring", a.ring);
    root.style.setProperty("--sidebar-primary", a.color);
    root.style.setProperty("--sidebar-accent", a.soft);
    root.style.setProperty("--sidebar-accent-foreground", a.color);
    root.style.setProperty("--sidebar-ring", a.ring);
    delete root.dataset.theme;
  }
  root.style.setProperty("--font-sans", FONT_STACKS[prefs.font]);
  root.style.setProperty("--radius", RADIUS_PX[prefs.radius]);
  root.dataset.density = prefs.density;
}

function resolveDark(mode: ThemeMode): boolean {
  return mode === "dark" || (mode === "system" && window.matchMedia("(prefers-color-scheme: dark)").matches);
}

// 模式为「系统」时，操作系统切浅/深色要跟着动；其余模式这个监听器无事可做
const systemMedia = typeof window !== "undefined" ? window.matchMedia("(prefers-color-scheme: dark)") : null;
if (systemMedia?.addEventListener) {
  systemMedia.addEventListener("change", () => {
    const prefs = loadPrefs(loadSession()?.username ?? null);
    if (prefs.mode === "system") applyPrefs(prefs);
  });
}
