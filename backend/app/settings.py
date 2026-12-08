"""
到期提醒：系统设置页「通知与告警」那一栏的真实出处（第八十四轮）。

**提醒一行都不落库**（用户 2026-11-17 定的两条：收件人是负责人、无主的发 admin；
读时现算 + 已读单独存）。理由不是省一次写：一条到期提醒说的只是"这台机器的到期日
进入了窗口"，那是（到期日, 今天, 窗口天数）的派生值。把它 INSERT 进 `notifications`
就凭空多出第二份真值——窗口改小、机器续期、台账注销之后，那行旧记录还挂在收件箱里
讲一件已经不是事实的事，而库里再没有任何东西能把它纠正过来。所以名单每次现算，
只有"谁读过哪一次到期"留在 `reminder_reads`：那一件是既成事实，必须留。

判据复用 `app/recycle.py` 里的那几段字符串（无主 / 已回收 / 数据源读不到），这里一个字都不重述。
两条通道是同一条线上的前后两站——提醒催的是"续期还是回收"，回收清单记的是"已经进了处置"，
判据分叉就会出现"提醒还在催、清单说这台早闭环了"。

窗口是半开区间 `[今天, 今天+天数)`：到期日就是今天的那一台在这里提醒，已经过去的不再提——
那一档归回收清单。两条通道各管一段，不重叠也不漏。

`system_settings` 是这一页唯一的配置存放处，**页面能填的每一栏对应一个键，键也只在页面有那一栏**
（第八十九轮按这条把两边对齐了一遍：页面没有栏位的 `recycle.deadline_days` 删掉了，页面有开关而
库里没有的 `notify.station.enabled` 补上了）。各键的读者：

| 页面上的栏位 | 键 | 读者 |
| --- | --- | --- |
| 到期提醒提前天数 | `recycle.remind_days_before` | 本文件的窗口 SQL |
| 平台站内用户级通知 | `notify.station.enabled` | 本文件：关掉就不画站内名单 |
| 邮件告警（SMTP）开关 + SMTP 四栏 | `notify.email.*` 五条 | `app/mail.py` 的发送入口 |
| 采集与探测三栏 | `sync.pve_interval_minutes`、`liveness.probe_interval_sec`、`liveness.connect_timeout_sec` | `app/jobs.py`（键、值域与读者都在那儿） |

**页面上摆的每一栏都必须有一个真读者**——一个不会生效的数让运维去改，比不摆更坏。
旧的 `scheduled_jobs` + cron 表达式那一套（第八十三、八十四轮）已由这一版替掉，表结构原地保留。

「采集与探测」顶上那张**运行概况**与下面的**调度时序**不读配置，读的是两件既成事实：
`scheduler_state`（排程进程的心跳，一只独立 job 每 60 秒写一次）与 `job_runs`（每一轮的流水）。
`GET /settings/schedule` 把"进程活着"与"每一栏按不按时在发"合起来算成那颗灯——只判活着没有意义，
周期读不出、或起算点被一行僵尸流水顶歪的时候，进程都活得好好的而真实机器一个包也收不到。
判据与容差都在 `app/jobs.py`，与排程进程发牌用的是同一只函数。
"""
from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator

from . import jobs, oplog
from .config import settings as cfg
from .db import session
from .deps import current_user, editor_user
from .logger import get_logger
from .recycle import _NOT_RECYCLED, _OWNERLESS, _SEEN

log = get_logger("settings")

router = APIRouter(tags=["系统设置"])

REMIND_KEY = "recycle.remind_days_before"
REMIND_DESC = "到期前提醒天数"
# 站内那一枚开关：管的是"提醒要不要出现在平台通知中心里"。发不发邮件由
# `notify.email.enabled` 独立决定，两枚开关互不越权（页面上也是两行，各画各的状态）。
# 库里没有这一行时按**开着**算：站内是提醒的默认落处，静悄悄关掉会让人以为提醒丢了。
STATION_KEY = "notify.station.enabled"
STATION_DESC = "站内用户级通知开关"
# 上限 365：比这更长的窗口里大半机器早就处置过了，提醒只会被淹掉。
# 下限 1：0 天等于"到期之后才说"，那已经是回收清单的事。
DAYS_MIN, DAYS_MAX = 1, 365

_WINDOW = "(v.expiry_date IS NOT NULL AND v.expiry_date >= CURDATE() " \
          "AND v.expiry_date < CURDATE() + INTERVAL %s DAY)"

