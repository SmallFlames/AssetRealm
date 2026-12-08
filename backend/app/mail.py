"""
邮件通道：SMTP 配置存在哪、这一封信怎么发出去、发完留下什么账，以及系统设置页那只
「通知渠道 / SMTP 配置」卡片的接口（`GET|PUT /api/settings/email`、`POST /api/settings/email/test`）。

**配置住在 `system_settings`，与 `sync.*`/`liveness.*`/`recycle.*` 同一存放处**：一个键一个值，
读者写在键名里。0039 曾把 `notify.email.*` 两条删净（那时页面摆着输入框、代码里零读者），
本轮把这一条链路真的接起来，所以按键重新种回（迁移 0043）——页面上摆的每一栏都得有真读者。

**发件人凭证只进不出**：库里存的是 Fernet 密文（与主机密码同一把钥匙 `PVE_ENC_KEY`），
`GET` 只回 `has_credential` 这一个布尔，任何接口都不回明文、也不回密文；`PUT` 省略这一栏
就是保留库里那份，给了新值才覆盖——续期口令不必先读一次明文，而那一次读本来就做不到。

**开关是这条链路的总闸，判据只有一处**（`read_config().enabled`，发送入口先问它）：关掉之后
连测试发送也发不出去。把开关做成"只管排程、不管手点"，页面那句话就成了半句实话。

**加密方式没做成一栏配置**，因为页面没有这一栏，也不该有：端口 465 走隐式 TLS，其余端口
先 EHLO 问服务器支不支持 STARTTLS——支持就升级再登录，不支持就直接发。写死一种会在另一种
服务器上连不上，加一栏则是让人去猜一个他的服务器根本不给选的东西。

**发出去的信一行不留、发不出去的事全留**：`email_logs` 记的是「这一轮投给某个收件人，
服务器收下了没有、失败时它回了几」，不含正文（正文是配置项的派生值，且会随文案改动而失真，
留下只会变成第二份真值）。收件人不挂外键：测试发送的收件人可以根本不是一个用户，
而留痕要比 `users` 行活得久——与 `job_runs` 同一个理由。
"""
from __future__ import annotations

import json
import re
import smtplib
import socket
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator

from . import oplog
from .db import connect, session
from .deps import current_user, editor_user
from .logger import get_logger
from .secrets_box import decrypt_password, encrypt_password
from .settings import setting_value

log = get_logger("mail")

router = APIRouter(tags=["邮件通知"])

# ------------------------------------------------------------------ 配置键（唯一出处）

ENABLED_KEY = "notify.email.enabled"
HOST_KEY = "notify.email.host"
PORT_KEY = "notify.email.port"
FROM_KEY = "notify.email.from_addr"
CRED_KEY = "notify.email.credential_enc"

SETTING_KEYS = (ENABLED_KEY, HOST_KEY, PORT_KEY, FROM_KEY, CRED_KEY)

SETTING_LABEL = {
    ENABLED_KEY: "邮件通知总开关",
    HOST_KEY: "SMTP 服务器地址",
    PORT_KEY: "SMTP 端口",
    FROM_KEY: "发件人邮箱（也是 SMTP 登录账号）",
    CRED_KEY: "发件人凭证（Fernet 密文，接口不回明文）",
}

# 值域只在这一份：接口挡的、页面 max 的都从 `limits` 下发，两处各写一份迟早打脸。
PORT_MIN, PORT_MAX = 1, 65535
# 465 是隐式 TLS 的惯例端口；其余端口问 STARTTLS。这是代码里唯一一处端口判断。
SSL_PORT = 465
# 一整封信的预算：连接 + 握手 + 登录 + 投递。DNS 挂了或对方防火墙静默丢包时，
# 没有超时这条请求会一直挂着。上限给到 30 秒是因为反代那一头 60 秒会自己断。
TIMEOUT_SEC = 30
# 一轮最多投这么多收件人：排程那批到期提醒真接进来时靠它挡住"一次改错判据把全员都发一遍"。
MAX_RECIPIENTS = 50

# 发信通道。留痕表那一栏 `kind` 的取值与此同源（与 `job_runs.job_key` 同一口径：
# 合法性由代码判，不在库里为它建配置行）。测试与事件收件箱各有一条受控发送入口。
MAIL_TEST = "test"
# ``notification`` 由 notification_inbox 的投递队列调用；测试与真实事件共用同一条
# SMTP 发送和 email_logs 留痕链路，不能各写一份发信逻辑。
MAIL_NOTIFICATION = "notification"
MAIL_KINDS = (MAIL_TEST, MAIL_NOTIFICATION)

