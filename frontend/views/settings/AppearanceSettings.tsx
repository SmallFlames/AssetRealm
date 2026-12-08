import type { ReactNode } from "react";
import { Check, Monitor, Moon, Palette, RotateCcw, Sun } from "lucide-react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { ACCENTS, DENSITIES, FONTS, RADII, MODES, DEFAULT_PREFS, FONT_STACKS, type UiPrefs } from "@/lib/ui-prefs";

const FONT_NAMES = { auto: "跟随系统", sans: "无衬线", serif: "衬线" };
const RADIUS_NAMES = { "0": "直角", "0.3": "微圆", "0.5": "适中", "0.75": "圆润", "1": "大圆角" };
const RADIUS_PREVIEW = { "0": 1, "0.3": 8, "0.5": 10, "0.75": 12, "1": 14 };
const MODE_NAMES = { system: "跟随系统", light: "浅色", dark: "深色" };
const DENSITY_GAP = { compact: 3, comfort: 5, roomy: 8, xlarge: 11 };

function PreferenceRow({ title, description, children }: { title: string; description: string; children: ReactNode }) {
  return <section className="appearance-row"><div className="appearance-row-copy"><h3>{title}</h3><p>{description}</p></div>{children}</section>;
}

function Option({ group, value, label, selected, children, className = "" }: {
  group: string; value: string; label: string; selected: boolean; children: ReactNode; className?: string;
}) {
  const id = `appearance-${group}-${value}`;
  return <label htmlFor={id} className={`appearance-option ${className}`} data-selected={selected}>
    <RadioGroupItem id={id} value={value} aria-label={label} />
    <span className="appearance-option-preview" aria-hidden="true">{children}</span>
    <span className="appearance-option-name">{label}</span>
  </label>;
}

function WindowPreview({ mode }: { mode: UiPrefs["mode"] }) {
  return <span className="appearance-window" data-mode={mode}>
    <span className="appearance-window-sidebar"><i /><i /><i /></span>
    <span className="appearance-window-main"><span className="appearance-window-heading" /><span className="appearance-window-stats"><i /><i /><i /></span><span className="appearance-window-lines"><i /><i /><i /></span></span>
    <span className="appearance-window-mode">{mode === "system" ? <Monitor /> : mode === "dark" ? <Moon /> : <Sun />}</span>
  </span>;
}