# `r.user_id IS NULL` 是反连接：只把**我还没读过**的那些摊出来。读过的不落库、也不出现在
# 任何计数里——计数要说的是"现在还有几台要人管"，把已读的算进去就是一个永不下降的数。
# 那一句现在做成了可选的一段（`_UNREAD`）：通知中心要把读过的也画出来（卡片得显示成已读的样子），
# 而它数的还是同一批机器。写死在 `_SELECT` 里的话，那一页就得自己再拼一遍 WHERE，
# 两处各拼各的迟早拼出两种口径。
_SELECT = (
    "SELECT v.id AS vm_id, v.name AS name, v.node AS node, v.vmid AS vmid, v.ip AS ip, "
    "v.asset_status AS asset_status, v.expiry_date AS expiry_date, "
    "DATEDIFF(v.expiry_date, CURDATE()) AS days_left, "
    "COALESCE(v.owner_user_id, %s) AS recipient, "
    "u.display_name AS recipient_name, "
    + _OWNERLESS + " AS ownerless, r.read_at AS read_at "
    "FROM vms v "
    "LEFT JOIN users u ON u.id = COALESCE(v.owner_user_id, %s) "
    "LEFT JOIN reminder_reads r ON r.vm_id = v.id AND r.expiry_date = v.expiry_date "
    "                             AND r.user_id = %s "
    "WHERE " + _SEEN + " AND " + _NOT_RECYCLED + " AND " + _WINDOW
)
_UNREAD = " AND r.user_id IS NULL "
_ORDER = " ORDER BY v.expiry_date, v.name"


class ReminderItem(BaseModel):
    vm_id: int
    name: str
    node: str | None
    vmid: int | None
    ip: str | None
    asset_status: str | None
    expiry_date: str | None
    days_left: int | None
    recipient: int | None
    recipient_name: str | None      # 无主那几条读的是 admin 的显示名；账号读不到才是 None
    ownerless: bool
    mine: bool                      # 发给我的那一部分才给「标记已读」，别人的收件箱不代点


class RemindersOut(BaseModel):
    days_before: int | None         # 库里那份；这一栏没了或读不成整数就 None，页面要求重填
    days_updated_by: str | None
    days_updated_at: datetime | None  # 库里那一列是 DATETIME，交给 Pydantic 格式化，预格式化字符串会 500
    station_enabled: bool           # 站内那一枚开关此刻库里的值；关掉时下面的名单与计数都是空的
    total: int                      # 窗内还没读的台数
    owned: int
    ownerless: int
    mine: int
    items: list[ReminderItem]


class RemindersIn(BaseModel):
    days_before: int
    # 页面上两枚开关各归各的接口：这一只只管站内那枚，邮件那枚在 `PUT /settings/email`。
    station_enabled: bool

    @field_validator("days_before")
    @classmethod
    def _range(cls, v: int) -> int:
        if v < DAYS_MIN or v > DAYS_MAX:
            raise ValueError(f"到期提醒提前天数要在 {DAYS_MIN}~{DAYS_MAX} 之间")
        return v


class ReadIn(BaseModel):
    vm_id: int
    expiry_date: str

    @field_validator("expiry_date")
    @classmethod
    def _iso(cls, v: str) -> str:
        try:
            date.fromisoformat(v)
        except ValueError:
            raise ValueError("到期日请写成 2026-12-04")
        return v


def snapshot(cur) -> dict[str, dict]:
    """整张 `system_settings` 一次端回来（现场十来行，键 → 那一行）。

    为什么要有这一只：这一台库**一条最短往返就要 33ms**（实测 `SELECT 1` 三次 30.1/32.8/36.6ms），
    而一页通知为凑齐判据得逐键各问六七次——白扔两百多毫秒。整张表一次读回来，后面几只
    取值函数从这份快照里拿，往返从 N 次降到一次。

    **它不是第二份真值**：快照里只有库里的行，取值、值域、缺行怎么算，仍然走
    `_remind_days` / `_station_enabled` / `mail.read_config` 那几只原函数（见 `setting_value`）。
    """
    cur.execute("SELECT setting_key, value_json, updated_by, updated_at FROM system_settings")
    return {r["setting_key"]: r for r in cur.fetchall()}


def setting_value(cur, key: str, vals: dict | None = None):
    """一栏存的那段 JSON 文本；那一行没有就是 None。

    `vals` 是 `snapshot` 端回来的那一份，给了就不再发查询——两条路取的是同一只列，
    解析留在各家的读函数里，这里不判值域。"""
    if vals is not None:
        row = vals.get(key)
    else:
        cur.execute("SELECT value_json FROM system_settings WHERE setting_key = %s", (key,))
        row = cur.fetchone()
    return None if row is None else row["value_json"]