# 报错文案与审计留痕里"这是哪一栏"的说法。中文只写在这一处：`missing_fields`、页面、
# 留痕三处看的是同一份，不会有某一处写成"SMTP 主机"而另一处写成"服务器地址"。
FIELD_LABEL = {
    ENABLED_KEY: "邮件通知总开关",
    HOST_KEY: "SMTP 服务器地址",
    PORT_KEY: "SMTP 端口",
    FROM_KEY: "发件人邮箱",
    CRED_KEY: "发件人凭证",
}

_HOST_RE = re.compile(r"^[A-Za-z0-9._-]{1,253}$")
_ADDR_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def _valid_host(host: str) -> str:
    """域名或 IPv4 字面量，不接受 `smtp://` 前缀与端口混写。"""
    if not _HOST_RE.match(host) or host.startswith(".") or host.endswith("."):
        raise ValueError("SMTP 服务器地址请写成 smtp.example.com 或 192.168.1.1 这样，不带协议头")
    return host


def _valid_addr(addr: str, label: str) -> str:
    if not _ADDR_RE.match(addr):
        raise ValueError(f"{label}请写成 name@example.com")
    return addr


# ------------------------------------------------------------------ 配置的读与写
# 凭证那一栏进审计的写法用 `oplog.CRED_SET` / `oplog.CRED_CHANGED`：那一栏的明文与密文都不进审计。


def _log_setting(cur, user, key: str, old, new, action: str = "update") -> None:
    """设置页 SMTP 那一栏改了一笔就留一行，五栏同属一次保存（同一只批次号）。

    栏名与报错文案同源（`FIELD_LABEL`）。`old`/`new` 由调用方给成**已经能直接看的**文本：
    端口和开关走 `oplog.value_text`，凭证那一路只给结论，绝不把 `req.credential` 或密文递进来。
    """
    oplog.insert(cur, event_type="platform_op", object_type="setting", action=action,
                 field=FIELD_LABEL[key], old=old, new=new, user=user,
                 ref=key, label=FIELD_LABEL[key])


@dataclass(frozen=True)
class EmailConfig:
    """此刻库里那份配置。`cipher` 只在进程内传给解密函数，永不出接口。"""
    enabled: bool
    host: str | None
    port: int | None
    from_addr: str | None
    cipher: str | None

    @property
    def has_credential(self) -> bool:
        return bool(self.cipher)


def _raw(cur, key: str, vals: dict | None = None):
    """一条键的 JSON 值；那一行不存在就是 None。读不出类型也当 None——不猜。

    `vals` 是 `settings.snapshot` 一次端回来的那一份：给了就不再发查询。这条链路原先五栏各问
    一次，在这一台库上就是五次往返、实测 195.6ms（单条 `SELECT 1` 30~36ms），而通知页每一轮
    判据都要问它一次。**解析和值域仍然只在这几只函数里判**，快照里躺的还是库里那一列。
    """
    raw = setting_value(cur, key, vals)
    if raw is None:
        return None
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return None


def read_config(cur, vals: dict | None = None) -> EmailConfig:
    """一次读出五栏。端口存歪了（非整数、值域外）就当没配，而不是拿 465 顶上。"""
    port = _raw(cur, PORT_KEY, vals)
    return EmailConfig(
        enabled=bool(_raw(cur, ENABLED_KEY, vals)),
        host=(lambda v: v if isinstance(v, str) and v else None)(_raw(cur, HOST_KEY, vals)),
        port=port if isinstance(port, int) and not isinstance(port, bool)
             and PORT_MIN <= port <= PORT_MAX else None,
        from_addr=(lambda v: v if isinstance(v, str) and v else None)(_raw(cur, FROM_KEY, vals)),
        cipher=(lambda v: v if isinstance(v, str) and v else None)(_raw(cur, CRED_KEY, vals)),
    )


def missing_fields(cfg: EmailConfig) -> list[str]:
    """还差哪几栏（按页面顺序）。**发送入口挡的就是这一份**，所以页面那句"配置不全"
    与真发不出去时那句报错永远不会各说各的。"""
    lack = []
    for key, value in ((HOST_KEY, cfg.host), (PORT_KEY, cfg.port),
                       (FROM_KEY, cfg.from_addr), (CRED_KEY, cfg.cipher)):
        if not value:
            lack.append(FIELD_LABEL[key])
    return lack


