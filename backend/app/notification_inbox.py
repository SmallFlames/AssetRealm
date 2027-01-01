"""持久化通知收件箱。

这一模块刻意不在 GET 时计算通知：探测、到期、回收与地址扫描的事实由 ``reconcile``
写成事件，读接口只读取事件、个人收件箱与投递账。旧 ``app.notify`` 仍保留在代码库中，
新旧切换只改路由导入，数据库变更也都是新增表，便于回退。
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as datetime_time, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from pymysql.err import IntegrityError

from . import mail, oplog
from .db import session
from .deps import current_user
from .liveness import OFFLINE_KEYS, _read_all, liveness_of
from .logger import get_logger
from .notification_templates import render as render_mail_template
from .recycle import _NOT_RECYCLED, _SEEN
from .settings import _remind_days, _station_enabled, snapshot

router = APIRouter(tags=["通知中心"])
log = get_logger("notification_inbox")

KIND_LABEL = {"alert": "告警", "due": "到期提醒", "recycle": "回收提醒", "todo": "待办"}
KIND_ORDER = ("alert", "due", "recycle", "todo")
OPEN_STATES = ("open", "claimed")
EMAIL_RETRY = (timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2))

def _mail_limit(name: str, default: int, low: int, high: int) -> int:
    try:
        return min(high, max(low, int(os.getenv(name, str(default)))))
    except ValueError:
        return default

TODO_WINDOW_SECONDS = _mail_limit("NOTIFY_TODO_WINDOW_SECONDS", 45, 0, 600)
MAIL_CONCURRENCY = _mail_limit("NOTIFY_MAIL_CONCURRENCY", 2, 1, 5)
MAIL_PER_MINUTE = _mail_limit("NOTIFY_MAIL_PER_MINUTE", 30, 1, 120)
_mail_pool = ThreadPoolExecutor(max_workers=MAIL_CONCURRENCY, thread_name_prefix="notify-mail")
_mail_active = set()
_mail_starts = deque()


def _iso(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)


def _json(value) -> dict:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return {}


def _system_email_deliveries(rows: list[dict]) -> list[dict]:
    """收件人卡片只展示平台自动邮件，管理员手动投递走事件时间线与系统审计。"""
    return [row for row in rows if row.get("purpose") != "manual"]


def _action(cur, event_id: int, action: str, actor: dict | None = None,
            note: str | None = None, detail: dict | None = None,
            remind_cycle: int | None = None) -> None:
    """`remind_cycle` 只给 `action='reminded'` 用：记这一次催办发生在事件的第几个周期
    （抄自 `notification_events.remind_cycle` 当时的值）。其余动作一律留 NULL，不参与
    催办次数的计算——`_schedule_reminders` 数的是「这个周期里已经 reminded 过几次」。"""
    cur.execute(
        "INSERT INTO notification_actions (event_id, actor_id, actor_name, action, note, detail, remind_cycle) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (event_id, actor.get("id") if actor else None,
         (actor.get("display_name") or actor.get("username")) if actor else "系统",
         action, note, json.dumps(detail, ensure_ascii=False) if detail else None, remind_cycle),
    )


def _is_system_group_member(cur, user_id: int) -> bool:
    cur.execute(
        "SELECT 1 FROM users u JOIN teams t ON t.id = u.team_id "
        "WHERE u.id = %s AND u.status <> 0 AND t.status <> 0 AND t.pinned = 1 LIMIT 1",
        (user_id,),
    )
    return cur.fetchone() is not None


def _management_members(cur) -> list[dict]:
    """内置系统管理组是路由目标，不借用 admin 角色。"""
    cur.execute(
        "SELECT u.id, u.display_name, u.username, u.email FROM users u "
        "JOIN teams t ON t.id = u.team_id "
        "WHERE u.status <> 0 AND t.status <> 0 AND t.pinned = 1 ORDER BY u.id"
    )
    return cur.fetchall()


def _owner(cur, vm_id: int | None) -> dict | None:
    if vm_id is None:
        return None
    cur.execute(
        "SELECT u.id, u.display_name, u.username, u.email FROM vms v "
        "JOIN users u ON u.id = v.owner_user_id WHERE v.id = %s AND u.status <> 0",
        (vm_id,),
    )
    return cur.fetchone()


def _recipient_rows(cur, vm_id: int | None, kind: str) -> list[tuple[dict, str]]:
    """所有事件给系统管理组；存活与到期额外告知 VM 负责人。"""
    got: dict[int, tuple[dict, str]] = {
        row["id"]: (row, "system_group") for row in _management_members(cur)
    }
    if kind in ("alert", "due"):
        owner = _owner(cur, vm_id)
        if owner and owner["id"] not in got:
            got[owner["id"]] = (owner, "owner")
    return list(got.values())


def _delivery(cur, event_id: int, recipient_id: int, recipient_email: str | None,
              purpose: str, sequence: int | str = 0, *, queue_email: bool = True) -> None:
    """一份站内记录立即成立；邮件则进入可靠投递队列。

    `queue_email=False` 只给切换基线（`origin='cutover'`）用：首次启用这套收件箱时，
    现场已经成立的存量异常不该被当成"刚刚发生"群发一轮邮件——站内记录照常建，
    邮件那一行干脆不插，`email_status` 读出来是 None（与"没有邮件通道"同一种空）。
    """
    base = f"{event_id}:{recipient_id}:{purpose}:{sequence}"
    cur.execute(
        "INSERT IGNORE INTO notification_deliveries "
        "(delivery_key, event_id, recipient_id, channel, purpose, status, sent_at) "
        "VALUES (%s, %s, %s, 'station', %s, 'sent', NOW())",
        (base + ":station", event_id, recipient_id, purpose),
    )
    if not queue_email:
        return
    if not bool(mail._raw(cur, mail.ENABLED_KEY)):
        cur.execute(
            "INSERT IGNORE INTO notification_deliveries "
            "(delivery_key, event_id, recipient_id, channel, purpose, status, error) "
            "VALUES (%s, %s, %s, 'email', %s, 'skipped', '邮件通道当时关闭，按通知方式策略未发送')",
            (base + ":email", event_id, recipient_id, purpose),
        )
        return
    if recipient_email:
        cur.execute(
            "INSERT IGNORE INTO notification_deliveries "
            "(delivery_key, event_id, recipient_id, channel, purpose, status) "
            "VALUES (%s, %s, %s, 'email', %s, 'queued')",
            (base + ":email", event_id, recipient_id, purpose),
        )
    else:
        cur.execute(
            "INSERT IGNORE INTO notification_deliveries "
            "(delivery_key, event_id, recipient_id, channel, purpose, status, error) "
            "VALUES (%s, %s, %s, 'email', %s, 'blocked', '收件人没有有效邮箱')",
            (base + ":email", event_id, recipient_id, purpose),
        )


def _sync_recipients(cur, event_id: int, vm_id: int | None, kind: str, origin: str) -> None:
    """给仍然开放的事件补发收件人：系统管理组新加入的成员、或 VM 中途换了负责人，
    都该收到仍然成立的异常，而不是只有"事件创建那一刻在场"的人才看得见。

    只插、不删、不改名字：已经在场的收件人即便改了显示名也不动——那一行记的是
    "投递当时冻结的名字"，与 `_create_event` 首次建事件时的冻结口径一致，不另开
    一套"收件人要不要跟着账号实时改名"的规则。原任负责人保留历史记录，后续催办和
    尚未发送的邮件要按当前负责人重新校验。
    """
    cur.execute("SELECT user_id FROM notification_recipients WHERE event_id = %s", (event_id,))
    have = {row["user_id"] for row in cur.fetchall()}
    for person, recipient_role in _recipient_rows(cur, vm_id, kind):
        if person["id"] in have:
            continue
        name = person.get("display_name") or person["username"]
        cur.execute(
            "INSERT INTO notification_recipients "
            "(event_id, user_id, recipient_name, recipient_email, recipient_role) VALUES (%s, %s, %s, %s, %s)",
            (event_id, person["id"], name, person.get("email"), recipient_role),
        )
        _delivery(cur, event_id, int(cur.lastrowid), person.get("email"), "initial",
                  queue_email=origin != "cutover")
        _action(cur, event_id, "recipient_synced", note="系统补发收件人（新加入系统管理组或新任负责人）",
                detail={"recipient": name, "role": recipient_role})


def _create_event(cur, *, open_key: str, kind: str, severity: str, title: str,
                  detail: str, target: str, vm_id: int | None, source_host_id: int | None,
                  observed_at, payload: dict, origin: str) -> tuple[int, bool]:
    """按开放态事实去重；仍开放的那条命中已有行时顺带刷新内容与收件人。

    第一次建事件时 title/detail/severity 与收件人名单一次性冻结，这在"刚发生"那一刻
    是对的；但判据是现算的，到期提醒的"还剩几天"、存活告警的严重度，每一轮都可能变，
    冻住不动就会出现"还剩 7 天"的卡片在到期当天还印着"还剩 7 天"。新加入系统管理组的
    成员也该看到仍然成立的异常，不能因为"事件比我早建"就永远收不到。

    `resolved`/`closed` 的历史事件不动：那是已经收尾的事实快照，刷新内容或塞新收件人
    进一条"已经结束"的事件没有意义，也会让审计时间线显得莫名其妙。
    """
    cur.execute("SELECT id, state, severity, title, detail, payload, observed_at FROM notification_events WHERE open_key = %s", (open_key,))
    existing = cur.fetchone()
    if existing:
        event_id = int(existing["id"])
        if existing["state"] in OPEN_STATES:
            if (existing.get("severity") != severity or existing.get("title") != title or
                existing.get("detail") != detail or _json(existing.get("payload")) != payload or
                _iso(existing.get("observed_at")) != _iso(datetime.combine(observed_at, datetime_time.min) if isinstance(observed_at, date) and not isinstance(observed_at, datetime) else observed_at)):
                cur.execute(
                    "UPDATE notification_events SET severity = %s, title = %s, detail = %s, "
                    "payload = %s, observed_at = %s WHERE id = %s AND open_key = %s AND state IN ('open','claimed')",
                    (severity, title, detail, json.dumps(payload, ensure_ascii=False), observed_at, event_id, open_key),
                )
            _sync_recipients(cur, event_id, vm_id, kind, origin)
        return event_id, False
    try:
        cur.execute(
            "INSERT INTO notification_events "
            "(open_key, kind, severity, title, detail, resource_type, resource_id, resource_label, vm_id, source_host_id, "
            "observed_at, origin, payload, next_remind_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, DATE_ADD(NOW(), INTERVAL 24 HOUR))",
            (open_key, kind, severity, title, detail, "vm" if vm_id else "network", str(vm_id) if vm_id else open_key,
             target, vm_id, source_host_id, observed_at, origin, json.dumps(payload, ensure_ascii=False)),
        )
    except IntegrityError:
        cur.execute("SELECT id FROM notification_events WHERE open_key = %s", (open_key,))
        row = cur.fetchone()
        if row:
            return int(row["id"]), False
        raise
    event_id = int(cur.lastrowid)
    for person, recipient_role in _recipient_rows(cur, vm_id, kind):
        name = person.get("display_name") or person["username"]
        cur.execute(
            "INSERT INTO notification_recipients "
            "(event_id, user_id, recipient_name, recipient_email, recipient_role) VALUES (%s, %s, %s, %s, %s)",
            (event_id, person["id"], name, person.get("email"), recipient_role),
        )
        _delivery(cur, event_id, int(cur.lastrowid), person.get("email"), "initial",
                  queue_email=origin != "cutover")
    _action(cur, event_id, "created", note="系统创建事件", detail={"origin": origin, "open_key": open_key})
    return event_id, True


def _resolve_absent(cur, prefix: str, present: set[str], vanished: set[str] = frozenset(), recycled: set[str] = frozenset()) -> int:
    """`present` 之外的开放态事实都要收尾，但"为什么不在 present 里"有两种完全不同的原因，
    不能用同一句话说：

    - 真的恢复了（机器重新联通、单子处置完、窗口滑出去了）——这是 `resolved`。
    - 判据的**前提**本身不再成立（最常见的是这台 VM 在 PVE 端被删除/迁移，下一轮同步把
      `vms.missing_since` 置上了）——这台机器没有"变好"，是**不再可观测**，写 `resolved`
      会撒一句"系统检测到触发事实已恢复"的假话。`vanished` 就是这一批 key：命中的话直接
      按人工关闭的语义收尾（`closed`），`resolution_note` 把原因说清楚，不进 `resolved`。

    只有 `_reconcile_liveness` 会传非空的 `vanished`——`due`/`recycle`/`ip` 三类的判据不存在
    "对象消失但判据前提还成立"这种中间态，`present` 之外就是真解除。
    """
    cur.execute(
        "SELECT id, open_key, state FROM notification_events "
        "WHERE state IN ('open', 'claimed', 'closed') AND open_key LIKE %s",
        (prefix + "%",),
    )
    resolved = 0
    for row in cur.fetchall():
        if row["open_key"] in present:
            continue
        # 人工关闭是一次有理由的处置，不代表原始事实已经消失。关闭期间保留 open_key，
        # 让持续存在的异常不会在下一轮又造出一张相同事件；事实消失后才释放 key，
        # 这样将来同一事实再次出现时会留下新的事件记录，而不是复用旧案。
        if row["state"] == "closed":
            cur.execute("UPDATE notification_events SET open_key = NULL WHERE id = %s AND state = 'closed' AND open_key = %s", (row["id"], row["open_key"]))
            if cur.rowcount == 1:
                note = ("资产已回收，停止存活监控（非问题恢复）" if row["open_key"] in recycled else
                        "对象在数据源消失，停止存活监控（非问题恢复）" if row["open_key"] in vanished else
                        "人工关闭后，系统检测到触发事实已恢复")
                _action(cur, row["id"], "condition_cleared", note=note)
            continue
        if row["open_key"] in vanished or row["open_key"] in recycled:
            note = ("资产已回收，停止存活监控（非问题恢复）" if row["open_key"] in recycled else
                    "对象在数据源消失，系统自动关闭（非问题恢复）")
            cur.execute(
                "UPDATE notification_events SET state = 'closed', closed_at = NOW(), open_key = NULL, "
                "resolution_note = %s WHERE id = %s AND open_key = %s AND state IN ('open','claimed')",
                (note, row["id"], row["open_key"]),
            )
            if cur.rowcount == 1:
                _action(cur, row["id"], "closed", note=note)
            continue
        cur.execute(
            "UPDATE notification_events SET state = 'resolved', resolved_at = NOW(), open_key = NULL, "
            "resolution_note = '系统检测到触发事实已恢复' WHERE id = %s AND open_key = %s AND state IN ('open','claimed')",
            (row["id"], row["open_key"]),
        )
        if cur.rowcount == 1:
            _action(cur, row["id"], "resolved", note="系统检测到触发事实已恢复")
            resolved += 1
    return resolved


def _reconcile_liveness(conn, cur, origin: str) -> int:
    present: set[str] = set()
    created = 0
    for row in _read_all(conn, _SEEN + " AND " + _NOT_RECYCLED):
        verdict = liveness_of(row["pwd_check"], row["power_state"], bool(row["has_pwd"]), row["probe_reason"])
        key = f"liveness:{row['id']}"
        if verdict not in OFFLINE_KEYS:
            continue
        present.add(key)
        label = row["name"] or row["ip"] or f"VM #{row['id']}"
        severity = "critical" if verdict == "key_changed" else "high"
        text = {
            "auth_failed": "登记的 Root 凭据被服务器拒绝",
            "unreachable": "SSH 认证端口不可达或没有回应",
            "key_changed": "服务器主机密钥与登记指纹不一致",
            "auth_timeout": "认证请求在预算时间内没有回应",
        }[verdict]
        _, was_created = _create_event(
            cur, open_key=key, kind="alert", severity=severity,
            title=f"{label} 存活异常（{verdict}）", detail=f"{text}。地址：{row['ip'] or '未登记'}。",
            target=label, vm_id=row["id"], source_host_id=row["source_host_id"], observed_at=row["pwd_checked_at"],
            payload={"verdict": verdict, "ip": row["ip"], "node": row["node"], "vmid": row["vmid"]}, origin=origin,
        )
        created += int(was_created)
    # present 之外还挂着的 liveness 事件，大多是"真的联通正常了"；但也有两种情况是这台
    # 机器从未"变好"、只是不再可观测——不能写 resolved，要按 closed 收尾：
    #   1. 同步标记消失：PVE 端被删/迁移后，下一轮台账同步把 missing_since 置上，
    #      这台 VM 退出了 `_SEEN` 范围（上面 `_read_all` 的前提条件），根本没进这次现算。
    #   2. 台账整行被删：管理员在台账页手动删除记录，`notification_events.vm_id` 外键
    #      ON DELETE SET NULL，`e.vm_id` 直接变 NULL——这是人工清账，不是"恢复"。
    # 两种都挑出来交给 `_resolve_absent` 的 vanished 分支，走 closed 而不是 resolved。
    cur.execute(
        "SELECT e.open_key FROM notification_events e "
        "WHERE e.state IN ('open', 'claimed') AND e.open_key LIKE 'liveness:%' "
        "AND (e.vm_id IS NULL OR NOT EXISTS ("
        "SELECT 1 FROM vms v WHERE v.id = e.vm_id AND v.missing_since IS NULL))"
    )
    vanished = {row["open_key"] for row in cur.fetchall()}
    cur.execute(
        "SELECT e.open_key FROM notification_events e JOIN vms v ON v.id=e.vm_id "
        "WHERE e.state IN ('open', 'claimed', 'closed') AND e.open_key LIKE 'liveness:%' "
        "AND v.asset_status='recycled'"
    )
    recycled = {row["open_key"] for row in cur.fetchall()}
    _resolve_absent(cur, "liveness:", present, vanished, recycled)
    return created


#  `settings._remind_days` 读不到时返回 None，这是系统设置页故意要的：那一页要显示
# "未配置，请填写"逼管理员手动定一个 1~365 的数，这个契约不能动（改了设置页就看不出
# 这项其实从没配过）。但这套事件收件箱不能跟着一起停摆——读不到时照旧按某个天数把
# 到期提醒产生出来，不然已经存在的 due 事件会因为 `_reconcile_due` 整段 return 0
# 而永远等不到下一轮现算把它们 resolve 掉，一直挂在收件箱里。3 天只在这一处兜底，
# 不进 `_remind_days` 本身、也不进系统设置页的展示逻辑。
_DUE_DAYS_FALLBACK = 3


def _reconcile_due(cur, origin: str) -> int:
    days = _remind_days(cur) or _DUE_DAYS_FALLBACK
    cur.execute(
        "SELECT id, name, ip, node, vmid, source_host_id, expiry_date, DATEDIFF(expiry_date, CURDATE()) AS days_left "
        "FROM vms WHERE asset_status <> 'recycled' AND expiry_date IS NOT NULL "
        "AND expiry_date < CURDATE() + INTERVAL %s DAY",
        (days,),
    )
    present: set[str] = set()
    created = 0
    for row in cur.fetchall():
        expiry = row["expiry_date"].strftime("%Y-%m-%d")
        key = f"due:{row['id']}:{expiry}"
        present.add(key)
        label = row["name"] or row["ip"] or f"VM #{row['id']}"
        severity = "high" if row["days_left"] <= 1 else "medium"
        remaining = int(row["days_left"])
        status = f"已逾期 {abs(remaining)} 天" if remaining < 0 else ("今日到期" if remaining == 0 else f"还剩 {remaining} 天")
        _, was_created = _create_event(
            cur, open_key=key, kind="due", severity=severity, title=f"{label} {'已逾期' if remaining < 0 else '今日到期' if remaining == 0 else '即将到期'}",
            detail=f"到期日 {expiry}，{status}。如不再使用，请先停用资产，再前往服务目录申请虚拟机回收。", target=label, vm_id=row["id"],
            source_host_id=row["source_host_id"], observed_at=row["expiry_date"],
            payload={"expiry_date": expiry, "days_left": row["days_left"], "ip": row["ip"], "node": row["node"], "vmid": row["vmid"]}, origin=origin,
        )
        created += int(was_created)
    _resolve_absent(cur, "due:", present)
    return created


def _reconcile_recycle(cur, origin: str) -> int:
    cur.execute(
        "SELECT r.id AS item_id, r.vm_id, r.reason, r.application_reason, r.marked_at, r.deadline, r.vm_snapshot_name, "
        "COALESCE(v.name, r.vm_snapshot_name) AS name, v.ip, v.node, v.vmid, v.source_host_id "
        "FROM recycle_items r LEFT JOIN vms v ON v.id = r.vm_id WHERE r.dispose_state = 'pending'"
    )
    present: set[str] = set()
    created = 0
    for row in cur.fetchall():
        key = f"recycle:item:{row['item_id']}"
        present.add(key)
        label = row["name"] or row["vm_snapshot_name"] or f"回收条目 #{row['item_id']}"
        overdue = row["deadline"] is not None and row["deadline"] < datetime.now().date()
        _, was_created = _create_event(
            cur, open_key=key, kind="recycle", severity="high" if overdue else "medium", title=f"{label} 待处置",
            detail=f"回收原因：{row['application_reason'] or ('人工申请' if row['reason'] == 'manual' else '资产到期')}。" + (f"处置期限：{row['deadline']}。" if row["deadline"] else ""),
            target=label, vm_id=row["vm_id"], source_host_id=row["source_host_id"], observed_at=row["marked_at"],
            payload={"recycle_item_id": row["item_id"], "reason": row["reason"], "deadline": _iso(row["deadline"]), "ip": row["ip"]}, origin=origin,
        )
        created += int(was_created)
    _resolve_absent(cur, "recycle:item:", present)
    return created


def _reconcile_ip_risks(cur, origin: str) -> int:
    cur.execute(
        "SELECT r.segment_id, r.ip, r.state, r.last_seen_at FROM ip_scan_results r "
        "WHERE r.state IN ('conflict', 'zombie')"
    )
    present: set[str] = set()
    created = 0
    for row in cur.fetchall():
        key = f"ip:{row['segment_id']}:{row['ip']}:{row['state']}"
        present.add(key)
        is_conflict = row["state"] == "conflict"
        _, was_created = _create_event(
            cur, open_key=key, kind="todo", severity="high" if is_conflict else "medium",
            title=f"地址风险待核对：{row['ip']}",
            detail=_ip_risk_detail(row["state"]),
            target=row["ip"], vm_id=None, source_host_id=None, observed_at=row["last_seen_at"],
            payload={"segment_id": row["segment_id"], "ip": row["ip"], "state": row["state"]}, origin=origin,
        )
        created += int(was_created)
    _resolve_absent(cur, "ip:", present)
    return created


def _ip_risk_detail(state: str) -> str:
    if state == "conflict":
        return "地址探测有应答，但未在资产台账登记；设备归属和用途待核实。"
    return "地址已在资产台账登记，但最近一次探测无响应，请核实。"


def reconcile(origin: str = "live") -> int:
    """后台产生与自动恢复事件；绝不由读接口调用。"""
    with session() as conn:
        with conn.cursor() as cur:
            created = 0
            for fn in (_reconcile_liveness, _reconcile_due, _reconcile_recycle, _reconcile_ip_risks):
                created += fn(conn, cur, origin) if fn is _reconcile_liveness else fn(cur, origin)
                conn.commit()
    return created


def bootstrap_cutover() -> None:
    """新版本第一次启动时，把当前仍成立的运行风险建立为诚实的切换基线。"""
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT value_json FROM system_settings WHERE setting_key = 'notify.inbox.cutover_done'")
            row = cur.fetchone()
            done = str((row or {}).get("value_json", "false")).strip('"').lower() == "true"
    if done:
        return
    created = reconcile(origin="cutover")
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE system_settings SET value_json = 'true', updated_by = 'notification-inbox' "
                "WHERE setting_key = 'notify.inbox.cutover_done'"
            )
        conn.commit()
    log.info("notification_cutover_baseline_set created_events=%s", created)


REMIND_CYCLE_LIMIT = 7


def _schedule_reminders(cur) -> int:
    """24 小时一次催办，同一个催办周期最多 7 次：撞上限不代表事件消失或不重要，只是
    "继续每天群发邮件"不再有信息增量——事件仍然 open，安安静静挂在列表里等人认领，
    `next_remind_at` 不再刷新，`_notification_tick` 的下一轮不会再碰它，直到：
      1. 有人认领/关闭它（走正常处置路径），或
      2. 它被认领过又超时退回（`_release_expired_claims` 会把 `remind_cycle` +1，
         这里按新周期号重新从 0 数起，相当于"重新开始催办"）。

    计数按 `(event_id, remind_cycle)` 这一对来数，不是这个事件总共催过几次——
    `remind_cycle` 是事件表上记的"当前在第几轮"，退回 open 时才会往前走一格。
    """
    cur.execute(
        "SELECT id, remind_cycle, vm_id, kind, origin FROM notification_events WHERE state = 'open' "
        "AND next_remind_at IS NOT NULL AND next_remind_at <= NOW() FOR UPDATE"
    )
    events = cur.fetchall()
    for event in events:
        cycle = event["remind_cycle"]
        cur.execute(
            "SELECT COUNT(*) AS n FROM notification_actions "
            "WHERE event_id = %s AND action = 'reminded' AND remind_cycle = %s",
            (event["id"], cycle),
        )
        sent_in_cycle = int(cur.fetchone()["n"])
        if sent_in_cycle >= REMIND_CYCLE_LIMIT:
            # 本轮催满了：停发邮件、停止刷新 next_remind_at，事件留在 open 不动。
            cur.execute("UPDATE notification_events SET next_remind_at = NULL WHERE id = %s", (event["id"],))
            continue
        sequence = sent_in_cycle + 1
        _sync_recipients(cur, event["id"], event["vm_id"], event["kind"], event["origin"])
        cur.execute(
            "SELECT r.id, r.recipient_email FROM notification_recipients r "
            "JOIN notification_events e ON e.id=r.event_id "
            "JOIN users u ON u.id=r.user_id AND u.status <> 0 "
            "LEFT JOIN teams t ON t.id=u.team_id "
            "LEFT JOIN vms v ON v.id=e.vm_id "
            "WHERE r.event_id = %s AND ((t.pinned=1 AND t.status <> 0) "
            "OR (e.kind IN ('alert','due') AND v.owner_user_id=r.user_id))",
            (event["id"],),
        )
        for recipient in cur.fetchall():
            # 周期 0 保持旧键兼容；后续周期必须包含周期号，避免被上一周期的投递记录去重。
            delivery_sequence = sequence if cycle == 0 else f"cycle{cycle}:{sequence}"
            _delivery(cur, event["id"], recipient["id"], recipient["recipient_email"], "reminder", delivery_sequence)
        cur.execute(
            "UPDATE notification_events SET last_reminded_at = NOW(), next_remind_at = DATE_ADD(NOW(), INTERVAL 24 HOUR) WHERE id = %s",
            (event["id"],),
        )
        _action(cur, event["id"], "reminded", note=f"未认领第 {sequence} 次催办（本周期上限 {REMIND_CYCLE_LIMIT} 次）",
                remind_cycle=cycle)
    return len(events)


CLAIM_TIMEOUT_HOURS = 48


def _release_expired_claims(cur) -> int:
    """认领超过 48 小时还没关闭的事件，自动退回 open：认领人可能已经离职、停用账号，
    或者就是忘了——`claimed` 状态在这套设计里没有自带的超时，一旦卡住就会一直卡住，
    因为认领那一刻 `next_remind_at` 已经清空（见 `claim` 接口），不会再被 `_schedule_reminders`
    碰到，也没有人会去主动翻"处理中"这个分类。

    退回**只改状态**，不抹认领历史：`claimed_by`/`claimed_at` 清空是为了让事件回到可以
    被重新认领的样子，但上一次"谁认领过、什么时候"仍然原样留在 `notification_actions`
    里那条 `claimed` 记录——这里只追加一条新的 `unclaimed`，不改、不删那一条旧记录。
    退回后重新排上 `next_remind_at`，否则退回的事件又会重新陷入"没人催、没人看"。

    `remind_cycle` 在这里 +1：认领之前那一轮催办可能已经催满 7 次封顶、`next_remind_at`
    被 `_schedule_reminders` 清空了——如果不换一个新周期号，退回 open 之后会立刻又撞上
    "这个周期已经催过 7 次"的判定，`_schedule_reminders` 第一轮就把它按下去，等于退回了
    但从没真正重新催办过。换新周期号，`_schedule_reminders` 按新周期号去数，自然从 0 起。
    """
    cur.execute(
        "SELECT id, claimed_by FROM notification_events "
        "WHERE state = 'claimed' AND claimed_at <= DATE_SUB(NOW(), INTERVAL %s HOUR) FOR UPDATE",
        (CLAIM_TIMEOUT_HOURS,),
    )
    events = cur.fetchall()
    for event in events:
        cur.execute(
            "UPDATE notification_events SET state = 'open', claimed_by = NULL, claimed_at = NULL, "
            "remind_cycle = remind_cycle + 1, next_remind_at = NOW() WHERE id = %s AND state = 'claimed'",
            (event["id"],),
        )
        if cur.rowcount == 1:
            _action(cur, event["id"], "unclaimed",
                    note=f"认领超过 {CLAIM_TIMEOUT_HOURS} 小时未关闭，系统自动退回待认领，催办重新计数")
    return len(events)


def _claim_next_email_batch() -> dict | None:
    batch_id = uuid.uuid4().hex
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE notification_deliveries d JOIN notification_events e ON e.id=d.event_id "
                "SET d.status='blocked', d.error='催办已取消：事件已认领或结束', d.locked_at=NULL "
                "WHERE d.channel='email' AND d.status='queued' AND d.purpose='reminder' AND e.state <> 'open'"
            )
            cur.execute(
                "UPDATE notification_deliveries SET status = 'failed', locked_at = NULL, "
                "error = '投递过程中断，结果不确定，请核对邮件日志后处理' "
                "WHERE channel = 'email' AND status = 'sending' AND locked_at < DATE_SUB(NOW(), INTERVAL 5 MINUTE)"
            )
            cur.execute(
                "SELECT d.id, d.attempts, r.id AS recipient_id, r.user_id AS recipient_user_id, COALESCE(d.delivery_email, r.recipient_email) AS recipient_email, e.id AS event_id, e.kind, "
                "e.title, e.detail, e.severity, e.payload, e.resource_label, e.observed_at, d.purpose, "
                "v.env, v.importance, v.owner_type, v.owner_object, owner.display_name AS owner_name, "
                "v.purpose AS asset_purpose, v.ip AS vm_ip, v.node AS vm_node "
                "FROM notification_deliveries d JOIN notification_recipients r ON r.id = d.recipient_id "
                "JOIN notification_events e ON e.id = d.event_id "
                "LEFT JOIN vms v ON v.id = e.vm_id LEFT JOIN users owner ON owner.id = v.owner_user_id "
                "WHERE d.channel = 'email' AND d.status = 'queued' AND d.available_at <= NOW() "
                "AND (d.purpose <> 'reminder' OR e.state = 'open') "
                "AND (e.kind <> 'todo' OR d.purpose='manual' OR d.created_at <= DATE_SUB(NOW(), INTERVAL %s SECOND)) "
                "ORDER BY CASE WHEN d.available_at <= DATE_SUB(NOW(), INTERVAL 30 MINUTE) THEN 0 "
                "WHEN e.kind='alert' AND e.severity='critical' THEN 1 "
                "WHEN e.kind='alert' AND e.severity='high' THEN 2 ELSE 3 END, d.available_at, d.id LIMIT 1 FOR UPDATE",
                (TODO_WINDOW_SECONDS,),
            )
            first = cur.fetchone()
            rows = []
            if first:
                rows = [first]
                if first["kind"] == "todo" and first["purpose"] != "manual":
                    cur.execute(
                        "SELECT d.id, d.attempts, r.id AS recipient_id, r.user_id AS recipient_user_id, r.recipient_email, e.id AS event_id, e.kind, "
                        "e.title, e.detail, e.severity, e.payload, e.resource_label, e.observed_at, d.purpose, "
                        "v.env, v.importance, v.owner_type, v.owner_object, owner.display_name AS owner_name, "
                        "v.purpose AS asset_purpose, v.ip AS vm_ip, v.node AS vm_node "
                        "FROM notification_deliveries d JOIN notification_recipients r ON r.id = d.recipient_id "
                        "JOIN notification_events e ON e.id = d.event_id "
                        "LEFT JOIN vms v ON v.id = e.vm_id LEFT JOIN users owner ON owner.id = v.owner_user_id "
                        "WHERE d.channel = 'email' AND d.status = 'queued' AND d.available_at <= NOW() "
                        "AND e.kind = 'todo' AND d.purpose = %s AND r.user_id = %s AND r.recipient_email = %s "
                        "AND (d.purpose <> 'reminder' OR e.state = 'open') "
                        "ORDER BY d.available_at, d.id FOR UPDATE",
                        (first["purpose"], first["recipient_user_id"], first["recipient_email"]),
                    )
                    rows = cur.fetchall()
                ids = [row["id"] for row in rows]
                cur.execute(
                    "UPDATE notification_deliveries SET status = 'sending', locked_at = NOW(), batch_id = %s, attempts = attempts + 1 "
                    "WHERE id IN (" + ",".join(["%s"] * len(ids)) + ")",
                    [batch_id, *ids],
                )
        conn.commit()
    if not rows:
        return None
    for row in rows:
        row["batch_id"] = batch_id
    return {"rows": rows, "recipient_email": rows[0]["recipient_email"], "batch_id": batch_id}


def _finish_delivery(delivery: dict, ok: bool, error: str | None, *, blocked: bool = False) -> None:
    """`delivery["attempts"]` 是 `_claim_next_email` 取出这一行**之前**的旧值（那句 UPDATE 把库里
    的值加了一，但取出来揣在手里的这份 dict 不会跟着动）——所以这里的 `attempts` 读作"这一次
    尝试之前已经失败过几次"：第一次失败时是 0。`EMAIL_RETRY[attempts]` 因此是"第 attempts+1 次
    失败该退避多久"：第 1 次失败退 5 分钟（下标 0），第 2 次退 30 分钟（下标 1），第 3 次退
    2 小时（下标 2），第 4 次失败（`attempts == len(EMAIL_RETRY) == 3`）判定为终态 `failed`。
    上一版用的是 `attempts - 1`，第一次失败就先取到下标 -1（也就是最长的那一级退避 2 小时），
    顺序整体错位、还多发一次——这里按"第几次失败"重新对齐，不改总尝试次数。

    `blocked` 只给**不可恢复**的那一种留：收件人压根没有邮箱，换多少次时间都发不出去。
    `mail.send` 抛的 409（邮件开关关着、SMTP 配置不全）说的是"系统这一侧现在还没配好"，
    管理员随时可能把配置补上——那两种不该判定为终态，要退回可重试队列，走的是与网络超时
    等其他失败同一条退避路径，而不是在这里单独分支成 blocked。
    """
    with session() as conn:
        with conn.cursor() as cur:
            if ok:
                cur.execute("UPDATE notification_deliveries SET status = 'sent', sent_at = NOW(), locked_at = NULL, error = NULL WHERE id = %s", (delivery["id"],))
            elif blocked:
                cur.execute("UPDATE notification_deliveries SET status = 'blocked', locked_at = NULL, error = %s WHERE id = %s", (error, delivery["id"]))
            elif delivery["attempts"] >= len(EMAIL_RETRY):
                cur.execute("UPDATE notification_deliveries SET status = 'failed', locked_at = NULL, error = %s WHERE id = %s", (error, delivery["id"]))
            else:
                delay = EMAIL_RETRY[delivery["attempts"]]
                cur.execute(
                    "UPDATE notification_deliveries SET status = 'queued', locked_at = NULL, error = %s, "
                    "available_at = DATE_ADD(NOW(), INTERVAL %s SECOND) WHERE id = %s",
                    (error, int(delay.total_seconds()), delivery["id"]),
                )
        conn.commit()


def _finish_delivery_batch(rows: list[dict], ok: bool, error: str | None, *, blocked: bool = False) -> None:
    """写回一个汇总邮件对应的每条事件投递记录，保持收件箱可逐事件追责。"""
    with session() as conn:
        with conn.cursor() as cur:
            for row in rows:
                if ok:
                    cur.execute("UPDATE notification_deliveries SET status = 'sent', sent_at = NOW(), locked_at = NULL, error = NULL WHERE id = %s AND status = 'sending' AND batch_id = %s", (row["id"], row["batch_id"]))
                elif blocked:
                    cur.execute("UPDATE notification_deliveries SET status = 'blocked', locked_at = NULL, error = %s WHERE id = %s AND status = 'sending' AND batch_id = %s", (error, row["id"], row["batch_id"]))
                elif row["attempts"] >= len(EMAIL_RETRY):
                    cur.execute("UPDATE notification_deliveries SET status = 'failed', locked_at = NULL, error = %s WHERE id = %s AND status = 'sending' AND batch_id = %s", (error, row["id"], row["batch_id"]))
                else:
                    delay = EMAIL_RETRY[row["attempts"]]
                    cur.execute(
                        "UPDATE notification_deliveries SET status = 'queued', locked_at = NULL, error = %s, "
                        "available_at = DATE_ADD(NOW(), INTERVAL %s SECOND) WHERE id = %s AND status = 'sending' AND batch_id = %s",
                        (error, int(delay.total_seconds()), row["id"], row["batch_id"]),
                    )
        conn.commit()


def _filter_obsolete_reminders(batch: dict) -> bool:
    """发送前检查当前收件资格及催办状态，保留历史投递记录。"""
    rows = batch["rows"]
    with session() as conn:
        with conn.cursor() as cur:
            ids = [r["id"] for r in rows]
            cur.execute("SELECT d.id, e.state, CASE WHEN u.status <> 0 AND "
                        "((t.pinned=1 AND t.status <> 0) OR "
                        "(e.kind IN ('alert','due') AND v.owner_user_id=r.user_id)) "
                        "THEN 1 ELSE 0 END AS eligible "
                        "FROM notification_deliveries d JOIN notification_events e ON e.id=d.event_id "
                        "JOIN notification_recipients r ON r.id=d.recipient_id "
                        "LEFT JOIN users u ON u.id=r.user_id LEFT JOIN teams t ON t.id=u.team_id "
                        "LEFT JOIN vms v ON v.id=e.vm_id "
                        "WHERE d.id IN (" + ",".join(["%s"] * len(ids)) + ")", ids)
            facts = {r["id"]: r for r in cur.fetchall()}
            valid = []
            for row in rows:
                fact = facts.get(row["id"])
                reason = ("收件人已不具备当前投递资格" if not fact or not fact["eligible"] else
                          "催办已取消：事件已认领或结束" if row["purpose"] == "reminder" and fact["state"] != "open" else None)
                if not reason:
                    valid.append(row)
                    continue
                cur.execute("UPDATE notification_deliveries SET status='blocked',locked_at=NULL, "
                            "attempts=GREATEST(attempts-1,0), error=%s WHERE id=%s AND status='sending' AND batch_id=%s",
                            (reason, row["id"], row["batch_id"]))
        conn.commit()
    batch["rows"] = valid
    return bool(batch["rows"])


def _template_values(row: dict, *, count: int = 1, purpose: str = "initial") -> dict:
    payload = _json(row.get("payload"))
    kind = row["kind"]
    env_label = {"prod": "生产", "test": "测试", "dev": "开发", "demo": "演示"}.get(row.get("env"), "未标注")
    owner_type_label = {"team": "团队", "personal": "个人", "project": "项目"}.get(row.get("owner_type"), "未登记")
    importance_label = {"core": "核心", "important": "重要", "normal": "一般"}.get(row.get("importance"), "未登记")
    public_url = os.getenv("ASSETREALM_PUBLIC_URL", "").rstrip("/")
    common = {
        "preview_text": row.get("title") or "资界 AssetRealm 通知",
        "vm_name": row.get("resource_label") or row.get("title") or "待核对对象",
        "env_label": env_label,
        "importance_badge": True,
        "importance_label": importance_label,
        "owner_type_label": owner_type_label,
        "owner_object_label": row.get("owner_object") or "未登记",
        "asset_owner_label": row.get("owner_name") or "未登记",
        "purpose_text": row.get("asset_purpose") or "未登记",
        "ip": payload.get("ip") or row.get("vm_ip") or row.get("resource_label") or "—",
        "node": payload.get("node") or row.get("vm_node") or "—",
        "checked_at": _iso(row.get("observed_at")) or "—",
        "action_url": f"{public_url}/notifications" if public_url else "",
        "refresh_note": "管理员手动发送通知" if purpose == "manual" else "系统检测到新的待处理事项" if purpose == "initial" else "仍有事项尚未认领",
    }
    if kind == "alert":
        verdict = payload.get("verdict", "unknown")
        reason = {"auth_failed": ("认证失败", "登记的 Root 凭据被服务器拒绝"),
                  "unreachable": ("主机不可达", "SSH 认证端口不可达或没有回应"),
                  "key_changed": ("主机密钥变化", "主机密钥指纹与已登记值不一致"),
                  "auth_timeout": ("认证超时", "认证请求在预算时间内没有回应")}.get(verdict, ("存活异常", row.get("detail") or "请打开通知中心查看详情"))
        common.update(liveness_label=reason[0], reason_title=reason[0], reason_text=reason[1])
    elif kind == "due":
        remaining = payload.get("days_left")
        days = int(remaining) if isinstance(remaining, (int, float)) else None
        common.update(expiry_date=payload.get("expiry_date", "—"), days_left=abs(days) if days is not None else "—", expiry_status="已逾期" if days is not None and days < 0 else "剩余", expiry_heading="服务器已逾期" if days is not None and days < 0 else "服务器快到期了", expiry_description="这台机器已超过使用期限，请及时确认续期或处置方案。" if days is not None and days < 0 else "下面这台机器的使用期限快到了，到期前请确认续期或处置方案。", ownerless=not row.get("owner_name"))
    elif kind == "recycle":
        common.update(origin_title="回收处置提醒", origin_text=row.get("detail") or "请打开回收清单查看详情", deadline=payload.get("deadline"))
    elif kind == "todo":
        common.update(todo_title=("待办催办汇总" if purpose == "reminder" else "待办汇总") if count > 1 else row.get("title") or "待办提醒", count_label="待处理事项", todo_detail=f"当前有 {count} 条待办需要核对或处置。", count=count, example_count=min(count, 8), action_label="去通知中心处理")
    return common


def _render_delivery(batch: dict) -> tuple[str, str, str]:
    rows = batch["rows"]
    first = rows[0]
    count = len(rows)
    if first["kind"] == "todo":
        values = _template_values(first, count=count, purpose=first["purpose"])
        examples = []
        for row in rows[:8]:
            payload = _json(row.get("payload"))
            state = payload.get("state")
            # 旧事件的 segment_id 是扫描结果的存储关联，并不代表 IP 的实际用途。
            meta = (_ip_risk_detail(state) if payload.get("segment_id") is not None
                    and state in ("conflict", "zombie") else row.get("detail") or "—")
            examples.append({"example_name": row.get("resource_label") or row.get("title"), "example_meta": meta})
        html_body = render_mail_template("todo", values, examples)
        subject = (f"AssetRealm 待办-⌈催办⌋：{count}条" if first["purpose"] == "reminder"
                   else f"AssetRealm 待办汇总：{count}条")
        text_body = f"{values['todo_title']}\n\n共 {count} 条待办。\n" + "\n".join(f"- {e['example_name']}：{e['example_meta']}" for e in examples)
        if count > len(examples):
            text_body += f"\n其余 {count - len(examples)} 条请登录通知中心查看。"
        return subject, text_body, html_body
    values = _template_values(first, purpose=first["purpose"])
    html_body = render_mail_template(first["kind"], values)
    reminder = first["purpose"] == "reminder"
    if first["kind"] == "alert":
        verdict = _json(first.get("payload")).get("verdict")
        titles = {
            "unreachable": ("主机连通异常！", "连通异常-⌈催办⌋"),
            "auth_failed": ("主机认证失败！", "认证失败-⌈催办⌋"),
            "auth_timeout": ("主机认证超时！", "认证超时-⌈催办⌋"),
            "key_changed": ("主机密钥变化！", "密钥变化-⌈催办⌋"),
        }
        title = titles.get(verdict, ("主机存活异常！", "存活异常-⌈催办⌋"))[int(reminder)]
    else:
        titles = {"due": ("资产到期提醒！", "资产到期-⌈催办⌋"),
                  "recycle": ("资产回收提醒！", "资产回收-⌈催办⌋")}
        title = titles[first["kind"]][int(reminder)]
    subject = "AssetRealm " + title
    return subject, first["detail"] or first["title"], html_body


def dispatch_due(limit: int = 20) -> int:
    """调度进程调用：先退回超时认领、再排未认领催办，最后异步投递队列里的邮件。

    退回要排在催办前面：一只事件这一轮刚从 claimed 退回 open，下一行 `_schedule_reminders`
    马上能看到它（退回时已经把 `next_remind_at` 设成 NOW()），不必再等下一轮 60 秒轮询。
    """
    with session() as conn:
        with conn.cursor() as cur:
            _release_expired_claims(cur)
            _schedule_reminders(cur)
            email_enabled = mail.read_config(cur).enabled
        conn.commit()
    # 开关关闭是暂停投递，不应认领队列或消耗重试次数。
    if not email_enabled:
        return 0
    sent = 0
    for _ in range(limit):
        batch = _claim_next_email_batch()
        if not batch:
            break
        if not _filter_obsolete_reminders(batch):
            continue
        rows = batch["rows"]
        if not batch["recipient_email"]:
            _finish_delivery_batch(rows, False, "收件人没有有效邮箱", blocked=True)
            continue
        try:
            subject, body, html_body = _render_delivery(batch)
            result = mail.send([batch["recipient_email"]], subject, body, mail.MAIL_NOTIFICATION, "batch:" + batch["batch_id"], html_body=html_body)
        except HTTPException as exc:
            # 409 说的是"邮件开关关着"或"SMTP 配置不全"——系统侧随时可能被管理员补好，
            # 不是这个收件人本身有问题，所以走普通重试退避，不标 blocked（见 `_finish_delivery` 顶注）。
            _finish_delivery_batch(rows, False, str(exc.detail))
        except Exception as exc:  # noqa: BLE001 - 投递失败必须留账，不能让调度器退出
            _finish_delivery_batch(rows, False, f"{type(exc).__name__}: {exc}")
        else:
            _finish_delivery_batch(rows, bool(result["ok"]), None if result["ok"] else result["detail"])
            sent += int(bool(result["ok"]))
    return sent


def prepare_reminders() -> None:
    """事件计算完成后独立安排催办，不等待 SMTP。"""
    with session() as conn:
        with conn.cursor() as cur:
            _release_expired_claims(cur)
            _schedule_reminders(cur)
        conn.commit()


def _send_claimed_batch(batch: dict) -> None:
    rows = batch["rows"]
    try:
        if not _filter_obsolete_reminders(batch):
            return
        rows = batch["rows"]
        if not batch["recipient_email"]:
            _finish_delivery_batch(rows, False, "收件人没有有效邮箱", blocked=True)
            return
        subject, body, html = _render_delivery(batch)
    except Exception as exc:
        _finish_delivery_batch(rows, False, f"邮件准备失败：{type(exc).__name__}")
        return
    try:
        result = mail.send([batch["recipient_email"]], subject, body, mail.MAIL_NOTIFICATION,
                           "batch:" + batch["batch_id"], html_body=html)
    except HTTPException as exc:
        # 配置或开关在认领后变化：撤销本次尝试，不消耗重试次数。
        with session() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE notification_deliveries SET status='queued', locked_at=NULL, "
                            "attempts=GREATEST(attempts-1,0), error=%s WHERE batch_id=%s AND status='sending'",
                            (str(exc.detail)[:255], batch["batch_id"]))
            conn.commit()
        return
    except Exception as exc:
        _finish_delivery_batch(rows, False, f"投递结果不确定，请核查：{type(exc).__name__}", blocked=True)
        return
    if result.get("uncertain"):
        _finish_delivery_batch(rows, False, "投递结果不确定，请核查邮件记录", blocked=True)
    else:
        ok = bool(result["ok"]) and batch["recipient_email"] not in result.get("refused", [])
        _finish_delivery_batch(rows, ok, None if ok else result["detail"])


def pump_mail_queue() -> int:
    """短周期调用，线程池内发送；限速按本调度进程的滚动一分钟计数。"""
    global _mail_active
    for future in _mail_active:
        if future.done() and future.exception():
            log.error("notification_mail_worker_failed err=%s", future.exception())
    _mail_active = {future for future in _mail_active if not future.done()}
    with session() as conn:
        with conn.cursor() as cur:
            cfg = mail.read_config(cur)
    if not cfg.enabled or mail.missing_fields(cfg):
        return 0
    now = time.monotonic()
    while _mail_starts and _mail_starts[0] <= now - 60:
        _mail_starts.popleft()
    started = 0
    while len(_mail_active) < MAIL_CONCURRENCY and len(_mail_starts) < MAIL_PER_MINUTE:
        batch = _claim_next_email_batch()
        if not batch:
            break
        _mail_starts.append(time.monotonic())
        _mail_active.add(_mail_pool.submit(_send_claimed_batch, batch))
        started += 1
    return started


class InboxItem(BaseModel):
    id: int
    kind: str
    kind_label: str
    severity: str
    title: str
    detail: str | None
    target: str | None
    vm_id: int | None
    occurred_at: str | None
    state: str
    origin: str
    read: bool
    claimed_by: str | None
    claimed_at: str | None
    email_status: str | None


class InboxCounts(BaseModel):
    total: int
    unread: int
    by_kind: dict[str, int]
    by_state: dict[str, int]
    email_by_status: dict[str, int]


class InboxPagination(BaseModel):
    """当前筛选条件下的分页事实；总览 counts 仍是个人全量收件箱统计。"""
    offset: int
    limit: int
    total: int
    has_more: bool


class InboxOut(BaseModel):
    counts: InboxCounts
    pagination: InboxPagination
    items: list[InboxItem]
    # 「平台站内用户级通知」这枚开关此刻的值。关着时上面三样全是空/零——不是没有通知，
    # 是这一页没在给这个人算；邮件渠道是另一条独立通路，不受这枚开关影响，照常产生、
    # 照常投递（见 `_notification_tick`/`reconcile`：开关只管 GET 这一侧要不要把事算给谁看）。
    station_enabled: bool
    can_manage: bool = False


def _counts(cur, user_id: int) -> InboxCounts:
    cur.execute(
        "SELECT e.kind, e.state, r.read_at FROM notification_recipients r "
        "JOIN notification_events e ON e.id = r.event_id WHERE r.user_id = %s",
        (user_id,),
    )
    rows = cur.fetchall()
    cur.execute(
        "SELECT CASE WHEN d.status = 'failed' AND d.batch_id IS NULL AND d.error = '邮件通知开关是关闭的，先在系统设置里打开再发送' THEN 'skipped' ELSE d.status END AS status, COUNT(*) AS n FROM notification_deliveries d "
        "JOIN notification_recipients r ON r.id = d.recipient_id "
        "WHERE r.user_id = %s AND d.channel = 'email' AND d.purpose <> 'manual' GROUP BY CASE WHEN d.status = 'failed' AND d.batch_id IS NULL AND d.error = '邮件通知开关是关闭的，先在系统设置里打开再发送' THEN 'skipped' ELSE d.status END",
        (user_id,),
    )
    email_by_status = {k: 0 for k in ("queued", "sending", "sent", "failed", "blocked", "skipped")}
    email_by_status.update({row["status"]: int(row["n"]) for row in cur.fetchall()})
    return InboxCounts(
        total=len(rows), unread=sum(r["read_at"] is None for r in rows),
        by_kind={k: sum(r["kind"] == k for r in rows) for k in KIND_ORDER},
        by_state={k: sum(r["state"] == k for r in rows) for k in ("open", "claimed", "resolved", "closed")},
        email_by_status=email_by_status,
    )


@router.get("/notifications", response_model=InboxOut)
def list_notifications(kind: str | None = None, unread: bool | None = None,
                       state: str | None = None, limit: int = Query(50, ge=1, le=200),
                       offset: int = Query(0, ge=0), user: dict = Depends(current_user)):
    if kind is not None and kind not in KIND_LABEL:
        raise HTTPException(status_code=422, detail="没有这种通知类型")
    if state is not None and state not in (*OPEN_STATES, "resolved", "closed"):
        raise HTTPException(status_code=422, detail="没有这种处理状态")
    with session() as conn:
        with conn.cursor() as cur:
            if not _station_enabled(cur):
                # 闸没开就不给这个人算：事件、催办、邮件照常在后台走它们自己那条路
                # （`_notification_tick`），这一页只是不把结果摊给这个人看。
                empty_counts = InboxCounts(total=0, unread=0, by_kind={k: 0 for k in KIND_ORDER},
                                           by_state={k: 0 for k in ("open", "claimed", "resolved", "closed")},
                                           email_by_status={k: 0 for k in ("queued", "sending", "sent", "failed", "blocked", "skipped")})
                return InboxOut(counts=empty_counts,
                                pagination=InboxPagination(offset=offset, limit=limit, total=0, has_more=False),
                                items=[], station_enabled=False)
    where, args = ["r.user_id = %s"], [user["id"]]
    if kind:
        where.append("e.kind = %s"); args.append(kind)
    if unread is True:
        where.append("r.read_at IS NULL")
    if unread is False:
        where.append("r.read_at IS NOT NULL")
    if state:
        where.append("e.state = %s"); args.append(state)
    sql = (
        "SELECT e.id, e.kind, e.severity, e.title, e.detail, e.resource_label, e.vm_id, e.observed_at, e.created_at, "
        "e.state, e.origin, e.claimed_at, r.read_at, u.display_name AS claimed_by, "
        "(SELECT CASE WHEN d.status = 'failed' AND d.batch_id IS NULL AND d.error = '邮件通知开关是关闭的，先在系统设置里打开再发送' THEN 'skipped' ELSE d.status END FROM notification_deliveries d WHERE d.event_id = e.id AND d.recipient_id = r.id "
        "AND d.channel = 'email' AND d.purpose <> 'manual' ORDER BY d.id DESC LIMIT 1) AS email_status "
        "FROM notification_recipients r JOIN notification_events e ON e.id = r.event_id "
        "LEFT JOIN users u ON u.id = e.claimed_by WHERE " + " AND ".join(where) +
        " ORDER BY (e.state IN ('open','claimed')) DESC, e.created_at DESC, e.id DESC LIMIT %s OFFSET %s"
    )
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM notification_recipients r "
                "JOIN notification_events e ON e.id = r.event_id WHERE " + " AND ".join(where),
                args,
            )
            matched_total = int(cur.fetchone()["n"])
            cur.execute(sql, args + [limit, offset])
            rows = cur.fetchall()
            counts = _counts(cur, user["id"])
            can_manage = _is_system_group_member(cur, user["id"])
    return InboxOut(counts=counts, pagination=InboxPagination(
        offset=offset, limit=limit, total=matched_total, has_more=offset + len(rows) < matched_total,
    ), items=[InboxItem(
        id=r["id"], kind=r["kind"], kind_label=KIND_LABEL.get(r["kind"], r["kind"]), severity=r["severity"],
        title=r["title"], detail=r["detail"], target=r["resource_label"], vm_id=r["vm_id"],
        occurred_at=_iso(r["observed_at"] or r["created_at"]), state=r["state"], origin=r["origin"],
        read=r["read_at"] is not None, claimed_by=r["claimed_by"], claimed_at=_iso(r["claimed_at"]),
        email_status=r["email_status"],
    ) for r in rows], station_enabled=True, can_manage=can_manage)


class SummaryOut(BaseModel):
    unread: int
    unread_by_kind: dict[str, int]
    station_enabled: bool
    email_ready: bool


@router.get("/notifications/summary", response_model=SummaryOut)
def read_summary(user: dict = Depends(current_user)):
    """导航栏铃铛要的一手数。与 `GET /notifications` 同一条闸门：开关关着就是全 0——
    邮件渠道不受这枚开关影响，`email_ready` 仍按真实 SMTP 配置走。"""
    with session() as conn:
        with conn.cursor() as cur:
            cfg = mail.read_config(cur)
            email_ready = cfg.enabled and not mail.missing_fields(cfg)
            if not _station_enabled(cur):
                return SummaryOut(unread=0, unread_by_kind={k: 0 for k in KIND_ORDER},
                                  station_enabled=False, email_ready=email_ready)
            counts = _counts(cur, user["id"])
            cur.execute(
                "SELECT e.kind, COUNT(*) AS n FROM notification_recipients r "
                "JOIN notification_events e ON e.id = r.event_id "
                "WHERE r.user_id = %s AND r.read_at IS NULL GROUP BY e.kind",
                (user["id"],),
            )
            unread_by_kind = {k: 0 for k in KIND_ORDER}
            unread_by_kind.update({row["kind"]: int(row["n"]) for row in cur.fetchall()})
    return SummaryOut(unread=counts.unread, unread_by_kind=unread_by_kind,
                      station_enabled=True, email_ready=email_ready)


class ActionIn(BaseModel):
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("note")
    @classmethod
    def _trim(cls, value: str | None) -> str | None:
        return value.strip() if value else None


def _my_recipient(cur, event_id: int, user_id: int) -> dict:
    cur.execute("SELECT * FROM notification_recipients WHERE event_id = %s AND user_id = %s", (event_id, user_id))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="这一事件不在你的收件箱中")
    return row


@router.post("/notifications/{event_id}/manual-delivery")
def manual_delivery(event_id: int, user: dict = Depends(current_user)):
    """管理员按事件的当前路由手动投递；每次请求独立留痕。"""
    started = time.monotonic()
    with session() as conn:
        with conn.cursor() as cur:
            if not _is_system_group_member(cur, user["id"]):
                raise HTTPException(status_code=403, detail="仅系统管理组成员可以手动投递")
            _my_recipient(cur, event_id, user["id"])
            cfg = mail.read_config(cur, snapshot(cur))
            if not cfg.enabled:
                raise HTTPException(status_code=409, detail="邮件未启用，请先在系统设置中开启")
            if mail.missing_fields(cfg):
                raise HTTPException(status_code=409, detail="邮件配置不完整，请先完善系统设置")
            cur.execute("SELECT id, vm_id, kind, state FROM notification_events WHERE id=%s FOR UPDATE", (event_id,))
            event = cur.fetchone()
            if not event:
                raise HTTPException(status_code=404, detail="通知事件不存在")
            if event["state"] not in OPEN_STATES:
                raise HTTPException(status_code=409, detail="事件已结束，不能手动投递")
            people = _recipient_rows(cur, event["vm_id"], event["kind"])
            if not people:
                raise HTTPException(status_code=409, detail="没有符合条件的当前收件人")
            request_id = uuid.uuid4().hex
            names = []
            for person, role in people:
                name = person.get("display_name") or person["username"]
                cur.execute("SELECT id FROM notification_recipients WHERE event_id=%s AND user_id=%s", (event_id, person["id"]))
                recipient = cur.fetchone()
                if recipient:
                    recipient_id = recipient["id"]
                else:
                    cur.execute("INSERT INTO notification_recipients (event_id,user_id,recipient_name,recipient_email,recipient_role) VALUES (%s,%s,%s,%s,%s)",
                                (event_id, person["id"], name, person.get("email"), role))
                    recipient_id = cur.lastrowid
                email = person.get("email")
                status = "queued" if email else "blocked"
                cur.execute("INSERT INTO notification_deliveries (delivery_key,event_id,recipient_id,delivery_email,channel,purpose,status,error) "
                            "VALUES (%s,%s,%s,%s,'email','manual',%s,%s)",
                            (f"{event_id}:{recipient_id}:manual:{request_id}:email", event_id, recipient_id,
                             email, status, None if email else "收件人没有有效邮箱"))
                names.append(name)
            _action(cur, event_id, "manual_delivery", user, "手动投递：" + "、".join(names),
                    {"request_id": request_id, "recipient_count": len(names)})
            oplog.insert(cur, event_type="platform_op", object_type="platform", action="send",
                         field="通知手动投递", ref=str(event_id), label=f"通知 #{event_id}",
                         new=f"已生成 {len(names)} 条投递记录", user=user,
                         detail={"notification_id": event_id, "request_id": request_id, "recipients": names})
        conn.commit()
    log.info("manual_delivery_queued event_id=%s recipients=%s duration_ms=%s", event_id, len(names), round((time.monotonic() - started) * 1000))
    return {"ok": True, "recipient_count": len(names)}


@router.post("/notifications/{event_id}/read")
def mark_read(event_id: int, user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            recipient = _my_recipient(cur, event_id, user["id"])
            if recipient["read_at"] is None:
                cur.execute("UPDATE notification_recipients SET read_at = NOW() WHERE id = %s", (recipient["id"],))
                _action(cur, event_id, "read", user)
        conn.commit()
    return {"ok": True}


@router.post("/notifications/{event_id}/acknowledge")
def acknowledge(event_id: int, body: ActionIn, user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            recipient = _my_recipient(cur, event_id, user["id"])
            if recipient["acknowledged_at"] is None:
                cur.execute("UPDATE notification_recipients SET acknowledged_at = NOW(), read_at = COALESCE(read_at, NOW()) WHERE id = %s", (recipient["id"],))
                _action(cur, event_id, "acknowledged", user, body.note)
        conn.commit()
    return {"ok": True}


@router.post("/notifications/{event_id}/claim")
def claim(event_id: int, body: ActionIn, user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            if not _is_system_group_member(cur, user["id"]):
                raise HTTPException(status_code=403, detail="仅系统管理组成员可以认领事件")
            recipient = _my_recipient(cur, event_id, user["id"])
            cur.execute("SELECT severity, state FROM notification_events WHERE id = %s FOR UPDATE", (event_id,))
            event = cur.fetchone()
            if not event:
                raise HTTPException(status_code=404, detail="通知事件不存在")
            if event["state"] not in OPEN_STATES:
                raise HTTPException(status_code=409, detail="事件已经结束，不能认领")
            if event["severity"] in ("critical", "high") and not body.note:
                raise HTTPException(status_code=422, detail="高等级事件认领时必须填写处理说明")
            cur.execute(
                "UPDATE notification_events SET state = 'claimed', claimed_by = %s, claimed_at = NOW(), next_remind_at = NULL "
                "WHERE id = %s AND state = 'open'",
                (user["id"], event_id),
            )
            if cur.rowcount != 1:
                raise HTTPException(status_code=409, detail="该事件刚刚被其他成员认领")
            # 认领是承担处置责任，语义上必然包含“已看到”。仅更新认领人自己的
            # 收件记录，不替其他收件人确认；若其此前尚未确认，则补一条独立审计记录。
            if recipient["acknowledged_at"] is None:
                cur.execute(
                    "UPDATE notification_recipients SET acknowledged_at = NOW(), read_at = COALESCE(read_at, NOW()) "
                    "WHERE id = %s AND acknowledged_at IS NULL",
                    (recipient["id"],),
                )
                if cur.rowcount == 1:
                    _action(cur, event_id, "acknowledged", user, "随认领自动确认已知悉")
            _action(cur, event_id, "claimed", user, body.note)
        conn.commit()
    return {"ok": True}


@router.post("/notifications/{event_id}/close")
def close(event_id: int, body: ActionIn, user: dict = Depends(current_user)):
    if not body.note:
        raise HTTPException(status_code=422, detail="人工关闭事件必须填写关闭原因")
    with session() as conn:
        with conn.cursor() as cur:
            if not _is_system_group_member(cur, user["id"]):
                raise HTTPException(status_code=403, detail="仅系统管理组成员可以关闭事件")
            _my_recipient(cur, event_id, user["id"])
            cur.execute("SELECT state, claimed_by FROM notification_events WHERE id = %s FOR UPDATE", (event_id,))
            event = cur.fetchone()
            if not event:
                raise HTTPException(status_code=404, detail="通知事件不存在")
            if event["state"] == "open":
                raise HTTPException(status_code=409, detail="请先认领事件，再填写关闭原因")
            if event["state"] != "claimed":
                raise HTTPException(status_code=409, detail="事件已经结束，不能重复关闭")
            if event["claimed_by"] != user["id"]:
                raise HTTPException(status_code=403, detail="仅认领人可以关闭事件")
            cur.execute(
                "UPDATE notification_events SET state = 'closed', closed_at = NOW(), resolution_note = %s, next_remind_at = NULL "
                "WHERE id = %s AND state = 'claimed' AND claimed_by = %s",
                (body.note, event_id, user["id"]),
            )
            if cur.rowcount != 1:
                raise HTTPException(status_code=409, detail="事件状态刚刚变化，请刷新后重试")
            _action(cur, event_id, "closed", user, body.note)
        conn.commit()
    return {"ok": True}


@router.post("/notifications/{event_id}/comments")
def comment(event_id: int, body: ActionIn, user: dict = Depends(current_user)):
    if not body.note:
        raise HTTPException(status_code=422, detail="处理说明不能为空")
    with session() as conn:
        with conn.cursor() as cur:
            _my_recipient(cur, event_id, user["id"])
            _action(cur, event_id, "comment", user, body.note)
        conn.commit()
    return {"ok": True}


class RecipientDetail(BaseModel):
    name: str
    email: str | None
    role: str
    is_current_owner: bool | None = None
    read_at: str | None
    acknowledged_at: str | None
    email_status: str | None
    email_error: str | None
    email_deliveries: list[dict]


class ActionDetail(BaseModel):
    action: str
    actor: str
    note: str | None
    at: str


class EventDetail(BaseModel):
    item: InboxItem
    can_manage: bool
    can_acknowledge: bool
    can_close: bool
    recipients: list[RecipientDetail]
    actions: list[ActionDetail]


def _reminder_position(delivery: dict, actions: list[dict]) -> tuple[int | None, int | None]:
    """新键直接带周期；旧键仅在时间线能唯一匹配时还原周期。"""
    if delivery["purpose"] != "reminder":
        return None, None
    match = re.search(r":reminder:(?:cycle(\d+):)?(\d+):email$", delivery.get("delivery_key") or "")
    if not match:
        return None, None
    sequence = int(match.group(2))
    if not 1 <= sequence <= REMIND_CYCLE_LIMIT:
        return None, None
    if match.group(1) is not None:
        return int(match.group(1)), sequence
    candidates = [a for a in actions if a["action"] == "reminded"
                  and re.search(r"第\s*" + str(sequence) + r"\s*次催办", a.get("note") or "")
                  and a.get("created_at") and delivery.get("created_at")
                  and abs((a["created_at"] - delivery["created_at"]).total_seconds()) <= 10]
    if len(candidates) != 1:
        return None, None
    candidate = candidates[0]
    if candidate.get("remind_cycle") is not None:
        return int(candidate["remind_cycle"]), sequence
    # 旧版没有周期字段；只有此前没有认领超时退回，且后续明确周期仍为 0，才可归入第一个周期。
    prior_releases = [a for a in actions if a["action"] == "unclaimed" and a.get("created_at")
                      and a["created_at"] <= candidate["created_at"]]
    explicit_cycles = {a["remind_cycle"] for a in actions if a["action"] == "reminded" and a.get("remind_cycle") is not None}
    if not prior_releases and (not explicit_cycles or min(explicit_cycles) == 0):
        return 0, sequence
    return None, None


@router.get("/notifications/{event_id}", response_model=EventDetail)
def notification_detail(event_id: int, user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            mine = _my_recipient(cur, event_id, user["id"])
            can_manage = _is_system_group_member(cur, user["id"])
            # ``e.claimed_by`` is the numeric user id.  Keep the display name under a
            # distinct alias: using the same name makes DictCursor return the id and
            # breaks the response model as soon as an event is claimed.
            cur.execute(
                "SELECT e.*, u.display_name AS claimed_by_name, v.id AS current_vm_id, "
                "v.owner_user_id AS current_owner_user_id FROM notification_events e "
                "LEFT JOIN users u ON u.id = e.claimed_by LEFT JOIN vms v ON v.id = e.vm_id WHERE e.id = %s", (event_id,)
            )
            event = cur.fetchone()
            if not event:
                raise HTTPException(status_code=404, detail="通知事件不存在")
            recipient_where = "event_id = %s" if can_manage else "id = %s"
            recipient_arg = event_id if can_manage else mine["id"]
            cur.execute(
                "SELECT r.*, (SELECT CASE WHEN d.status = 'failed' AND d.batch_id IS NULL AND d.error = '邮件通知开关是关闭的，先在系统设置里打开再发送' THEN 'skipped' ELSE d.status END FROM notification_deliveries d WHERE d.recipient_id = r.id "
                "AND d.channel = 'email' AND d.purpose <> 'manual' ORDER BY d.id DESC LIMIT 1) AS email_status, "
                "(SELECT d.error FROM notification_deliveries d WHERE d.recipient_id = r.id "
                "AND d.channel = 'email' AND d.purpose <> 'manual' ORDER BY d.id DESC LIMIT 1) AS email_error "
                "FROM notification_recipients r WHERE " + recipient_where + " ORDER BY r.recipient_role, r.id",
                (recipient_arg,),
            )
            recipients = cur.fetchall()
            cur.execute(
                "SELECT d.recipient_id, d.delivery_key, d.delivery_email, d.purpose, d.status, d.error, d.batch_id, d.attempts, "
                "d.sent_at, d.created_at FROM notification_deliveries d "
                "JOIN notification_recipients r ON r.id = d.recipient_id "
                "WHERE r.event_id = %s AND d.channel = 'email' AND d.purpose <> 'manual' ORDER BY d.id ASC",
                (event_id,),
            )
            delivery_rows = _system_email_deliveries(cur.fetchall())
            cur.execute(
                "SELECT actor_name, action, note, remind_cycle, created_at FROM notification_actions WHERE event_id = %s ORDER BY created_at, id",
                (event_id,),
            )
            actions = cur.fetchall()
    mine_delivery = next((row for row in recipients if row["id"] == mine["id"]), None)
    item = InboxItem(id=event["id"], kind=event["kind"], kind_label=KIND_LABEL.get(event["kind"], event["kind"]),
                     severity=event["severity"], title=event["title"], detail=event["detail"], target=event["resource_label"],
                     vm_id=event["vm_id"], occurred_at=_iso(event["observed_at"] or event["created_at"]), state=event["state"],
                     origin=event["origin"], read=mine["read_at"] is not None, claimed_by=event["claimed_by_name"],
                     claimed_at=_iso(event["claimed_at"]), email_status=mine_delivery["email_status"] if mine_delivery else None)
    return EventDetail(item=item, can_manage=can_manage,
                       can_acknowledge=mine["acknowledged_at"] is None,
                       can_close=can_manage and event["state"] == "claimed" and event["claimed_by"] == user["id"],
                       recipients=[RecipientDetail(name=r["recipient_name"], email=r["recipient_email"], role=r["recipient_role"],
                                                    is_current_owner=(event["current_owner_user_id"] is not None and r["user_id"] == event["current_owner_user_id"] if r["recipient_role"] == "owner" and event["current_vm_id"] is not None else None), read_at=_iso(r["read_at"]),
                                                    acknowledged_at=_iso(r["acknowledged_at"]), email_status=r["email_status"], email_error=r["email_error"],
                                                    email_deliveries=[{"purpose": d["purpose"], "status": ("skipped" if d["status"] == "failed" and not d["batch_id"] and d["error"] == "邮件通知开关是关闭的，先在系统设置里打开再发送" else d["status"]), "error": d["error"],
                                                                       "batch_id": d["batch_id"], "attempts": d["attempts"], "delivery_email": d["delivery_email"],
                                                                       "sent_at": _iso(d["sent_at"]), "created_at": _iso(d["created_at"]),
                                                                       "remind_cycle": _reminder_position(d, actions)[0], "remind_sequence": _reminder_position(d, actions)[1]}
                                                                      for d in delivery_rows if d["recipient_id"] == r["id"]])
                                   for r in recipients],
                       actions=[ActionDetail(action=a["action"], actor=a["actor_name"], note=a["note"], at=_iso(a["created_at"]) or "") for a in actions])