def _remind_days(cur, vals: dict | None = None) -> int | None:
    """与回收清单那侧同一条读法：读不出就返回 None，代码里不写第二份默认值。"""
    raw = setting_value(cur, REMIND_KEY, vals)
    if raw is None:
        return None
    try:
        days = int(str(raw).strip().strip('"'))
    except (TypeError, ValueError):
        return None
    return days if DAYS_MIN <= days <= DAYS_MAX else None


def _station_enabled(cur, vals: dict | None = None) -> bool:
    """站内开关此刻库里的值。读不出（那一行没了、或存的不是 true/false）按开着算，见 `STATION_KEY` 上那段。"""
    raw = setting_value(cur, STATION_KEY, vals)
    if raw is None:
        return True
    return str(raw).strip().strip('"').lower() != "false"


def _admin_id(cur) -> int | None:
    """无主资产的收件人。账号名由 .env 的 ADMIN_USER 定（初始化时钉死的那一个）。

    读不到就是 None：那几条无主提醒就没有收件人，`recipient` 落成 NULL、页面画「无」，
    而不是把它们硬塞给某个恰好叫别的名的人，也不因此把整条接口打挂。
    """
    cur.execute("SELECT id FROM users WHERE username = %s AND status <> 0 LIMIT 1",
                (cfg.admin_user,))
    row = cur.fetchone()
    return row["id"] if row else None


# 「调用方没给 admin_id」的哨兵：`None` 本身是一个合法值（库里真读不到那个账号），不能拿它当缺省。
_NO_ADMIN = object()


def _window_rows(cur, me: int, days: int | None, include_read: bool = False,
                 admin_id=_NO_ADMIN) -> list[dict]:
    """窗内的每一行。`include_read` 给通知中心用（读过的也要画出来，只是画成已读）。

    计数就在这份清单上数，不另发一条 COUNT——否则"页面写着 3 台、列表画 2 行"这种两张皮
    迟早出现。两类读法走的是同一条 SQL，只差 `_UNREAD` 那一句。

    `admin_id` 是给通知中心留的口子：那一页在请求开头已经端过一次 `users`，再让这一句
    自己查一遍就是白多一趟往返（32 ms 一趟）。不传才现查——系统设置页仍是自己算自己的，
    不依赖调用方记得传什么。
    """
    if days is None:
        return []
    if admin_id is _NO_ADMIN:
        admin_id = _admin_id(cur)
    cur.execute(_SELECT + ("" if include_read else _UNREAD) + _ORDER,
                (admin_id, admin_id, me, days))
    return cur.fetchall()


def _item(r: dict, me: int) -> ReminderItem:
    return ReminderItem(
        vm_id=r["vm_id"], name=r["name"], node=r["node"], vmid=r["vmid"],
        ip=r["ip"] or None, asset_status=r["asset_status"],
        expiry_date=_fmt_d(r["expiry_date"]), days_left=r["days_left"],
        recipient=r["recipient"], recipient_name=r["recipient_name"],
        ownerless=bool(r["ownerless"]),
        mine=r["recipient"] is not None and r["recipient"] == me,
    )


def _fmt_d(d) -> str | None:
    # DATE 列读回来是 date 对象，没有时间分量，格式化是安全的（DATETIME 不行，见接口契约）
    return d.strftime("%Y-%m-%d") if d else None


def _payload(cur, me: int) -> RemindersOut:
    vals = snapshot(cur)
    days = _remind_days(cur, vals)
    station = _station_enabled(cur, vals)
    # 开关关掉时名单不画，但 `days_before` 照旧返回：那一栏是配置值，页面得让运维看得见、
    # 改得动，不然关掉开关就等于把窗口天数变成只有查库才能看到的隐藏配置。
    rows = _window_rows(cur, me, days) if station else []
    meta = vals.get(REMIND_KEY)
    items = [_item(r, me) for r in rows]
    return RemindersOut(
        days_before=days,
        days_updated_by=(meta or {}).get("updated_by"),
        days_updated_at=(meta or {}).get("updated_at"),
        station_enabled=station,
        total=len(items),
        owned=sum(1 for r in rows if not r["ownerless"]),
        ownerless=sum(1 for r in rows if r["ownerless"]),
        mine=sum(1 for it in items if it.mine),
        items=items,
    )