def _put(cur, key: str, value, operator: str) -> None:
    cur.execute(
        "INSERT INTO system_settings (setting_key, value_json, description, updated_by) "
        "VALUES (%s, CAST(%s AS JSON), %s, %s) "
        "ON DUPLICATE KEY UPDATE value_json = VALUES(value_json), updated_by = VALUES(updated_by)",
        # `value_json` 是 JSON 列：字符串得先变成合法的 JSON 文本，CAST 才认
        (key, json.dumps(value), SETTING_LABEL[key], operator))


# ------------------------------------------------------------------ 发送

class SendResult:
    def __init__(self, ok: bool, code: int | None, detail: str, uncertain: bool = False) -> None:
        self.ok = ok
        self.code = code
        self.detail = detail
        self.uncertain = uncertain


def _refuse(exc: Exception, host: str, port: int) -> tuple[int | None, str]:
    """把 SMTP 那一串英文回码换成一能直接展示的中文。凭证本身绝不出现在任何一条里。"""
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return exc.smtp_code, "服务器不接受这套发件人邮箱与凭证（多半是凭证不对，或这个邮箱没开 SMTP 服务）"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        # 全员被拒时 sendmail 抛这一个，`recipients` 是 {地址: (回码, 原文)}
        first = next(iter(exc.recipients.values()), (None, b""))
        return first[0], f"收件人被服务器拒绝（回码 {first[0]}）"
    if isinstance(exc, smtplib.SMTPResponseException):
        return exc.smtp_code, f"服务器回了 {exc.smtp_code}"
    if isinstance(exc, socket.gaierror):
        return None, f"解析不到 {host} 这个地址"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return None, f"连接 {host}:{port} 超过 {TIMEOUT_SEC} 秒没回应"
    if isinstance(exc, OSError):
        return None, f"连不上 {host}:{port}"
    # 只报异常类名、不报原文：这一句要进库、要上页面，而异常文本里可能带着连接参数。
    # 走到这里说明上面那些已知档都没盖住——它是个该修代码的意外，不该伪装成一种发送结果。
    return None, f"发送时出了没见过的状况（{type(exc).__name__}）"


def _deliver(cfg: EmailConfig, password: str, to: list[str], subject: str,
             body: str, html_body: str | None = None) -> tuple[SendResult, dict[str, int]]:
    """真发一封信。返回（整体结论，被拒的收件人 → 各自那个回码）。
    连接、TLS、登录、投递、退出全在这一只函数里，别处不拼第二份 SMTP 流程。

    `SendResult.code` **只有整轮失败那一侧有值**：这版 `smtplib` 的连接对象上不挂
    "最后一次回码"，而"没抛异常"本身就是 DATA 收到 2xx 的证据；失败的回码来自异常对象带的
    `smtp_code`。拿不到就写 NULL，不拿一个 250 填上去。
    个别收件人被拒时，回码在 `sendmail` 的返回值里（全拒时在异常的 `recipients` 里），
    一人一个数，所以它单独走返回的字典，不挤进那一只 `code`。
    """
    refused: dict[str, int] = {}
    msg = EmailMessage()
    # From 就写裸地址：加显示名要把中文编进报头，163 这一类服务器在这种报头上会挑刺。
    msg["From"] = cfg.from_addr
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg.set_content(body)
    if html_body is not None:
        msg.add_alternative(html_body, subtype="html")
    try:
        if cfg.port == SSL_PORT:
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=TIMEOUT_SEC)
        else:
            smtp = smtplib.SMTP(cfg.host, cfg.port, timeout=TIMEOUT_SEC)
    except Exception as exc:  # noqa: BLE001 - 连不上也是发送的一次结果，得落成中文
        return SendResult(False, *_refuse(exc, cfg.host, cfg.port)), refused
    try:
        try:
            if cfg.port != SSL_PORT:
                # EHLO 回 250 才谈升级：对方不认 EHLO（老设备只认 HELO）就当不支持 STARTTLS，
                # 直接按明文发——这一条链路上是配置页里的人自己填的端口，猜一种反而更坏。
                ehlo_code, _ = smtp.ehlo()
                if ehlo_code == 250 and smtp.has_extn("starttls"):
                    smtp.starttls()      # starttls 之后 smtplib 会自己重做一次 EHLO
            smtp.login(cfg.from_addr, password)
            # 投递这一步单独一个 try：**信一旦交出去，后面任何一步都不能再把结论翻成"失败"**。
            # 上一版在这里读了一个不存在的属性（smtplib 没有 smtp_code），AttributeError 被
            # 外层 except 接住，结果服务器已经收下并投递了的信被记成 ok=0——留痕表说谎比不留痕更糟。
            try:
                got = smtp.sendmail(cfg.from_addr, to, msg.as_string())
            except smtplib.SMTPRecipientsRefused as exc:
                # 全员被拒：每人各自的回码就缝在异常里，一行配一个数，别拿第一只填满整张表
                res = SendResult(False, *_refuse(exc, cfg.host, cfg.port))
                return res, {addr: code for addr, (code, _原文) in exc.recipients.items()}
            except Exception as exc:  # noqa: BLE001 - 上面分过档，这里兜住剩下的
                uncertain = not isinstance(exc, smtplib.SMTPResponseException)
                return SendResult(False, *_refuse(exc, cfg.host, cfg.port), uncertain=uncertain), refused
            # sendmail 只在"部分收件人被拒"时回字典，全拒走上面那条 except
            refused = {addr: code for addr, (code, _原文) in (got or {}).items()}
            return (SendResult(True, None,
                               f"服务器已收下{'' if not refused else f'（{len(refused)} 个收件人被拒）'}"),
                    refused)
        except Exception as exc:  # noqa: BLE001 - 登录/TLS 阶段的失败同样要变成一句中文
            return SendResult(False, *_refuse(exc, cfg.host, cfg.port)), refused
    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001 - 收尾失败不许顶掉真正的发送结果
            pass


