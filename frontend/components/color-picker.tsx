import { useState, type KeyboardEvent, type PointerEvent as ReactPointerEvent } from "react";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Input } from "@/components/ui/input";
import { Palette } from "lucide-react";
import { NetworkTag } from "@/components/network-ui";
import { isSegHex, segColorHex } from "@/lib/segColor";

const clamp01 = (v: number) => Math.min(1, Math.max(0, v));

// 取色器：色板只有九档，用户想要的颜色未必在里面。
// 只做三件事——SAT/VALUE 面板、HUE 滑条、HEX 输入，全部走 inline style，不依赖 Tailwind 动态类名。
// 选色即时生效（不用"确定"按钮），弹窗底部给出这枚颜色在卡片上的实际观感。

type Hsv = { h: number; s: number; v: number };

function hexToHsv(hex: string): Hsv {
  const n = parseInt(hex.slice(1), 16);
  const r = ((n >> 16) & 255) / 255, g = ((n >> 8) & 255) / 255, b = (n & 255) / 255;
  const max = Math.max(r, g, b), min = Math.min(r, g, b), d = max - min;
  let h = 0;
  if (d) {
    if (max === r) h = ((g - b) / d) % 6;
    else if (max === g) h = (b - r) / d + 2;
    else h = (r - g) / d + 4;
    h *= 60;
    if (h < 0) h += 360;
  }
  return { h, s: max ? d / max : 0, v: max };
}

function hsvToHex({ h, s, v }: Hsv): string {
  const c = v * s;
  const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
  const m = v - c;
  const seg =
    h < 60 ? [c, x, 0] : h < 120 ? [x, c, 0] : h < 180 ? [0, c, x]
    : h < 240 ? [0, x, c] : h < 300 ? [x, 0, c] : [c, 0, x];
  const p = (u: number) => Math.round((u + m) * 255).toString(16).padStart(2, "0");
  return `#${p(seg[0])}${p(seg[1])}${p(seg[2])}`;
}

// 按下即拖动：监听挂在 window 上，指针滑出面板也继续改色，松手即停
function dragHandlers(onPoint: (fx: number, fy: number) => void) {
  const rel = (e: { clientX: number; clientY: number }, el: HTMLElement) => {
    const r = el.getBoundingClientRect();
    onPoint(clamp01((e.clientX - r.left) / r.width), clamp01((e.clientY - r.top) / r.height));
  };
  return {
    onPointerDown: (e: ReactPointerEvent<HTMLElement>) => {
      const el = e.currentTarget;
      rel(e, el);
      const move = (ev: PointerEvent) => rel(ev, el);
      const up = () => {
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
      };
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
    },
  };
}

interface Props {
  value: string;
  onChange: (hex: string) => void;
  // 预览用：把当前标签文字画进徽标，选色时能看到卡片上的真实效果
  sample?: string;
}