@router.get("/settings/reminders", response_model=RemindersOut)
def read_reminders(user: dict = Depends(current_user)):
    """今天算出来的到期提醒：窗口、计数、名单。

    `days_before` 为 None 时名单是空的——但那**不是**"窗内没有机器"，是那一栏没配或存了
    读不出的值。页面按未配置要求重填，不画一句"没有需要提醒的机器"冒充查过的结果。
    """
    with session() as conn:
        with conn.cursor() as cur:
            return _payload(cur, user["id"])


# ------------------------------------------------------------------ 设置的留痕
#
# 页面上每一栏保存的都是 `system_settings` 里的一行：**改了一栏记一行，没改的不记**。
# 这与 `jobs.put_settings` 的语义是同一只判据——同值重写时 MySQL 连 `updated_at` 都不动，
# 留痕若跟着请求体刷，一次"点了保存但什么都没改"就会在审计里凭空多出三条变更。
#
# `object_ref` 存键名（机器认得的那一个），`object_label` 与 `field` 存中文栏名：
# 对一栏配置来说，"改的是什么东西"与"改了它的哪一笔"本来就是同一件事，不必为凑格式再造一个名字。

def _log_setting(cur, user, key: str, label: str, old, new) -> None:
    oplog.insert(cur, event_type="platform_op", object_type="setting", action="update",
                 field=label, old=oplog.value_text(old), new=oplog.value_text(new),
                 user=user, ref=key, label=label)


@router.put("/settings/reminders", response_model=RemindersOut)
def put_reminders(req: RemindersIn, user: dict = Depends(editor_user)):
    """改窗口天数与站内开关。**改的是判据，不是显示**：这一串数字一存，名单当场按新的区间重算；
    开关一关，通知中心那一栏当场空掉（`GET /settings/reminders` 与「标记已读」用的是同一份判据）。

    两栏各 UPSERT 自己的 key，整批一起提交：要么两条都落，要么整次回滚——留下"天数改了、
    开关还是旧的"那种半截配置，比保存失败更坏。留痕也在同一个事务、同一个批次号里：
    一次保存改两栏，页面上读成一次操作。
    """
    with session() as conn:
        with conn.cursor() as cur:
            before = snapshot(cur)
            old_days, old_station = _remind_days(cur, before), _station_enabled(cur, before)
            for key, value, desc in ((REMIND_KEY, str(req.days_before), REMIND_DESC),
                                     (STATION_KEY, "true" if req.station_enabled else "false",
                                      STATION_DESC)):
                cur.execute(
                    "INSERT INTO system_settings (setting_key, value_json, description, updated_by) "
                    "VALUES (%s, CAST(%s AS JSON), %s, %s) "
                    "ON DUPLICATE KEY UPDATE value_json = VALUES(value_json), "
                    "updated_by = VALUES(updated_by)",
                    (key, value, desc, user["username"]))
            if old_days != req.days_before:
                _log_setting(cur, user, REMIND_KEY, REMIND_DESC, old_days, req.days_before)
            if old_station != req.station_enabled:
                _log_setting(cur, user, STATION_KEY, STATION_DESC,
                             old_station, req.station_enabled)
            payload = _payload(cur, user["id"])
        conn.commit()
    log.info("expiry_reminder_config_saved by=%s days_before=%s station_enabled=%s",
             user["username"], req.days_before, req.station_enabled)
    return payload


# 到期提醒这一档在审计时间线上的栏目名。通知中心按同一把键读回这一行，所以那三个字
# 只能有一份——`notify.KIND_LABEL["due"]` 与本常量逐字相同，由 notify 那边 import 本常量。
KIND_LABEL_DUE = "到期提醒"