def _log(recipient: str, subject: str, kind: str, ok: bool, code: int | None,
         error: str | None, actor: str | None, *, uncertain: bool = False) -> None:
    """一封信一个收件人一行，自己开连接自己提交。
    写不上只在日志里说一声：留痕是附加的账，不许因为它把发送本身的结果顶掉（同 `jobs.finish_run`）。
    """
    try:
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO email_logs (kind, recipient, subject, ok, smtp_code, error, actor) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (kind, recipient[:254], subject[:255], int(ok), code,
                     error[:255] if error else None, actor))
                if kind == MAIL_NOTIFICATION:
                    try:
                        batch_id = actor[6:] if actor and actor.startswith("batch:") else None
                        outcome = "结果待核查" if uncertain else "服务器已接受" if ok else "投递失败"
                        oplog.insert(cur, event_type="email_delivery", object_type="platform", action="send",
                                     field="邮件投递", new=f"{subject} · {outcome}",
                                     operator="notification-worker", ref=batch_id, label=recipient,
                                     batch=batch_id, detail={"result": "recorded" if uncertain else "ok" if ok else "failed",
                                                             "recipient": recipient, "subject": subject,
                                                             "batch_id": batch_id, "smtp_code": code,
                                                             "error": error, "uncertain": uncertain})
                    except Exception:
                        log.exception("mail_audit_write_failed kind=%s", kind)
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("mail_log_write_failed recipient=%s kind=%s err=%s", recipient, kind, exc)