export function ColorPicker({ value, onChange, sample }: Props) {
  const hex = segColorHex(value);
  const [open, setOpen] = useState(false);
  const [hsv, setHsv] = useState<Hsv>(() => hexToHsv(hex));
  const [draft, setDraft] = useState<string | null>(null);

  const commit = (next: Hsv) => {
    setHsv(next);
    onChange(hsvToHex(next));
  };
  // 重开时以库里的值为准，避免上次拖到一半的中间态留下来
  const reopen = (next: boolean) => {
    setOpen(next);
    if (next) {
      setHsv(hexToHsv(hex));
      setDraft(null);
    }
  };

  const onAreaKey = (e: KeyboardEvent) => {
    const step = e.shiftKey ? 0.1 : 0.02;
    const dS = e.key === "ArrowRight" ? step : e.key === "ArrowLeft" ? -step : 0;
    const dV = e.key === "ArrowUp" ? step : e.key === "ArrowDown" ? -step : 0;
    if (!dS && !dV) return;
    e.preventDefault();
    commit({ h: hsv.h, s: clamp01(hsv.s + dS), v: clamp01(hsv.v + dV) });
  };

  const onHueKey = (e: KeyboardEvent) => {
    const step = e.shiftKey ? 10 : 1;
    const d =
      e.key === "ArrowRight" || e.key === "ArrowUp" ? step
      : e.key === "ArrowLeft" || e.key === "ArrowDown" ? -step : 0;
    if (!d) return;
    e.preventDefault();
    commit({ ...hsv, h: (hsv.h + d + 360) % 360 });
  };

  return (
    <Popover open={open} onOpenChange={reopen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          aria-label="自定义配色"
          aria-expanded={open}
          className="network-custom-color"
        >
          <span
            aria-hidden
            className="h-4 w-4 shrink-0 rounded-full border border-black/10"
            style={{ backgroundColor: hex }}
          />
          <Palette className="h-3.5 w-3.5" />
          自定义配色
        </button>
      </PopoverTrigger>
      <PopoverContent align="start" data-ui-surface="segments" className="network-color-popover w-[272px] max-w-[calc(100vw-32px)] border-border bg-popover p-4 text-popover-foreground shadow-lg">
        <div className="space-y-2.5">
          <div
            role="application"
            aria-label="饱和度与明度"
            tabIndex={0}
            onKeyDown={onAreaKey}
            {...dragHandlers((fx, fy) => commit({ ...hsv, s: fx, v: 1 - fy }))}
            className="relative h-28 w-full cursor-crosshair touch-none rounded-md outline-none ring-offset-2 focus-visible:ring-2 focus-visible:ring-[var(--brand-ring)]"
            style={{ backgroundColor: `hsl(${hsv.h} 100% 50%)` }}
          >
            <div className="pointer-events-none absolute inset-0 rounded-md bg-gradient-to-r from-white" />
            <div className="pointer-events-none absolute inset-0 rounded-md bg-gradient-to-t from-black" />
            <span
              className="pointer-events-none absolute h-3.5 w-3.5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white shadow-[0_0_0_1px_rgba(15,23,42,0.25)]"
              style={{ left: `${hsv.s * 100}%`, top: `${(1 - hsv.v) * 100}%`, backgroundColor: hex }}
            />
          </div>
          <div
            role="slider"
            aria-label="色相"
            aria-valuemin={0}
            aria-valuemax={359}
            aria-valuenow={Math.round(hsv.h)}
            tabIndex={0}
            onKeyDown={onHueKey}
            {...dragHandlers((fx) => commit({ ...hsv, h: Math.min(359, fx * 360) }))}
            className="relative h-2.5 w-full cursor-pointer touch-none rounded-full outline-none focus-visible:ring-2 focus-visible:ring-[var(--brand-ring)] focus-visible:ring-offset-2"
            style={{
              background:
                "linear-gradient(to right,#f00 0%,#ff0 17%,#0f0 33%,#0ff 50%,#00f 67%,#f0f 83%,#f00 100%)",
            }}
          >
            <span
              className="pointer-events-none absolute top-1/2 h-3.5 w-3.5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white shadow-[0_0_0_1px_rgba(15,23,42,0.25)]"
              style={{ left: `${(hsv.h / 360) * 100}%`, backgroundColor: `hsl(${hsv.h} 100% 50%)` }}
            />
          </div>
          <div className="flex items-center gap-2">
            <Input
              value={draft ?? hex.toUpperCase()}
              onChange={(e) => {
                const raw = e.target.value.trim();
                setDraft(raw);
                if (isSegHex(raw)) {
                  const next = raw.toLowerCase();
                  setHsv(hexToHsv(next));
                  onChange(next);
                }
              }}
              onBlur={() => setDraft(null)}
              maxLength={7}
              spellCheck={false}
              aria-label="色值"
              className="h-7 w-[92px] font-mono text-xs uppercase"
            />
            <NetworkTag color={hex}>{sample?.trim() || "标签预览"}</NetworkTag>
          </div>
        </div>
      </PopoverContent>
    </Popover>
  );
}