def mark_reminder_read(cur, user: dict, vm_id: int, expiry_date: str) -> None:
    """把一条到期提醒按掉：**验人 → 落 `reminder_reads` → 留一行审计**，全在调用方那只 `cur` 上。

    这一句搬到模块函数而不是留在路由里，是因为按掉一条到期提醒现在有两只入口：系统设置页
    那一栏与通知中心那张卡片。它们是同一件事的两个把手，必须动同一张表、留同一种痕——
    各写一遍就会出现"设置页里已读、通知中心还红着"。

    键里带到期日是故意的——机器续期之后到期日换了，旧的已读不许压住新的提醒，
    否则一次误点就让这台机器从此不再提醒，直到有人去查库。
    重复点同一行是幂等的（主键冲突就当读过，不报错也不改时刻）。
    点之前先验这一条确实发给这个人：不然任何登录着的人都能凭一个 vm_id 替别人把提醒按掉，
    而页面上那颗按钮压根不会出现在别人的行上——这一道闸门挡的是直接打接口的那一只手。

    第九十四轮起这一按也进审计：它是"一个人处理掉了一条合规提醒"，正是时间线要说的那种事。
    走 `insert()` 与那次 upsert 同事务（`reminder_reads` 写了、审计没写就不该提交）。
    """
    # 快照那六栏在这条 SELECT 里一次读齐（`oplog.vm_of` 认的就是这套列名）：
    # 机器日后改名、注销、换了负责人，这一行仍然说得出当时动的是哪一台
    cur.execute("SELECT v.id, v.name, v.node, v.vmid, v.source_host_id, v.ip, "
                "COALESCE(v.owner_user_id, %s) AS recipient, v.expiry_date AS expiry "
                "FROM vms v WHERE v.id = %s AND " + _SEEN + " AND " + _NOT_RECYCLED,
                (_admin_id(cur), vm_id))
    row = cur.fetchone()
    if not row or row["recipient"] != user["id"] or _fmt_d(row["expiry"]) != expiry_date:
        raise HTTPException(status_code=404, detail="这一条不在你的到期提醒名单里")
    # 撞主键 = 这一条早就读过了（UPSERT 赋回原值，MySQL 报"零行受影响"）。
    # 第九十九轮起审计行跟着这个返回值走：设置页那一路没有"未读才点"的前置，
    # 上一版每多点一次就往时间线塞一行"已读"，而 `reminder_reads` 始终只有一行。
    fresh = cur.execute(
        "INSERT INTO reminder_reads (user_id, vm_id, expiry_date) "
        "VALUES (%s, %s, %s) "
        "ON DUPLICATE KEY UPDATE read_at = reminder_reads.read_at",
        (user["id"], vm_id, expiry_date))
    if not fresh:
        return
    # 到期日写进 `detail`：这一行说的是"读过哪一次到期"，续期之后那一次是另一件事，
    # 与 `reminder_reads` 主键里带上到期日同一套道理（少了它，时间线上两条同名机器
    # 的已读就分不开）
    oplog.insert(cur, event_type="platform_op", object_type="vm",
                 action="mark_read", field=KIND_LABEL_DUE, new="已读",
                 user=user, vm=oplog.vm_of(row),
                 detail={"到期": expiry_date})


@router.post("/settings/reminders/read", response_model=RemindersOut)
def mark_read(req: ReadIn, user: dict = Depends(current_user)):
    """标一条已读：只记"这个人读过这一台机器的这一次到期"。判据、落库、留痕全在
    `mark_reminder_read` 那一句里，通知中心点的是同一只函数。"""
    with session() as conn:
        with conn.cursor() as cur:
            mark_reminder_read(cur, user, req.vm_id, req.expiry_date)
            payload = _payload(cur, user["id"])
        conn.commit()
    log.info("expiry_reminder_marked_read by=%s vm=%s expiry=%s",
             user["username"], req.vm_id, req.expiry_date)
    return payload


# ------------------------------------------------------------------ 采集与探测那三栏
#
# 这一栏在第八十四轮曾整块删掉（那一版认为"没有读者的数不该摆"）。第八十五轮他把它要回来了，
# 并指定要**做成真实的**——所以这里存的三个数各有下游：`pve_sync_minutes` 与
# `probe_interval_seconds` 是排程进程两轮之间的间隔（`app/scheduler.py` 每 20 秒重读一次，
# 存下去下一轮就按新的间隔到点），`probe_timeout_seconds` 是一轮认证真拿去当预算的那几秒
# （`liveness._probe_round` → `jobs.probe_timeout_sec`）。键、值域、读者三样都在 `jobs.py`。

PROBE_KEYS = {
    "pve_sync_minutes": jobs.SYNC_MIN_KEY,
    "probe_interval_seconds": jobs.PROBE_SEC_KEY,
    "probe_timeout_seconds": jobs.TIMEOUT_SEC_KEY,
}


class ProbeSettingsOut(BaseModel):
    # 三栏各是一个 int，或者 None——None 只在"那一行没配过 / 存了值域外的数"时出现，
    # 页面据此要求重填，不拿代码里的常量冒充库里的值（接口与探测用的是同一只 `int_settings`）
    pve_sync_minutes: int | None
    probe_interval_seconds: int | None
    probe_timeout_seconds: int | None
    limits: dict[str, list[int]]      # 值域由这里下发，页面不维护第二份清单
    updated_by: str | None
    updated_at: datetime | None       # DATETIME 交给 Pydantic 格式化，预格式化字符串会 500


