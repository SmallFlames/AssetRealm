"""
回收清单：到期资产的处置流水。

一台机器进清单有两条路，判据只在本模块写一次：
  - manual    人工标记（唯一由人新建的条目，落 recycle_items，状态待处置）
  - expired   到期日已过（读时现算，不落库——没有排程器，就不该有"某次扫描记下了"的假证据）

无主资产不进清单（2026-11-20 回收清单任务书口径）：只有有归属且到期的资产才具备准入资格，
台账读不出负责人的机器属于其他资产管理场景。判据不落库，跟着台账现值当天变——补上负责人、
改了到期日，这台机器就自己出清单，不需要谁去"清理"一条自动记录。

落库的只有人的动作：标记、确认已处置、取消、延期。已取消的条目等于申请作废，不再出现在清单上。

台账那一栏只被一件事写：确认已处置 → 'recycled'。标记与取消都不动它（用户口径），
所以 'to_recycle' 这一档目前仍没有写入者，清单也不依赖它——要不要处置由这张表自己说。

运维是在 PVE 侧手动删的机器，平台对 PVE 只读：'已闭环' 记的是"人确认处置完了"这个结论，
不是平台动过手的证据。
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from .db import session
from .deps import current_user, editor_user
from .ledger import ASSET_STATUSES, _log_manual
from .liveness import (LIVENESS_LABEL, REASON_SQL, RECYCLED_KEY, RECYCLED_LABEL,
                       liveness_of)
from .logger import get_logger

log = get_logger("recycle")

router = APIRouter(tags=["回收清单"])

# 库里 dispose_note 是 VARCHAR(255)，拦在 200 是给"贴一整段工单进来"的手滑兜底，
# 不是给正常填写设限
_NOTE_MAX = 200

ORIGIN_LABEL = {"manual": "人工标记", "expired": "已到期", "ownerless": "无主"}
# 任务书（2026-11-20）口径：确认处置完成的终态叫「已闭环」；cancelled 是申请作废，不进清单
DISPOSE_LABEL = {"pending": "待处置", "disposed": "已闭环", "cancelled": "已取消"}
_ENV_LABEL = {"prod": "生产", "test": "测试", "dev": "开发", "demo": "演示"}

# 每段判据只在这里写一次：清单查询、抬头计数、写入前复核全走同一段字符串，
# 免得出现"页面数出来 100 台、接口说 99 台"这种两张皮。
# 无主 = 负责人账号与归属对象文本两栏都读不出来（用户口径：不看台账状态，两栏都空就算）。
_OWNERLESS = "(v.owner_user_id IS NULL AND (v.owner_object IS NULL OR v.owner_object = ''))"
_EXPIRED = "(v.expiry_date IS NOT NULL AND v.expiry_date < CURDATE())"
# 已有未关闭的落库条目，就不再画一份派生行——那条记录代表这个判据
_HAS_ITEM = (
    "EXISTS (SELECT 1 FROM recycle_items r WHERE r.vm_id = v.id "
    "AND r.dispose_state <> 'cancelled')"
)
# 已回收是闭环结论，判据再成立也不回清单
_NOT_RECYCLED = "v.asset_status <> 'recycled'"
# 数据源上已经读不到这台机器的不进清单：它的"不见了"另有可见性证据链，
# 不在处置流水里重复出现一遍
_SEEN = "v.missing_since IS NULL"

# 台账现值里两条查询都要取的那些栏。名称/节点/VMID 不在这里：落库条目上它们由快照兜底，
# 派生条目直接读台账，两处各写各的，别名不许撞——同一个 SELECT 里出现两次 AS name，
# 游标只留最后一个，快照兜底会被现值悄悄盖掉
_VM_BASE_COLS = (
    "v.id AS vm_id, v.ip AS ip, "
    "v.asset_status AS asset_status, v.expiry_date AS expiry_date, "
    "v.plan_duration AS plan_duration, "
    "v.owner_object AS owner_object, v.owner_user_id AS owner_user_id, v.env AS env, "
    "v.power_state AS power_state, "
    # 存活那一栏与台账、存活检测页同一只判据、同一条成因表达式（见 app/liveness.py）
    "(c.id IS NOT NULL AND c.password_enc IS NOT NULL) AS has_pwd, c.pwd_check AS pwd_check, "
    f"{REASON_SQL} AS probe_reason, "
    "ou.display_name AS owner_name"
)
_VM_IDENTITY = "v.name AS name, v.node AS node, v.vmid AS vmid"

# 落库条目一条不漏（待处置、已处置、已取消，含机器已注销的历史行）。
# 台账注销后 vm_id 被置空、v 那侧全 NULL，快照三栏顶上；注销的机器不算"无主"——
# 那是台账没了，不是没人管
_Q_ITEMS = (
    "SELECT r.id AS id, r.reason AS origin, "
    "r.application_reason AS application_reason, "
    "r.dispose_state AS dispose_state, r.marked_at AS marked_at, r.deadline AS deadline, "
    "r.disposed_at AS disposed_at, r.dispose_note AS dispose_note, "
    "COALESCE((SELECT e.state FROM notification_events e WHERE e.open_key=CONCAT('recycle:item:', r.id) LIMIT 1), 'open') AS workflow_state, "
    + _VM_BASE_COLS + ", "
    "COALESCE(v.name, r.vm_snapshot_name) AS name, "
    "COALESCE(v.node, r.vm_snapshot_node) AS node, "
    "COALESCE(v.vmid, r.vm_snapshot_vmid) AS vmid, "
    "mu.display_name AS marked_by_name, du.display_name AS disposed_by_name, "
    "(v.id IS NOT NULL AND " + _OWNERLESS + ") AS ownerless "
    "FROM recycle_items r "
    "LEFT JOIN vms v ON v.id = r.vm_id "
    "LEFT JOIN vm_credentials c ON c.vm_id = v.id "
    "LEFT JOIN users ou ON ou.id = v.owner_user_id "
    "LEFT JOIN users mu ON mu.id = r.marked_by "
    "LEFT JOIN users du ON du.id = r.disposed_by"
)

# 派生条目：只有「有归属且到期日已过」这一条判据（任务书口径：无主资产不进清单）。
# 无主栏为兼容旧页面的返回结构保留，恒 0。
_Q_DERIVED = (
    "SELECT NULL AS id, " + _VM_BASE_COLS + ", " + _VM_IDENTITY + ", "
    "'expired' AS origin, "
    "NULL AS dispose_state, NULL AS marked_at, NULL AS deadline, NULL AS disposed_at, "
    "NULL AS application_reason, NULL AS dispose_note, NULL AS marked_by_name, NULL AS disposed_by_name, "
    "0 AS ownerless "
    "FROM vms v LEFT JOIN users ou ON ou.id = v.owner_user_id "
    "LEFT JOIN vm_credentials c ON c.vm_id = v.id "
    "WHERE " + _SEEN + " AND " + _NOT_RECYCLED + " AND " + _EXPIRED +
    " AND NOT (" + _OWNERLESS + ") AND NOT " + _HAS_ITEM
)


def _derived_origin(cur, vm_id: int) -> str | None:
    """这台机器此刻凭哪条判据在清单上。与清单查询共用同一段判据，两处不会各算一套。"""
    cur.execute("SELECT (" + _EXPIRED + ") AND NOT (" + _OWNERLESS + ") AS e "
                "FROM vms v WHERE v.id = %s", (vm_id,))
    hit = cur.fetchone()
    if not hit:
        return None
    return "expired" if hit["e"] else None


class RecycleItem(BaseModel):
    """一行清单。id 为空表示这一行由判据现算，库里还没有对应条目。"""

    id: int | None
    vm_id: int | None
    live: bool
    name: str | None
    node: str | None
    vmid: int | None
    ip: str | None
    asset_status: str | None
    asset_status_label: str | None
    # 存活结论与台账、存活检测页同一只判据（app/liveness.py::liveness_of）。
    # 台账行已注销的历史行给 'no_ledger'：机器不在了，任何存活措辞都是编造
    liveness: str | None
    liveness_label: str | None
    origin: str
    origin_label: str
    application_reason: str | None = None
    ownerless: bool
    owner_object: str | None
    owner_name: str | None
    env_label: str | None
    expiry_date: str | None
    # 计划使用时长只为「长期」那一档的空到期日下发（与台账同一只措辞判据），页面不参与推算
    plan_duration: str | None
    overdue_days: int | None
    marked_by_name: str | None
    marked_at: str | None
    deadline: str | None
    overdue_deadline: bool
    dispose_state: str | None
    dispose_state_label: str | None
    disposed_by_name: str | None
    disposed_at: str | None
    dispose_note: str | None
    workflow_stage: str | None = None


class RecycleSummary(BaseModel):
    total: int
    pending: int
    disposed: int
    cancelled: int
    expired: int
    ownerless: int
    manual: int


class RecycleOut(BaseModel):
    summary: RecycleSummary
    items: list[RecycleItem]
    # 处置期限天数取自 system_settings.recycle.deadline_days；读不到就是 None，页面写「未配置」
    # （第八十九轮迁移 0045 把那一行删了——设置页没有对应的栏位，所以这一栏现在恒为 None，
    #  行上的「处置期限」画成「处置期限未配置」；已经存过期限的历史行不受影响）
    deadline_days: int | None
    today: str
    can_manage: bool = False


class NoteIn(BaseModel):
    note: str | None = None

    @field_validator("note")
    @classmethod
    def _note(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if len(v) > _NOTE_MAX:
            raise ValueError(f"处置备注过长（超过 {_NOTE_MAX} 字），请摘要填写")
        return v


class MarkIn(NoteIn):
    vm_id: int
    note: str = Field(min_length=1, max_length=200)

    @field_validator("note")
    @classmethod
    def _required_reason(cls, v: str | None) -> str:
        if not v or not v.strip():
            raise ValueError("请填写回收申请原因")
        return v.strip()


class DisposeIn(NoteIn):
    vm_id: int


class ActionIn(NoteIn):
    action: str

    @field_validator("action")
    @classmethod
    def _action(cls, v: str) -> str:
        if v not in ("dispose", "cancel"):
            raise ValueError("回收条目只能确认已处置或取消")
        return v


class ExtendIn(BaseModel):
    vm_id: int
    expiry_date: str

    @field_validator("expiry_date")
    @classmethod
    def _expiry(cls, v: str) -> date:
        v = (v or "").strip()
        try:
            return date.fromisoformat(v)
        except ValueError:
            raise ValueError("到期日期格式不正确（应为 YYYY-MM-DD）") from None


class ExtendOut(BaseModel):
    ok: bool
    # 新日期仍早于今天时这台机器还留在清单上（仍算到期）；晚于今天则自动退出
    stays: bool
    expiry_date: str


class BatchDisposeIn(NoteIn):
    vm_ids: list[int]

    @field_validator("vm_ids")
    @classmethod
    def _ids(cls, v: list[int]) -> list[int]:
        seen: set[int] = set()
        out: list[int] = []
        for x in v:
            if x not in seen:
                seen.add(x)
                out.append(x)
        if not out:
            raise ValueError("没有选择任何资产")
        return out


class BatchItemResult(BaseModel):
    vm_id: int
    ok: bool
    error: str | None = None


class BatchDisposeOut(BaseModel):
    total: int
    succeeded: int
    failed: int
    results: list[BatchItemResult]


def _fmt_dt(dt) -> str | None:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else None


def _fmt_d(d) -> str | None:
    return d.strftime("%Y-%m-%d") if d else None


def _deadline_days(cur) -> int | None:
    """天数从系统设置读，不在代码里写第二份默认值。"""
    cur.execute("SELECT value_json FROM system_settings WHERE setting_key = %s",
                ("recycle.deadline_days",))
    row = cur.fetchone()
    if not row:
        return None
    try:
        days = int(str(row["value_json"]).strip().strip('"'))
    except (TypeError, ValueError):
        return None
    return days if days > 0 else None


def _overdue(expiry, today: date) -> int | None:
    """只在真过了期时给天数。未到期返回 None，页面那一栏画「—」，不拿 0 冒充超期。"""
    if not expiry:
        return None
    days = (today - expiry).days
    return days if days > 0 else None


def _row_out(r: dict, today: date) -> RecycleItem:
    expiry = r.get("expiry_date")
    origin = r["origin"]
    state = r.get("dispose_state")
    workflow_state = r.get("workflow_state")
    workflow_stage = "closed" if state == "disposed" else ("physical_disposal" if workflow_state == "claimed" else "management_review")
    deadline = r.get("deadline")
    status = r.get("asset_status")
    # 判据与台账、存活检测页同一条（`app/liveness.py::liveness_of`）；但台账行已经不在了的历史行
    # 判不出任何存活结论——那一行连机器都没有，说「未登记口令」是编造，说「已注销」才是事实
    live = r.get("vm_id") is not None
    # 已回收的行传 asset_status 进去：探测早已停止，库里留的是停止前最后一次结论，
    # 这一栏不能再把它当现状说（与台账那一列同一只函数，同一个结论）
    live_key = None if not live else liveness_of(
        r.get("pwd_check"), r.get("power_state"), bool(r.get("has_pwd")),
        r.get("probe_reason"), status)
    return RecycleItem(
        id=r.get("id"),
        vm_id=r.get("vm_id"),
        live=live,
        name=r.get("name"),
        node=r.get("node"),
        vmid=r.get("vmid"),
        ip=r.get("ip"),
        asset_status=status,
        asset_status_label=ASSET_STATUSES.get(status) if status else None,
        liveness=live_key,
        liveness_label=(RECYCLED_LABEL if live_key == RECYCLED_KEY
                        else LIVENESS_LABEL[live_key] if live_key else LIVENESS_LABEL["no_ledger"]),
        origin=origin,
        origin_label=ORIGIN_LABEL.get(origin, origin),
        application_reason=r.get("application_reason"),
        ownerless=bool(r.get("ownerless")),
        owner_object=r.get("owner_object"),
        owner_name=r.get("owner_name"),
        env_label=_ENV_LABEL.get(r.get("env")) if r.get("env") else None,
        expiry_date=_fmt_d(expiry),
        plan_duration=r.get("plan_duration"),
        overdue_days=_overdue(expiry, today),
        marked_by_name=r.get("marked_by_name"),
        marked_at=_fmt_dt(r.get("marked_at")),
        deadline=_fmt_d(deadline),
        overdue_deadline=bool(deadline and deadline < today),
        dispose_state=state,
        dispose_state_label=DISPOSE_LABEL.get(state) if state else None,
        disposed_by_name=r.get("disposed_by_name"),
        disposed_at=_fmt_dt(r.get("disposed_at")),
        dispose_note=r.get("dispose_note"),
        workflow_stage=workflow_stage,
    )


def _rank(it: RecycleItem) -> int:
    """一屏之内先看人要动手的那几行：待处置在前，已闭环沉底。"""
    return 1 if it.dispose_state == "disposed" else 0


@router.get("/recycle", response_model=RecycleOut)
def read_recycle(user: dict = Depends(current_user)):
    """回收清单。读侧不写库：判据每天跟着台账现值变，落库的只有人的动作。"""
    with session() as conn:
        with conn.cursor() as cur:
            can_manage = _is_management(cur, user["id"])
            today = _today(cur)
            # 已取消的条目 = 申请作废（含延期退出），不再出现在清单上：行留给审计，页面不摆
            cur.execute(_Q_ITEMS + " WHERE r.dispose_state <> 'cancelled'")
            rows = list(cur.fetchall())
            cur.execute(_Q_DERIVED)
            rows += list(cur.fetchall())
            days = _deadline_days(cur)

    items = sorted(
        (_row_out(r, today) for r in rows),
        key=lambda it: (_rank(it), it.expiry_date or "9999-12-31", it.name or ""),
    )
    # 概览四个数与清单同一批行现算：已超期 = 待处置里到期日已过的（是待处置的子集，不重复累加）
    return RecycleOut(
        summary=RecycleSummary(
            total=len(items),
            pending=sum(1 for i in items if i.dispose_state in (None, "pending")),
            disposed=sum(1 for i in items if i.dispose_state == "disposed"),
            cancelled=sum(1 for i in items if i.dispose_state == "cancelled"),
            expired=sum(1 for i in items
                        if i.dispose_state in (None, "pending") and i.overdue_days is not None),
            ownerless=sum(1 for i in items if i.ownerless),
            manual=sum(1 for i in items if i.origin == "manual"),
        ),
        items=items,
        deadline_days=days,
        today=today.strftime("%Y-%m-%d"), can_manage=can_manage,
    )


def _today(cur) -> date:
    cur.execute("SELECT CURDATE() AS today")
    return cur.fetchone()["today"]


def _is_management(cur, user_id: int) -> bool:
    cur.execute("SELECT 1 FROM users u JOIN teams t ON t.id=u.team_id WHERE u.id=%s AND u.status<>0 AND t.status<>0 AND t.pinned=1 LIMIT 1", (user_id,))
    return cur.fetchone() is not None


def _require_management(cur, user: dict) -> None:
    if not _is_management(cur, user["id"]):
        raise HTTPException(status_code=403, detail="仅系统管理组成员可以处置或取消回收申请")


def _advance_recycle_event(cur, item_id: int, user: dict, *, action: str, note: str) -> None:
    """把回收申请事件与回收清单动作放在同一事务里推进。"""
    cur.execute(
        "SELECT id, state FROM notification_events WHERE open_key=%s "
        "AND state IN ('open','claimed') LIMIT 1 FOR UPDATE",
        (f"recycle:item:{item_id}",),
    )
    event = cur.fetchone()
    if not event:
        return
    if action == "resolved":
        cur.execute(
            "UPDATE notification_events SET state='resolved', resolved_at=NOW(), open_key=NULL, "
            "resolution_note=%s, next_remind_at=NULL WHERE id=%s AND state IN ('open','claimed')",
            (note, event["id"]),
        )
    else:
        cur.execute(
            "UPDATE notification_events SET state='closed', closed_at=NOW(), open_key=NULL, "
            "resolution_note=%s, next_remind_at=NULL WHERE id=%s AND state IN ('open','claimed')",
            (note, event["id"]),
        )
    if cur.rowcount != 1:
        return
    cur.execute(
        "UPDATE notification_deliveries SET status='blocked', locked_at=NULL, error=%s "
        "WHERE event_id=%s AND channel='email' AND purpose='reminder' AND status='queued'",
        ("回收申请已结束，催办取消", event["id"]),
    )
    cur.execute(
        "INSERT INTO notification_actions (event_id, actor_id, actor_name, action, note, detail) "
        "VALUES (%s,%s,%s,%s,%s,%s)",
        (event["id"], user["id"], user.get("display_name") or user.get("username"), action, note, None),
    )


@router.get("/recycle/permissions")
def recycle_permissions(user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            manager = _is_management(cur, user["id"])
    return {"can_apply": manager or user.get("role") in ("admin", "editor"), "can_manage": manager}


@router.get("/recycle/vms/{vm_id}/application", response_model=RecycleItem | None)
def get_recycle_application(vm_id: int, user: dict = Depends(current_user)):
    """Return the current manual application, never a cancelled historical one."""
    with session() as conn:
        with conn.cursor() as cur:
            _get_vm(cur, vm_id)
            cur.execute(_Q_ITEMS + " WHERE r.vm_id=%s AND r.reason='manual' "
                        "AND r.dispose_state IN ('pending','disposed') "
                        "ORDER BY (r.dispose_state='pending') DESC, r.id DESC LIMIT 1", (vm_id,))
            row = cur.fetchone()
            return _row_out(row, _today(cur)) if row else None


def _get_vm(cur, vm_id: int, *, lock: bool = False) -> dict:
    cur.execute("SELECT id, name, node, vmid, ip, asset_status, expiry_date, "
                "source_host_id, missing_since FROM vms WHERE id = %s" + (" FOR UPDATE" if lock else ""), (vm_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="台账记录不存在")
    return row


def _get_item(cur, item_id: int) -> dict:
    cur.execute("SELECT id, vm_id, reason, dispose_state FROM recycle_items WHERE id = %s",
                (item_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="回收条目不存在")
    return row


def _open_item(cur, vm_id: int) -> dict | None:
    cur.execute("SELECT id, vm_id, reason, dispose_state FROM recycle_items WHERE vm_id = %s "
                "AND dispose_state = 'pending' LIMIT 1", (vm_id,))
    return cur.fetchone()


def _insert_item(cur, vm: dict, origin: str, user: dict, note: str | None,
                 days: int | None, disposed: bool) -> int:
    """落一条回收条目。days 为 None 时整段期限表达式换成 NULL，不猜天数。"""
    deadline_sql = "DATE_ADD(CURDATE(), INTERVAL %s DAY)" if days is not None else "NULL"
    params: list = [vm["id"], vm["name"], vm["node"], vm["vmid"], origin, user["id"]]
    if disposed:
        params += [user["id"]]
    if days is not None:
        params.append(days)
    params.append(note)
    cols = ("vm_id, vm_snapshot_name, vm_snapshot_node, vm_snapshot_vmid, reason, marked_by, "
            "deadline, application_reason")
    vals = ("%s, %s, %s, %s, %s, %s, " + deadline_sql + ", %s")
    if disposed:
        cols = ("vm_id, vm_snapshot_name, vm_snapshot_node, vm_snapshot_vmid, reason, "
                "marked_by, marked_at, disposed_by, disposed_at, dispose_state, "
                "deadline, dispose_note")
        vals = ("%s, %s, %s, %s, %s, %s, NOW(), %s, NOW(), 'disposed', "
                + deadline_sql + ", %s")
    cur.execute("INSERT INTO recycle_items (" + cols + ") VALUES (" + vals + ")", tuple(params))
    return int(cur.lastrowid)


def _item_out(cur, item_id: int, today: date) -> RecycleItem:
    cur.execute(_Q_ITEMS + " WHERE r.id = %s", (item_id,))
    return _row_out(cur.fetchone(), today)


def _dispose(cur, vm: dict, user: dict, note: str | None, origin: str,
             days: int | None, prev: str | None) -> int:
    """确认已处置：落一条已闭环记录 + 台账置已回收 + 两条审计（动作与状态各一条）。

    prev 是这一栏处置前的值：清单上那条待处置条目写「待处置」，判据现算那一档库里没有条目，
    留空——审计里空就是"此前没有登记过处置动作"，不拿"待处置"冒充一条不存在的记录。
    """
    item_id = _insert_item(cur, vm, origin, user, note, days, disposed=True)
    cur.execute("UPDATE vms SET asset_status = 'recycled' WHERE id = %s", (vm["id"],))
    _log_manual(cur, vm, "回收处置", prev, "已闭环：" + (note or ""), user)
    _log_manual(cur, vm, "资产状态", ASSET_STATUSES.get(vm["asset_status"]),
                ASSET_STATUSES["recycled"], user)
    log.info("recycle_disposed by=%s vm=%s(%s/%s) prev_status=%s origin=%s",
             user["username"], vm["name"], vm["node"], vm["vmid"],
             ASSET_STATUSES.get(vm["asset_status"], vm["asset_status"]), origin)
    return item_id


def _confirm_dispose(cur, vm_id: int, user: dict, note: str | None,
                     days: int | None) -> int:
    """一台机器走完整确认，单台与批量共用：有未关闭条目的置条目已闭环，判据现算的当场补一条。

    只有「待处置」能走到这里；已闭环、已取消、不在清单上的都在这拒绝。
    返回这条机器的条目 id（前端只用来判断成功，不拿它再查一次）。
    """
    vm = _get_vm(cur, vm_id, lock=True)
    if vm["asset_status"] == "in_use":
        raise HTTPException(status_code=409, detail="请先停用资产，再确认处置")
    item = _open_item(cur, vm_id)
    if item:
        if not item["vm_id"]:
            raise HTTPException(status_code=409,
                                detail="这条对应的台账记录已注销，无法再确认处置")
        cur.execute("UPDATE recycle_items SET dispose_state = 'disposed', "
                    "disposed_by = %s, disposed_at = NOW(), "
                    "dispose_note = COALESCE(%s, dispose_note) WHERE id = %s",
                    (user["id"], note, item["id"]))
        cur.execute("UPDATE vms SET asset_status = 'recycled' WHERE id = %s", (vm["id"],))
        _log_manual(cur, vm, "回收处置", "待处置", "已闭环：" + (note or ""), user)
        _log_manual(cur, vm, "资产状态", ASSET_STATUSES.get(vm["asset_status"]),
                    ASSET_STATUSES["recycled"], user)
        _advance_recycle_event(cur, item["id"], user, action="resolved", note="已确认回收处置：" + (note or ""))
        log.info("recycle_item_disposed by=%s item=%s vm=%s(%s/%s) prev_status=%s reason=%s",
                 user["username"], item["id"], vm["name"], vm["node"], vm["vmid"],
                 ASSET_STATUSES.get(vm["asset_status"], vm["asset_status"]), item["reason"])
        return item["id"]
    if vm["asset_status"] == "recycled":
        raise HTTPException(status_code=409, detail="这台已登记为已回收，不必再确认")
    origin = _derived_origin(cur, vm_id)
    if not origin:
        raise HTTPException(status_code=409, detail="这台不在回收清单上")
    return _dispose(cur, vm, user, note, origin, days, prev=None)


@router.post("/recycle/items", response_model=RecycleItem)
def mark_item(body: MarkIn, user: dict = Depends(current_user)):
    """人工标记待回收：只落一条待处置条目，台账那一栏不动。"""
    with session() as conn:
        with conn.cursor() as cur:
            if user.get("role") not in ("admin", "editor") and not _is_management(cur, user["id"]):
                raise HTTPException(status_code=403, detail="仅资产登记人或系统管理组成员可以申请回收")
            vm = _get_vm(cur, body.vm_id, lock=True)
            if vm["asset_status"] == "recycled":
                raise HTTPException(status_code=409, detail="这台已登记为已回收，不必再标记")
            if vm["asset_status"] == "in_use":
                raise HTTPException(status_code=409, detail="请先停用资产，再申请回收")
            if vm["missing_since"] is not None:
                raise HTTPException(status_code=409, detail="数据源中已无法找到该资产，无法申请回收")
            if _open_item(cur, vm["id"]):
                raise HTTPException(status_code=409, detail="这台已在回收清单里待处置")
            days = _deadline_days(cur)
            item_id = _insert_item(cur, vm, "manual", user, body.note, days, disposed=False)
            _log_manual(cur, vm, "回收处置", None, "已标记待回收：" + body.note, user)
            log.info("recycle_marked_pending by=%s vm=%s(%s/%s) deadline_days=%s",
                     user["username"], vm["name"], vm["node"], vm["vmid"],
                     days if days is not None else "not_configured")
            return _item_out(cur, item_id, _today(cur))


@router.post("/recycle/dispose", response_model=RecycleItem)
def dispose_derived(body: DisposeIn, user: dict = Depends(current_user)):
    """判据现算那一档（已到期）本来没有落库条目，确认已处置时当场补一条已闭环记录。"""
    if not body.note:
        raise HTTPException(status_code=422, detail="请填写处置说明")
    with session() as conn:
        with conn.cursor() as cur:
            _require_management(cur, user)
            _get_vm(cur, body.vm_id, lock=True)
            if _open_item(cur, body.vm_id):
                raise HTTPException(status_code=409,
                                    detail="这台已有待处置的条目，请在清单那一行确认")
            item_id = _confirm_dispose(cur, body.vm_id, user, body.note,
                                       _deadline_days(cur))
            return _item_out(cur, item_id, _today(cur))


@router.post("/recycle/extend", response_model=ExtendOut)
def extend_item(body: ExtendIn, user: dict = Depends(current_user)):
    """延期：改台账的到期日期，不是删一条清单记录。

    派生行没有落库条目，日期改到未来之后判据自然不成立，机器自动退出清单；
    人工标记的待处置条目在日期改到未来时取消退出——这是申请作废，不是处置完成，台账资产状态不动。
    """
    with session() as conn:
        with conn.cursor() as cur:
            _require_management(cur, user)
            vm = _get_vm(cur, body.vm_id)
            if vm["asset_status"] == "recycled":
                raise HTTPException(status_code=409, detail="这台已登记为已回收，不能再延期")
            today = _today(cur)
            old_str = _fmt_d(vm["expiry_date"])
            cur.execute("UPDATE vms SET expiry_date = %s WHERE id = %s",
                        (body.expiry_date, vm["id"]))
            # 新日期仍早于今天 = 还到期，留在清单；晚于今天才退出
            stays = body.expiry_date < today
            if not stays:
                item = _open_item(cur, vm["id"])
                if item and item["reason"] == "manual":
                    stays = True
                elif item:
                    cur.execute("UPDATE recycle_items SET dispose_state = 'cancelled' "
                                "WHERE id = %s", (item["id"],))
                    _log_manual(cur, vm, "回收处置", "待处置", "已取消", user)
            _log_manual(cur, vm, "到期日期", old_str, _fmt_d(body.expiry_date), user)
            log.info("recycle_deadline_extended by=%s vm=%s(%s/%s) from=%s to=%s left_list=%s",
                     user["username"], vm["name"], vm["node"], vm["vmid"],
                     old_str, body.expiry_date.isoformat(), not stays)
            return ExtendOut(ok=True, stays=stays, expiry_date=body.expiry_date.isoformat())


@router.patch("/recycle/items/{item_id}", response_model=RecycleItem)
def act_item(item_id: int, body: ActionIn, user: dict = Depends(current_user)):
    """待处置条目的两个出口：确认已处置（台账置已回收）、取消申请（台账不动）。"""
    if not body.note:
        raise HTTPException(status_code=422, detail="请填写处置说明或取消原因")
    with session() as conn:
        with conn.cursor() as cur:
            _require_management(cur, user)
            item = _get_item(cur, item_id)
            if item["vm_id"]:
                _get_vm(cur, item["vm_id"], lock=True)
            cur.execute("SELECT id,vm_id,reason,dispose_state FROM recycle_items WHERE id=%s FOR UPDATE", (item_id,))
            item = cur.fetchone()
            if not item:
                raise HTTPException(status_code=404, detail="回收条目不存在")
            if item["dispose_state"] != "pending":
                raise HTTPException(
                    status_code=409,
                    detail=f"这条已经是「{DISPOSE_LABEL[item['dispose_state']]}」，不能再操作")
            today = _today(cur)
            if body.action == "cancel":
                cur.execute("UPDATE recycle_items SET dispose_state = 'cancelled', "
                            "dispose_note = COALESCE(%s, dispose_note) WHERE id = %s",
                            (body.note, item_id))
                _advance_recycle_event(cur, item_id, user, action="closed", note="回收申请已取消：" + body.note)
                if item["vm_id"]:
                    _log_manual(cur, _get_vm(cur, item["vm_id"]), "回收处置",
                                "已标记待回收", "已取消：" + body.note, user)
                log.info("recycle_item_cancelled by=%s item=%s", user["username"], item_id)
                return _item_out(cur, item_id, today)

            if not item["vm_id"]:
                raise HTTPException(status_code=409,
                                    detail="这条对应的台账记录已注销，无法再确认处置")
            _confirm_dispose(cur, item["vm_id"], user, body.note, _deadline_days(cur))
            return _item_out(cur, item_id, today)


@router.post("/recycle/batch-dispose", response_model=BatchDisposeOut)
def batch_dispose(body: BatchDisposeIn, user: dict = Depends(current_user)):
    """批量确认已处置：逐台独立事务——一台失败只影响它自己，失败的不标记成已闭环。

    返回逐台结果，前端把失败的资产名字摊给用户看。操作人和时间由后端会话写，
    不信任前端传来的任何身份信息。
    """
    if not body.note:
        raise HTTPException(status_code=422, detail="请填写处置说明")
    with session() as conn:
        with conn.cursor() as cur:
            _require_management(cur, user)
    results: list[BatchItemResult] = []
    for vm_id in body.vm_ids:
        try:
            with session() as conn:
                with conn.cursor() as cur:
                    _confirm_dispose(cur, vm_id, user, body.note, _deadline_days(cur))
        except HTTPException as e:
            results.append(BatchItemResult(vm_id=vm_id, ok=False, error=e.detail))
        except Exception:  # noqa: BLE001 - 逐台独立，一台的库异常不该吞掉整批
            log.exception("recycle_batch_dispose_write_failed vm_id=%s", vm_id)
            results.append(BatchItemResult(vm_id=vm_id, ok=False, error="数据库写入失败"))
        else:
            results.append(BatchItemResult(vm_id=vm_id, ok=True))
    log.info("recycle_batch_disposed by=%s vm_count=%s ok=%s failed=%s", user["username"],
             len(body.vm_ids), sum(1 for r in results if r.ok),
             sum(1 for r in results if not r.ok))
    return BatchDisposeOut(
        total=len(body.vm_ids),
        succeeded=sum(1 for r in results if r.ok),
        failed=sum(1 for r in results if not r.ok),
        results=results,
    )