def send(recipients: list[str], subject: str, body: str, kind: str,
         actor: str | None, *, html_body: str | None = None) -> dict:
    """发一封信的唯一入口：先过开关、再过完整性，然后才碰网络。"""
    if kind not in MAIL_KINDS:
        raise HTTPException(status_code=422, detail="没有这种发信通道")
    if not recipients:
        raise HTTPException(status_code=422, detail="收件人是空的")
    if len(recipients) > MAX_RECIPIENTS:
        raise HTTPException(status_code=422,
                            detail=f"一次最多投 {MAX_RECIPIENTS} 个收件人")
    with session() as conn:
        with conn.cursor() as cur:
            cfg = read_config(cur)
    if not cfg.enabled:
        raise HTTPException(status_code=409,
                            detail="邮件通知开关是关闭的，先在系统设置里打开再发送")
    lack = missing_fields(cfg)
    if lack:
        raise HTTPException(status_code=409, detail="邮件配置还不全，缺少：" + "、".join(lack))
    password = decrypt_password(
        cfg.cipher,
        no_key="服务端未配置 PVE_ENC_KEY，无法解密发件人凭证",
        mismatch="发件人凭证解密失败，当前 PVE_ENC_KEY 与库中密文不匹配，请重新保存一次凭证")

    if html_body is None:
        result, refused = _deliver(cfg, password, recipients, subject, body)
    else:
        result, refused = _deliver(cfg, password, recipients, subject, body, html_body)
    for addr in recipients:
        # 一行一个收件人。整体成功但这个人被单独拒收时，ok=0 那一行得配上「他被拒」这句，
        # 不能沿用整体那句「服务器已收下」——留痕里 ok=0 写着收下，就是一句反话。
        if result.ok and addr not in refused:
            code, error = None, None
        elif addr in refused:
            code, error = refused[addr], f"这个收件人被服务器拒收（回码 {refused[addr]}）"
        else:
            code, error = result.code, result.detail
        _log(addr, subject, kind, result.ok and addr not in refused, code, error, actor, uncertain=result.uncertain)
    log.info("mail_sent kind=%s recipient_count=%s result=%s smtp_code=%s refused_count=%s by=%s",
             kind, len(recipients), "ok" if result.ok else "failed",
             result.code if result.code is not None else "-", len(refused), actor or "-")
    return {
        "ok": result.ok,
        "uncertain": result.uncertain,
        "code": result.code,
        "detail": result.detail,
        "recipients": recipients,
        "refused": sorted(refused),
        "host": cfg.host,
        "port": cfg.port,
    }


# ------------------------------------------------------------------ 接口

class EmailOut(BaseModel):
    enabled: bool
    host: str | None
    port: int | None
    from_addr: str | None
    has_credential: bool      # 凭证只到"存过没有"这一步，明文与密文都不出接口
    missing: list[str]        # 还差哪几栏；空表 = 配置完整（判据与发送入口同一只函数）
    limits: dict[str, list[int]]  # 值域由接口下发，页面不维护第二份清单（同 /settings/probe）
    updated_by: str | None
    updated_at: datetime | None