class ProbeSettingsIn(BaseModel):
    pve_sync_minutes: int
    probe_interval_seconds: int
    probe_timeout_seconds: int

    @field_validator("pve_sync_minutes")
    @classmethod
    def _sync(cls, v: int) -> int:
        return _probe_range("pve_sync_minutes", v)

    @field_validator("probe_interval_seconds")
    @classmethod
    def _interval(cls, v: int) -> int:
        return _probe_range("probe_interval_seconds", v)

    @field_validator("probe_timeout_seconds")
    @classmethod
    def _timeout(cls, v: int) -> int:
        return _probe_range("probe_timeout_seconds", v)


def _probe_range(field: str, v: int) -> int:
    lo, hi = jobs.LIMITS[PROBE_KEYS[field]]
    if lo <= v <= hi:
        return v
    # 一句说清是哪一栏、要几到几：报错不复述输入，也不给一句"参数不合法"
    raise ValueError(f"{jobs.SETTING_LABEL[PROBE_KEYS[field]]}要在 {lo}~{hi} 之间")


def _probe_payload(cur) -> ProbeSettingsOut:
    got = jobs.int_settings(cur)
    stamp_by, stamp_at = jobs.settings_stamp(cur)
    return ProbeSettingsOut(
        pve_sync_minutes=got[jobs.SYNC_MIN_KEY],
        probe_interval_seconds=got[jobs.PROBE_SEC_KEY],
        probe_timeout_seconds=got[jobs.TIMEOUT_SEC_KEY],
        limits={f: list(jobs.LIMITS[k]) for f, k in PROBE_KEYS.items()},
        updated_by=stamp_by, updated_at=stamp_at,
    )


@router.get("/settings/probe", response_model=ProbeSettingsOut)
def read_probe_settings(user: dict = Depends(current_user)):
    """「采集与探测」那三栏此刻库里的值，连同值域。没配过的那一栏给 None。"""
    with session() as conn:
        with conn.cursor() as cur:
            return _probe_payload(cur)


@router.put("/settings/probe", response_model=ProbeSettingsOut)
def put_probe_settings(req: ProbeSettingsIn, user: dict = Depends(editor_user)):
    """存这三个数。三栏一起写：保存要么全成，要么整次回滚——留下"周期改了、超时还是旧的"
    那种半截配置，比保存失败更坏。

    存下去**当场生效**：排程进程每一 tick 重读这几个键（`app/scheduler.py`），探测那一轮的
    超时也是每轮开头现取（`jobs.probe_timeout_sec`），都不需要重启。

    留痕逐栏比对：三栏一起来，但只有真换了值的那一栏进审计——批次号是这一只请求的，
    所以"一次保存改两个数"在页面上仍是一次操作、两条变更。
    """
    with session() as conn:
        with conn.cursor() as cur:
            values = {PROBE_KEYS[f]: getattr(req, f) for f in PROBE_KEYS}
            before = jobs.int_settings(cur)
            # 未改动的周期不写库：换一个操作者保存时，更新 updated_by 也会触发
            # updated_at，导致另一条任务被错误标为周期调整并重新计算起算点。
            changed = {key: value for key, value in values.items() if before[key] != value}
            jobs.put_settings(cur, changed, user["username"])
            for key, value in values.items():
                if before[key] != value:
                    _log_setting(cur, user, key, jobs.SETTING_LABEL[key], before[key], value)
            payload = _probe_payload(cur)
        conn.commit()
    log.info("sync_probe_config_saved by=%s sync_minutes=%s probe_interval_sec=%s timeout_sec=%s",
             user["username"], req.pve_sync_minutes, req.probe_interval_seconds,
             req.probe_timeout_seconds)
    return payload


