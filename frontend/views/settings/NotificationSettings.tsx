import { useCallback, useEffect, useState } from "react";
import { Bell, CalendarClock, Check, Eye, EyeOff, Info, LoaderCircle, Mail, Monitor, Save } from "lucide-react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Field, FieldDescription, FieldGroup, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { InputGroup, InputGroupAddon, InputGroupButton, InputGroupInput } from "@/components/ui/input-group";
import { Switch } from "@/components/ui/switch";
import { Separator } from "@/components/ui/separator";
import { Bone, Sweep } from "@/components/skeleton";
import { ToastHost, useToast } from "@/components/bits";
import { ApiError } from "@/lib/client";
import { fetchEmailSettings, fetchReminders, saveEmailSettings, saveReminders, type EmailInput, type EmailSettings, type Reminders } from "@/lib/settings";

const errorText = (error: unknown, fallback: string) => error instanceof ApiError ? error.message : fallback;
const stamp = (value: string | null) => value ? value.slice(0, 19).replace("T", " ") : "—";

export function NotificationSettings({ canEdit }: { canEdit: boolean }) {
  const [data, setData] = useState<Reminders | null>(null);
  const [email, setEmail] = useState<EmailSettings | null>(null);
  const [days, setDays] = useState("");
  const [station, setStation] = useState(true);
  const [smtpOn, setSmtpOn] = useState(false);
  const [host, setHost] = useState("");
  const [port, setPort] = useState("");
  const [from, setFrom] = useState("");
  const [cred, setCred] = useState("");
  const [reveal, setReveal] = useState(false);
  const [focused, setFocused] = useState(false);
  const [busy, setBusy] = useState(false);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const { items: toasts, show, dismiss } = useToast();

  const applyEmail = useCallback((next: EmailSettings) => {
    setEmail(next); setSmtpOn(next.enabled); setHost(next.host ?? "");
    setPort(next.port === null ? "" : String(next.port)); setFrom(next.from_addr ?? "");
    setCred(""); setReveal(false);
  }, []);
  const load = useCallback(async () => {
    try {
      const [reminders, smtp] = await Promise.all([fetchReminders(), fetchEmailSettings()]);
      setData(reminders); setStation(reminders.station_enabled);
      setDays(reminders.days_before === null ? "" : String(reminders.days_before));
      applyEmail(smtp); setLoadErr(null);
    } catch (error) { setLoadErr(errorText(error, "通知与告警配置读取失败")); }
  }, [applyEmail]);
  useEffect(() => { void load(); }, [load]);

  const smtpDirty = !!email && (smtpOn !== email.enabled || host !== (email.host ?? "") ||
    port !== (email.port === null ? "" : String(email.port)) || from !== (email.from_addr ?? "") || cred !== "");
  const remindersDirty = !!data && (station !== data.station_enabled || days !== (data.days_before === null ? "" : String(data.days_before)));
  const dirty = smtpDirty || remindersDirty;
  const disabled = !canEdit || busy;
  const masked = email?.has_credential && cred === "" && !focused;

  async function save() {
    if (!canEdit || busy || !dirty) return;
    setBusy(true);
    const errors: string[] = [];
    // Independent settings can partially succeed; only failed fields remain dirty.
    if (smtpDirty) {
      try {
        const body: EmailInput = { enabled: smtpOn, host: host.trim(), port: Number(port), from_addr: from.trim() };
        if (cred !== "") body.credential = cred;
        applyEmail(await saveEmailSettings(body));
      } catch (error) { errors.push(errorText(error, "邮件配置保存失败")); }
    }
    if (remindersDirty) {
      try {
        const next = await saveReminders(Number(days), station);
        setData(next); setStation(next.station_enabled);
        setDays(next.days_before === null ? "" : String(next.days_before));
      } catch (error) { errors.push(errorText(error, "提醒配置保存失败")); }
    }
    setBusy(false);
    if (errors.length) errors.forEach(message => show("err", message));
    else show("ok", "通知与告警配置已保存");
  }

  const latest = [data ? { by: data.days_updated_by, at: data.days_updated_at } : null,
    email ? { by: email.updated_by, at: email.updated_at } : null]
    .filter((item): item is { by: string | null; at: string } => !!item?.at)
    .sort((a, b) => Date.parse(b.at) - Date.parse(a.at))[0];

  return (
    <div className="settings-refined notification-settings" data-ui-surface="notifications-settings">
      <ToastHost items={toasts} onClose={dismiss} />
      {loadErr ? <Alert variant="destructive"><Info /><AlertDescription>{loadErr}<Button variant="outline" size="sm" onClick={load}>重新加载</Button></AlertDescription></Alert>
        : !data || !email ? <Card className="settings-panel relative overflow-hidden"><CardContent className="settings-loading">
          <Bone className="h-12 w-56" /><Bone className="h-24 w-full" />
          <div className="grid grid-cols-2 gap-4"><Bone className="h-32" /><Bone className="h-32" /></div>
          <Bone className="h-24 w-full" />
        </CardContent><Sweep /></Card>
        : <form className="settings-stack" onSubmit={event => { event.preventDefault(); void save(); }}>
          <Card className="settings-panel">
            <CardHeader className="settings-hero">
              <span className="settings-hero-icon"><CalendarClock /></span>
              <div><CardTitle role="heading" aria-level={2}>到期提醒</CardTitle><CardDescription>提前通知资产负责人，安排续期或回收</CardDescription></div>
              <Badge variant="secondary" className="settings-hero-badge">{!canEdit ? "只读配置" : dirty ? "有未保存更改" : latest ? <><Check />已保存</> : "待配置"}</Badge>
            </CardHeader>
            <CardContent className="settings-panel-body">
              <Field orientation="horizontal" className="notification-reminder" data-disabled={disabled}>
                <span className="notification-reminder-icon"><CalendarClock /></span>
                <div className="notification-reminder-copy">
                  <FieldLabel htmlFor="reminder-days">提醒提前天数</FieldLabel>
                  <FieldDescription>在资产到期前生成续期或回收提醒待办</FieldDescription>
                </div>
                <div className="notification-days">
                  <span>提前</span><InputGroup><InputGroupInput id="reminder-days" aria-label="到期提醒提前天数" type="number" min={1} max={365} required disabled={disabled} value={days} onChange={event => setDays(event.target.value)} /><InputGroupAddon align="inline-end">天</InputGroupAddon></InputGroup>
                </div>
              </Field>
            </CardContent>
          </Card>
          <Card className="settings-panel">
            <CardHeader className="settings-section-header"><div className="settings-section-title"><Bell /><CardTitle role="heading" aria-level={3}>通知渠道</CardTitle></div><CardDescription>选择接收到期提醒和系统告警的方式</CardDescription></CardHeader>
            <CardContent className="settings-panel-body">
              <div className="notification-channels">
                <div className="notification-channel" data-enabled={station}>
                  <span className="notification-channel-icon"><Monitor /></span>
                  <div className="notification-channel-copy"><label htmlFor="station-notifications">平台站内通知</label><p>通过通知中心接收提醒与待办</p></div>
                  <Switch id="station-notifications" aria-label="平台站内通知" checked={station} onCheckedChange={setStation} disabled={disabled} />
                  <span className="notification-channel-state">{station ? "已启用" : "未启用"}</span>
                </div>
                <div className="notification-channel" data-enabled={smtpOn}>
                  <span className="notification-channel-icon"><Mail /></span>
                  <div className="notification-channel-copy"><label htmlFor="smtp-notifications">邮件告警</label><p>发送到用户档案中配置的邮箱</p></div>
                  <Switch id="smtp-notifications" aria-label="邮件告警" checked={smtpOn} onCheckedChange={setSmtpOn} disabled={disabled} />
                  <span className="notification-channel-state">{smtpOn ? "已启用" : "未启用"}</span>
                </div>
              </div>
            </CardContent>
            <Separator />
            <CardHeader className="settings-section-header"><div className="settings-section-title"><Mail /><CardTitle role="heading" aria-level={3}>邮件服务配置</CardTitle></div><CardDescription>配置 SMTP 服务器和发件人信息，用于发送邮件通知</CardDescription></CardHeader>
            <CardContent className="settings-panel-body">
              <FieldGroup className="notification-smtp-grid">
                <Field data-disabled={disabled}><FieldLabel htmlFor="smtp-host">SMTP 服务器</FieldLabel><Input id="smtp-host" placeholder="smtp.example.com" required={smtpDirty && smtpOn} disabled={disabled} value={host} onChange={event => setHost(event.target.value)} /><FieldDescription>邮件服务商提供的服务器地址</FieldDescription></Field>
                <Field data-disabled={disabled}><FieldLabel htmlFor="smtp-port">SMTP 端口</FieldLabel><Input id="smtp-port" type="number" min={email.limits.port[0]} max={email.limits.port[1]} placeholder="465" required={smtpDirty && smtpOn} disabled={disabled} value={port} onChange={event => setPort(event.target.value)} /><FieldDescription>按邮件服务商的要求填写</FieldDescription></Field>
                <Field data-disabled={disabled}><FieldLabel htmlFor="smtp-from">发件人邮箱</FieldLabel><Input id="smtp-from" type="email" placeholder="admin@example.com" required={smtpDirty && smtpOn} disabled={disabled} value={from} onChange={event => setFrom(event.target.value)} /><FieldDescription>用于发送通知的邮箱地址</FieldDescription></Field>
                <Field data-disabled={disabled}><FieldLabel htmlFor="smtp-credential">发件人凭证</FieldLabel>
                  <InputGroup className="notification-credential"><InputGroupInput id="smtp-credential" type={reveal && cred ? "text" : "password"} placeholder={masked ? undefined : "输入密码或授权码"} autoComplete="new-password" disabled={disabled} value={cred} onChange={event => { setCred(event.target.value); if (!event.target.value) setReveal(false); }} onFocus={() => setFocused(true)} onBlur={() => setFocused(false)} />
                    {masked && <span className="notification-credential-mask" aria-hidden="true">••••••••••••</span>}
                    <InputGroupAddon align="inline-end"><InputGroupButton size="icon-xs" aria-label={reveal ? "隐藏凭证" : "查看凭证"} disabled={disabled || !cred} onClick={() => setReveal(value => !value)}>{reveal ? <EyeOff /> : <Eye />}</InputGroupButton></InputGroupAddon>
                  </InputGroup><FieldDescription>{email.has_credential ? "已保存凭证，留空保留现有凭证" : "填写邮箱密码或专用授权码"}</FieldDescription>
                </Field>
              </FieldGroup>
              <Alert className="notification-hint" role="note"><Info /><AlertDescription>{smtpOn ? "请确保接收人的用户档案已填写有效邮箱。" : "邮件告警尚未启用，可先保存邮件服务配置，稍后开启。"}</AlertDescription></Alert>
            </CardContent>
            <Separator />
            <div className="settings-save-bar">
              <div className="settings-save-meta"><Info /><span>{latest ? `上次保存：${latest.by ?? "—"} · ${stamp(latest.at)}` : "尚未保存过"}</span></div>
              {canEdit && <Button type="submit" disabled={busy || !dirty || days.trim() === ""}>{busy ? <LoaderCircle data-icon="inline-start" className="animate-spin" /> : <Save data-icon="inline-start" />}保存配置</Button>}
            </div>
          </Card>
        </form>}
    </div>
  );
}