class EmailIn(BaseModel):
    enabled: bool
    host: str
    port: int
    from_addr: str
    # 省略（None）= 保留库里那份密文；给新值才覆盖。这一栏没有任何途径能读回来，
    # 所以"先读再写"这条路本来就不存在，别让它成为一个隐性的清空动作。
    credential: str | None = None

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        return _valid_host(v.strip())

    @field_validator("from_addr")
    @classmethod
    def _from(cls, v: str) -> str:
        return _valid_addr(v.strip(), "发件人邮箱")

    @field_validator("port")
    @classmethod
    def _port(cls, v: int) -> int:
        if PORT_MIN <= v <= PORT_MAX:
            return v
        raise ValueError(f"SMTP 端口要在 {PORT_MIN}~{PORT_MAX} 之间")

    @field_validator("credential")
    @classmethod
    def _cred(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if v == "":
            raise ValueError("发件人凭证不能是空串：要保留库里那份就别带这一栏")
        return v


class TestIn(BaseModel):
    to: str

    @field_validator("to")
    @classmethod
    def _to(cls, v: str) -> str:
        return _valid_addr(v.strip(), "收件人邮箱")


class TestOut(BaseModel):
    ok: bool
    to: str
    subject: str
    code: int | None
    detail: str


def _payload(cur) -> EmailOut:
    cfg = read_config(cur)
    # 五栏各有各的 `updated_at`，页面却只有一处「上次保存」：取最新那一行的来路与时刻，
    # 不把五个时刻凑成一个（与 `jobs.settings_stamp` 同一口径）。
    cur.execute("SELECT updated_by, updated_at FROM system_settings "
                "WHERE setting_key IN (%s, %s, %s, %s, %s) ORDER BY updated_at DESC LIMIT 1",
                SETTING_KEYS)
    stamp = cur.fetchone() or {}
    return EmailOut(
        enabled=cfg.enabled, host=cfg.host, port=cfg.port, from_addr=cfg.from_addr,
        has_credential=cfg.has_credential, missing=missing_fields(cfg),
        limits={"port": [PORT_MIN, PORT_MAX]},
        updated_by=stamp.get("updated_by"), updated_at=stamp.get("updated_at"),
    )


@router.get("/settings/email", response_model=EmailOut)
def read_email(user: dict = Depends(current_user)):
    """SMTP 这五栏此刻库里的值。没配过的给 None，页面据此显示占位文案，
    不拿代码里的常量冒充"库里就是这么写的"。"""
    with session() as conn:
        with conn.cursor() as cur:
            return _payload(cur)


@router.put("/settings/email", response_model=EmailOut)
def put_email(req: EmailIn, user: dict = Depends(editor_user)):
    """存 SMTP 配置。整批一起写：要么五栏都落，要么整次回滚——留下"改了地址、端口还是旧的"
    那种半截配置，比保存失败更坏。

    存下去**下一封信就用上**：发送入口每次现读这五栏，不缓存，所以没有"改完要重启"这一说。

    留痕逐栏比对，只记真换了值的那几栏；凭证那一栏记的是"换过"这件事实（新旧都只写结论），
    明文与密文都不进审计。
    """
    with session() as conn:
        with conn.cursor() as cur:
            before = read_config(cur)
            _put(cur, ENABLED_KEY, req.enabled, user["username"])
            _put(cur, HOST_KEY, req.host, user["username"])
            _put(cur, PORT_KEY, req.port, user["username"])
            _put(cur, FROM_KEY, req.from_addr, user["username"])
            if req.credential is not None:
                _put(cur, CRED_KEY, encrypt_password(
                    req.credential,
                    no_key="服务端未配置 PVE_ENC_KEY，无法保存发件人凭证"),
                     user["username"])
            for key, old, new in ((ENABLED_KEY, before.enabled, req.enabled),
                                  (HOST_KEY, before.host, req.host),
                                  (PORT_KEY, before.port, req.port),
                                  (FROM_KEY, before.from_addr, req.from_addr)):
                if old != new:
                    _log_setting(cur, user, key, oplog.value_text(old),
                                 oplog.value_text(new))
            if req.credential is not None and before.has_credential:
                _log_setting(cur, user, CRED_KEY, oplog.CRED_SET, oplog.CRED_CHANGED, action="replace")
            elif req.credential is not None:
                _log_setting(cur, user, CRED_KEY, None, oplog.CRED_SET, action="register")
            payload = _payload(cur)
        conn.commit()
    # 日志里只有来路与坐标：凭证从这一刻起只以密文存在于库里
    log.info("mail_config_saved by=%s enabled=%s host=%s:%s from=%s credential=%s",
             user["username"], req.enabled, req.host, req.port,
             req.from_addr, "updated" if req.credential else "unchanged")
    return payload


@router.post("/settings/email/test", response_model=TestOut)
def test_email(req: TestIn, user: dict = Depends(editor_user)):
    """往一个指定地址发一封测试信，用来证明这一套 SMTP 配置真能发出去。

    过的是与将来到期提醒**同一只** `send()`：开关、完整性、端口那套 TLS 判据一次全走一遍，
    所以这一颗按钮点出来的"通了"才是真通了，而不是另一条捷径通了。
    发不出去是 409 加一句中文，不留一个"成功但没收到"的模糊状态。
    """
    subject = "资界 AssetRealm 邮件通道测试"
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    body = (
        "这是一封测试邮件，只用来确认平台配的 SMTP 通道能把信发出去。\n\n"
        f"发起者：{user['username']}\n"
        f"发起时刻：{stamp}\n\n"
        "平台的到期提醒接入邮件通道之后，收件人收到的就是按同样方式发出的提醒。"
    )
    got = send([req.to], subject, body, MAIL_TEST, user["username"])
    # 发送本身写的是 `email_logs`（逐收件人一行，只给发信机读）；这一行是给审计时间线看的：
    # 谁在什么时候拿真实邮箱试过这条通道、试成了没有。失败的测试更要留——那往往是有人先摸到了
    # 配错的端口。`object_ref` 留空：这里动的是那一组键合起来的通道，不是其中某一键。
    with session() as conn:
        with conn.cursor() as cur:
            oplog.insert(cur, event_type="platform_op", object_type="setting",
                         action="test", field="测试发送",
                         new=f"发送至 {req.to}：{'成功' if got['ok'] else '失败'}",
                         user=user, label="邮件通知通道",
                         detail=oplog.result_detail(got["ok"]))
        conn.commit()
    if not got["ok"]:
        raise HTTPException(status_code=409, detail=got["detail"])
    return TestOut(ok=True, to=req.to, subject=subject, code=got["code"], detail=got["detail"])