# ------------------------------------------------------------------ 运行概况：那颗「运行正常」的真数
#
# 用户 2026-11-20 定的口径：「运行正常」要证明的是**排程进程活着、而且按点在拉起任务**，
# 不是任务跑得成不成功（那是 `job_runs` 与审计那一档的事）。只判活着的绿灯没有意义——
# `noval`（周期那一栏读不出）与"起算点被一行僵尸流水顶歪"这两种情况，进程都活得好好的、
# 心跳照跳，而真实机器一个包都收不到。所以这里把两半合起来判，判据全在 `app/jobs.py`：
#
#   · 活着 = `scheduler_state.last_heartbeat_at` 距今 ≤ `jobs.HEARTBEAT_STALE_SEC`。
#     心跳由一只**独立**的 job 写（`__heartbeat__`），一轮任务同步跑三分半钟不会让它停跳——
#     判到点那一只在那期间被 `max_instances=1` 跳过，这是刻意的分工，不是巧合；
#   · 按时 = `jobs.schedule_gap(...).on_time`，与排程进程决定"发不发"用的是**同一次计算**。
#     容差 `jobs.DUE_GRACE_SEC` 存在是因为实际间隔天生比周期长一点（判到点每 20 秒一次，
#     600 秒的周期实测跑成 615s/619s），不容这一段就会在每一轮的收尾前被叫成迟发。
#
# 空流水时的起算基准也统一到了这里：`scheduler_state.started_at`（库里 `NOW()` 落的），
# 以前那一档用的是排程进程自己的 `time.monotonic()`，页面读不到、也不在任何表里。

class RunOut(BaseModel):
    """一轮真跑过的流水。**`skipped` 不在清单里**：那一轮一个包都没发出去，画在时间轴上
    会是一格"跑过了"的假象；它仍然在 `job_runs` 里，审计页查得到。"""
    id: int
    started_at: datetime
    finished_at: datetime | None
    duration_ms: int | None
    status: str                    # running / ok / failed
    rows_written: int | None
    error: str | None


class JobHealthOut(BaseModel):
    job_key: str
    label: str | None              # 中文只写一处（jobs.JOB_LABEL），页面不抄第二份
    period: int | None             # 这一栏此刻库里的周期；None = 那一行没了或存了值域外的数
    unit_sec: int                  # 上面的 period 乘它才是秒
    last_started_at: datetime | None   # 上一轮真起跑（排除没发出去的 skipped）
    changed_at: datetime | None        # 这一栏周期最后一次被改的时刻 = 「调度计划何时变化」那枚标记
    base_at: datetime | None           # 起算点：上面两个里较新的那一个
    waited_sec: int | None             # 距起算点已经过了多久（MySQL 算的）
    next_due_at: datetime | None       # 下一次应当起跑；页面那句"首次将在 HH:MM"就是它
    on_time: bool                  # 还没到"该发而没发"的地步
    reason: str | None             # 不按时/判不出时那一句中文，页面直接贴出来
    runs: list[RunOut] = []        # 回看窗口里的真实流水，「调度时序」画的就是它


class ScheduleStatsOut(BaseModel):
    tasks: int                     # 登记的周期栏有几格（数 jobs.PERIODIC，不数流水里出现过的 key）
    today_runs: int                # 今天真发出去的轮次（排除 skipped）
    today_failures: int            # 今天的失败数——含启动自愈补上的那些行，那是真的


class InFlightOut(BaseModel):
    job_key: str
    label: str | None
    started_at: datetime


class ScheduleOut(BaseModel):
    healthy: bool                  # alive AND 每一栏都按时
    alive: bool                    # 心跳新鲜
    last_heartbeat_at: datetime | None
    heartbeat_age_sec: int | None  # 库里 TIMESTAMPDIFF 算出来的"多久没跳"
    heartbeat_stale_sec: int       # 阈值随响应下发，页面不维护第二份
    heartbeat_seconds: int
    tick_seconds: int
    grace_sec: int                 # 按时判据里的容差，同上：只有一份
    hours: int                     # 下面每一栏的 runs 回看了多久
    scheduler_pid: int | None
    scheduler_hostname: str | None
    scheduler_started_at: datetime | None
    reason: str | None             # 不健康时那一句，说清是哪一半挂了
    in_flight: list[InFlightOut]   # 此刻正在跑的轮次（时间轴上那颗"执行中"的真数）
    jobs: list[JobHealthOut]
    stats: ScheduleStatsOut


# 「调度时序」那三档窗口。写在这里而不是让页面传任意小时数：窗口只有那三颗按钮，
# 而每一档最多带回多少行是可算的（最短周期 60 秒 → 24 档最多 1440 行/栏），不必再加一道截断。
HOURS = (1, 6, 24)


def _job_runs(cur, job_key: str, hours: int) -> list[RunOut]:
    cur.execute(
        "SELECT id, started_at, finished_at, duration_ms, status, rows_written, error "
        "FROM job_runs WHERE job_key = %s AND status <> 'skipped' "
        "  AND started_at >= NOW() - INTERVAL %s HOUR ORDER BY started_at", (job_key, hours))
    return [RunOut(**r) for r in cur.fetchall()]