export function AppearanceSettings({ prefs, onChange }: { prefs: UiPrefs; onChange: (patch: Partial<UiPrefs>) => void }) {
  const accent = ACCENTS.find(a => a.id === prefs.accent) ?? ACCENTS[0];
  const isDefault = Object.entries(DEFAULT_PREFS).every(([key, value]) => prefs[key as keyof UiPrefs] === value);
  return <div className="settings-refined appearance-settings" data-ui-surface="appearance-settings">
    <div className="appearance-layout">
      <Card className="settings-panel appearance-options-panel">
        <CardHeader className="settings-hero">
          <span className="settings-hero-icon"><Palette /></span>
          <div><CardTitle role="heading" aria-level={2}>外观偏好</CardTitle><CardDescription>选择后即时应用并自动保存</CardDescription></div>
          <Badge variant="secondary" className="settings-hero-badge">仅当前账号</Badge>
        </CardHeader>
        <CardContent className="appearance-rows">
          <PreferenceRow title="界面主题" description="跟随系统或固定明暗模式">
            <RadioGroup aria-label="界面主题" value={prefs.mode} onValueChange={mode => onChange({ mode: mode as UiPrefs["mode"] })} className="appearance-options appearance-modes">
              {MODES.map(mode => <Option key={mode.id} group="mode" value={mode.id} label={MODE_NAMES[mode.id]} selected={prefs.mode === mode.id}><WindowPreview mode={mode.id} /></Option>)}
            </RadioGroup>
          </PreferenceRow>
          <PreferenceRow title="主题色" description="应用于按钮与选中状态">
            <RadioGroup aria-label="主题色" value={prefs.accent} onValueChange={color => onChange({ accent: color })} className="appearance-options appearance-colors">
              {ACCENTS.map(color => <Option key={color.id} group="accent" value={color.id} label={color.name} selected={prefs.accent === color.id} className="appearance-color-option"><span className="appearance-swatch" style={{ background: color.color }}><span style={{ background: color.ring }} /></span></Option>)}
            </RadioGroup>
          </PreferenceRow>
          <PreferenceRow title="界面字体" description="查看中英文的显示效果">
            <RadioGroup aria-label="界面字体" value={prefs.font} onValueChange={font => onChange({ font: font as UiPrefs["font"] })} className="appearance-options appearance-fonts">
              {FONTS.map(font => <Option key={font.id} group="font" value={font.id} label={FONT_NAMES[font.id]} selected={prefs.font === font.id}><span className="appearance-font-sample" style={{ fontFamily: FONT_STACKS[font.id] }}>资产 <b>Aa</b></span></Option>)}
            </RadioGroup>
          </PreferenceRow>
          <PreferenceRow title="圆角大小" description="调整卡片与控件的边角">
            <RadioGroup aria-label="圆角大小" value={prefs.radius} onValueChange={radius => onChange({ radius: radius as UiPrefs["radius"] })} className="appearance-options appearance-radii">
              {RADII.map(radius => <Option key={radius.id} group="radius" value={radius.id} label={RADIUS_NAMES[radius.id]} selected={prefs.radius === radius.id}><span className="appearance-radius-sample" style={{ borderRadius: RADIUS_PREVIEW[radius.id] }} /></Option>)}
            </RadioGroup>
          </PreferenceRow>
          <PreferenceRow title="列表密度" description="调整表格行高和信息间距">
            <RadioGroup aria-label="列表密度" value={prefs.density} onValueChange={density => onChange({ density: density as UiPrefs["density"] })} className="appearance-options appearance-densities">
              {DENSITIES.map(density => <Option key={density.id} group="density" value={density.id} label={density.name} selected={prefs.density === density.id}><span className="appearance-density-sample" style={{ gap: DENSITY_GAP[density.id] }}><i /><i /><i /></span></Option>)}
            </RadioGroup>
          </PreferenceRow>
        </CardContent>
        <div className="settings-save-bar"><div className="settings-save-meta"><Check /><span>偏好仅对当前账号生效</span></div><Button variant="outline" type="button" disabled={isDefault} onClick={() => onChange({ ...DEFAULT_PREFS })}><RotateCcw data-icon="inline-start" />恢复默认</Button></div>
      </Card>
      <aside className="appearance-preview-column">
        <Card className="settings-panel appearance-live-preview">
          <CardHeader className="settings-section-header"><div className="settings-section-title"><Monitor /><CardTitle role="heading" aria-level={3}>实时预览</CardTitle></div><CardDescription>在熟悉的清单中查看外观效果</CardDescription></CardHeader>
          <CardContent className="settings-panel-body">
            <div className="appearance-demo">
              <div className="appearance-demo-brand"><span><Palette /></span>AssetRealm</div>
              <div className="appearance-demo-body"><div className="appearance-demo-heading"><strong>用户清单</strong><span className="appearance-demo-button">添加用户</span></div>
                <div className="appearance-demo-stat"><span>用户总数</span><strong>24</strong></div>
                <Table aria-label="列表样式预览"><TableHeader><TableRow><TableHead>用户</TableHead><TableHead>状态</TableHead></TableRow></TableHeader><TableBody>{["系统管理员", "运维人员", "资产负责人"].map(name => <TableRow key={name}><TableCell>{name}</TableCell><TableCell><span className="appearance-demo-status">启用</span></TableCell></TableRow>)}</TableBody></Table>
              </div>
            </div>
            <div className="appearance-preview-summary"><span><i style={{ background: accent.color }} />{accent.name}</span><span>主题：{MODE_NAMES[prefs.mode]}</span><span>字体：{FONT_NAMES[prefs.font]}</span></div>
          </CardContent>
        </Card>
        <p className="appearance-preview-note">预览内容仅用于展示样式。实际页面会同步应用主题、字体、圆角和列表密度。</p>
      </aside>
    </div>
  </div>;
}
