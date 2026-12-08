// 标签配色的单一来源：网段规划弹窗用它选色，地址探测页用它描卡片轮廓。
// 这里一律用色值而不是 Tailwind 类名：取色器允许任意颜色，`border-${hex}` 这类拼出来的类名会被打包器摇掉，
// 而 inline style 无论颜色来自色板还是取色器都走同一条渲色路径。
export const SEG_COLORS = [
  { key: "sky", label: "天蓝", hex: "#0ea5e9" },
  { key: "indigo", label: "靛蓝", hex: "#4f46e5" },
  { key: "violet", label: "紫罗兰", hex: "#8b5cf6" },
  { key: "fuchsia", label: "品红", hex: "#c026d3" },
  { key: "rose", label: "玫红", hex: "#e11d48" },
  { key: "amber", label: "琥珀", hex: "#d97706" },
  { key: "emerald", label: "翠绿", hex: "#059669" },
  { key: "teal", label: "青碧", hex: "#0d9488" },
  { key: "slate", label: "石墨", hex: "#64748b" },
] as const;

export const DEFAULT_SEG_COLOR = SEG_COLORS[0];

const HEX_RE = /^#[0-9a-f]{6}$/;

// 早期记录里 color 存的是色板 key（sky…），取色器上线后统一存 #rrggbb，读到旧值时先归一化
export function segColorHex(color: string | null | undefined): string {
  const v = (color ?? "").trim().toLowerCase();
  if (HEX_RE.test(v)) return v;
  return SEG_COLORS.find((c) => c.key === v)?.hex ?? DEFAULT_SEG_COLOR.hex;
}

export function isSegHex(v: string): boolean {
  return HEX_RE.test(v.trim().toLowerCase());
}

function parse(hex: string): [number, number, number] {
  const n = parseInt(hex.slice(1), 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

function toHex(r: number, g: number, b: number): string {
  const c = (v: number) => Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, "0");
  return `#${c(r)}${c(g)}${c(b)}`;
}

// 与白色按比例混合：t 越大越浅，用来生成徽点底色与卡片轮廓
function lighten(hex: string, t: number): string {
  const [r, g, b] = parse(hex);
  return toHex(r + (255 - r) * t, g + (255 - g) * t, b + (255 - b) * t);
}

// 与深蓝黑混合：保住色相同时把亮度压下去，浅色系（黄、青）也能落在白底上读得清
function darken(hex: string, t: number): string {
  const [r, g, b] = parse(hex);
  const ink = [12, 18, 30];
  return toHex(r + (ink[0] - r) * t, g + (ink[1] - g) * t, b + (ink[2] - b) * t);
}

function luminance([r, g, b]: [number, number, number]): number {
  const f = (c: number) => {
    const v = c / 255;
    return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
}

function contrast(a: [number, number, number], b: [number, number, number]): number {
  const l1 = luminance(a), l2 = luminance(b);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

// 文字色按底色压暗到对比度 4.5（AA）为止：色板里的中深色一压就够，
// 用户从取色器挑了近白/亮黄时继续加力，最深压到 0.85，避免徽标写成"白底浅字"看不见。
function readableText(bgHex: string, fgHex: string): string {
  const bg = parse(bgHex), base = parse(fgHex);
  let best = fgHex;
  for (let t = 0; t <= 0.85; t += 0.05) {
    best = darken(fgHex, t);
    if (contrast(parse(best), bg) >= 4.5) return best;
  }
  return best;
}

export interface SegTint {
  hex: string;
  chipBg: string;
  chipBorder: string;
  chipText: string;
  cardBorder: string;
}

// 一个色值派生出一套浅色配色：底色接近白、边框中等、文字压暗，与页面原有的 -50/-300/800 观感一致
export function segTint(color: string | null | undefined): SegTint {
  const hex = segColorHex(color);
  const chipBg = lighten(hex, 0.92);
  return {
    hex,
    chipBg,
    chipBorder: lighten(hex, 0.66),
    chipText: readableText(chipBg, darken(hex, 0.55)),
    cardBorder: lighten(hex, 0.6),
  };
}

// 徽标的 inline style：三处（网段规划表格、可用 IP 池、网段概览）都从这里取，渲色口径只有一份
export function chipStyle(color: string | null | undefined) {
  const t = segTint(color);
  return { backgroundColor: t.chipBg, borderColor: t.chipBorder, color: t.chipText };
}