def _job_health(cur, job_key: str, period_key: str, unit_sec: int,
                fallback_at, hours: int) -> JobHealthOut:
    gap = jobs.schedule_gap(cur, job_key, period_key, unit_sec, fallback_at)
    runs = _job_runs(cur, job_key, hours)
    if gap is None:
        # 周期读不出：这一栏现在压根没有"按时"可言，进程正拿着一个界面上没有的数不发包
        return JobHealthOut(
            job_key=job_key, label=jobs.JOB_LABEL.get(job_key), period=None, unit_sec=unit_sec,
            last_started_at=None, changed_at=jobs.period_stamp(cur, period_key),
            base_at=None, waited_sec=None, next_due_at=None, on_time=False, runs=runs,
            reason="这一栏的周期在系统设置里没有可用的值，排程进程不会按猜测的周期发包")
    return JobHealthOut(
        job_key=job_key, label=jobs.JOB_LABEL.get(job_key), period=gap.period,
        unit_sec=gap.unit_sec, last_started_at=gap.last_start, changed_at=gap.changed_at,
        base_at=gap.base_at, waited_sec=gap.waited, next_due_at=gap.due_at,
        on_time=gap.on_time, runs=runs,
        reason=(None if gap.on_time else
                f"距上一轮起跑已经 {gap.waited} 秒，超过周期 {gap.span_sec} 秒加容差 "
                f"{jobs.DUE_GRACE_SEC} 秒，排程进程没有按时发出这一轮"))


@router.get("/settings/schedule", response_model=ScheduleOut)
def read_schedule(hours: int = 24, user: dict = Depends(current_user)):
    """「运行概况」与那颗「运行正常」的真数：进程活着吗 + 每一栏按不按时在发 + 窗口里的流水。

    只读，一个包都不发、一行都不写。判据与排程进程共用 `jobs.schedule_gap`，所以页面说"按时"
    的那一刻，那边确实还没到该发而没发的地步。
    """
    if hours not in HOURS:
        raise HTTPException(status_code=422, detail=f"时间窗口只有 {'、'.join(map(str, HOURS))} 小时三档")
    with session() as conn:
        with conn.cursor() as cur:
            state = jobs.state(cur)
            fallback = state["started_at"] if state else None
            rows = [_job_health(cur, k, pk, u, fallback, hours) for k, pk, u in jobs.PERIODIC]

            cur.execute("SELECT job_key, started_at FROM job_runs "
                        "WHERE status = 'running' ORDER BY started_at DESC")
            flight = [{"job_key": r["job_key"], "label": jobs.JOB_LABEL.get(r["job_key"]),
                       "started_at": r["started_at"]} for r in cur.fetchall()]

            # 今日两笔计数与到点判据同一个 status 口径（都不算 skipped），免得三处各数各的
            cur.execute("SELECT COUNT(*) AS n FROM job_runs "
                        "WHERE started_at >= CURDATE() AND status <> 'skipped'")
            today = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) AS n FROM job_runs "
                        "WHERE started_at >= CURDATE() AND status = 'failed'")
            failed = cur.fetchone()["n"]

    age = state["age_sec"] if state else None
    alive = bool(state) and age is not None and age <= jobs.HEARTBEAT_STALE_SEC
    on_time = all(r.on_time for r in rows)
    if not alive:
        reason = ("库里没有排程进程的心跳记录，这个进程没在跑" if not state
                  else f"排程进程已经 {age} 秒没有心跳（超过 {jobs.HEARTBEAT_STALE_SEC} 秒）")
    elif not on_time:
        # 哪一栏迟了就说哪一栏；两栏都迟就都列出来，别只报第一个
        reason = "；".join(r.reason for r in rows if not r.on_time)
    else:
        reason = None
    return ScheduleOut(
        healthy=alive and on_time, alive=alive,
        last_heartbeat_at=state["last_heartbeat_at"] if state else None,
        heartbeat_age_sec=age, heartbeat_stale_sec=jobs.HEARTBEAT_STALE_SEC,
        heartbeat_seconds=jobs.HEARTBEAT_SECONDS, tick_seconds=jobs.TICK_SECONDS,
        grace_sec=jobs.DUE_GRACE_SEC, hours=hours,
        scheduler_pid=state["pid"] if state else None,
        scheduler_hostname=state["hostname"] if state else None,
        scheduler_started_at=state["started_at"] if state else None,
        reason=reason,
        in_flight=[InFlightOut(**f) for f in flight],
        jobs=rows,
        stats=ScheduleStatsOut(tasks=len(jobs.PERIODIC), today_runs=today, today_failures=failed),
    )


