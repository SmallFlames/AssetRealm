"""
通知中心：一页收件箱，四类事——**告警 / 到期提醒 / 回收提醒 / 待办**。

**四类通知一行都不落库**。理由与到期提醒那一条（`app/settings.py` 顶上那段）完全相同，
只是这里对四类都成立：每一类说的都只是"某个判据此刻成立"——这台机器现在失联、这台机器
进了到期窗口、这一单还挂着待处置、台账上有 N 台没补齐。把它们 INSERT 进一张收件箱表就
凭空多出四份真值：机器修好了、续期了、处置完了、补齐了，那一行还躺在收件箱里讲一件已经
不是事实的事，而库里再没有任何东西能把它纠正过来。所以名单每次现算，判据全部引各模块的
唯一出处：`liveness.liveness_of` + `OFFLINE_KEYS`、`settings._window_rows`、`recycle` 里
那六段 WHERE、`ledger._missing_items`、`scan.risk_counts`。本页一个字都不重述。

**只有"谁看过哪一条"是既成事实**，它落在 0049 的 `notification_reads`：
一行 = (这个人, 哪一类, 哪一次)，`note_key` 是**发生签名**——"<对象>:<让它成为新事实的那一天>"。
签名里带日期是有意的，与 `reminder_reads` 主键带 `expiry_date` 同一套道理：今天按掉一条
"这台机器失联"，明天它还失联着，那是**新的一天里那条没做完的事**；一条永久有效的已读会把
这台机器从此静音，而静音的东西没人会去查库找。反过来，待处置那一单不需要日期——一单就是
一单，机器补好了这一单要么闭环要么消失，签名跟着变即可。
**到期那一类的已读不在这张表里**：它已经在 `reminder_reads` 有了一行，系统设置页与这一页
点的是同一件事，动的是同一张表；这里再记一份就是两个真值，两边迟早打脸。

**收件人是账号，不是角色**（用户 2026-11-17 定的那两条，与到期提醒同一条口径）：有负责人的
发负责人，无主的发 `.env` 里那个 `ADMIN_USER`。所以一个人打开这一页看到的是**发给他自己的**
那些事，`counts` 也按这个人数数。两条聚合待办（台账没补齐、地址风险）压根没有"负责人"可指，
恒发管理员。

**页面上那一摞是"当下成立的事实"，不是历史流水**：机器修好了、单处置完了，卡片就消失了，
不留一行"曾经告警过"。要历史去审计时间线（第九十二到九十四轮那条链路），这一页只管
"现在还有什么没处理"。

**邮件那一栏这一轮是关着的**：`items[].channel` 恒「站内」，`channel.*` 只把 SMTP 配置的
真值端出来。不是没有通路（`app/mail.py::send()` 已经真发得出去），是**这里没有一条诚实的
触发时机**：GET 不能顺带发信，排程进程跑的是它启动那一刻的代码（新 job 要他点头重启才有）。
把徽标写成「站内+邮件」而库里一行投递记录都没有，就是让审计页之外再多一处说谎的地方。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator

from . import mail, oplog, scan
from .db import session
from .deps import current_user
from .ledger import _COMPLETENESS_COLS, _COMPLETENESS_FROM
from .logger import get_logger
from .liveness import LIVENESS_LABEL, OFFLINE_KEYS, _read_all, liveness_of
from .recycle import (
    _EXPIRED, _HAS_ITEM, _NOT_RECYCLED, _OWNERLESS, _SEEN, ORIGIN_LABEL,
)
from .settings import (
    KIND_LABEL_DUE, _admin_id, _fmt_d, _remind_days, _station_enabled,
    _window_rows, mark_reminder_read, snapshot,
)

log = get_logger("notify")

router = APIRouter(tags=["通知中心"])

# ------------------------------------------------------------------ 四档（唯一出处）

KIND_ALERT, KIND_DUE, KIND_RECYCLE, KIND_TODO = "alert", "due", "recycle", "todo"

# 键进库、值给人看。到期那一档的中文与审计时间线共用 `settings.KIND_LABEL_DUE`——
# 同一次"按掉一条到期提醒"在两个页签上出现，栏目名不许有两种写法。
KIND_LABEL = {
    KIND_ALERT: "告警",
    KIND_DUE: KIND_LABEL_DUE,
    KIND_RECYCLE: "回收提醒",
    KIND_TODO: "待办",
}
# 页面筛选条与右栏那几格的顺序就按这一串排。
KINDS = (KIND_ALERT, KIND_DUE, KIND_RECYCLE, KIND_TODO)

# `notification_reads.kind` 是 ENUM，只有这三档（到期住在 `reminder_reads`）。
# 这一份与库里那三档必须逐字一致，所以构造已读的那一句只认它。
NOTE_KINDS = (KIND_ALERT, KIND_RECYCLE, KIND_TODO)

# 卡片上那一枚通道徽标。今天只有「站内」这一种真实存在的通道，见模块顶上那段。
CHANNEL_STATION = "站内"

# 失联四档后面那句解释。中文只写在这里一次；四档的**判定**在 `liveness`，这里不判，只说。
ALERT_TEXT = {
    "auth_failed": "登记的 Root 口令被服务器拒绝，多半是口令已经改过",
    "unreachable": "认证端口连不上或没有回应，机器可能已下线、被隔离或没开机",
    "key_changed": "服务器的主机密钥与登记指纹不一致，可能重装过或换过机器",
    "auth_timeout": "口令发出去后服务器在预算内没回话，这一轮的结论悬着",
}

# 每一类最多摊开多少条。现场今天三类都在个位数（失联十几台、窗内 0~2 台、待处置 2~3 单），
# 这个上限只挡一种情况：判据被改错、或台账一次涌进几百台。撞了上限就在 `truncated` 里点名，
# 页面画一句"这一类没全列出"，不让人以为屏幕上那几条就是全部。
KIND_LIMIT = 200
# 待办那一档只点三台机器出来做样子——它是"去看一眼台账"的入口，不是一份清单
EXAMPLES = 3

# 签名里那一段时刻读不出来时的占位（只有 `pwd_checked_at` 为空才会走到这里）。
# 用 ASCII 是因为它要进库当键、也要出现在响应里，不是给人读的一句话；
# 留空会让签名变成 "76:"，与 "76" 撞不成两把键却也不像话。
NO_STAMP = "na"


# ------------------------------------------------------------------ 内部那一摞通知

@dataclass
class _Note:
    """一条通知。`note_key` 是发生签名，`key` 是它带上档位的那把对外键——页面原样带回来。"""
    kind: str
    note_key: str
    title: str
    detail: str
    target: str
    recipient: int | None
    occurred: datetime | date | None = None
    read: bool = False
    vm_id: int | None = None
    ip: str | None = None
    # 审计快照六栏（`oplog.vm_of` 认的那只形状）。只有"此刻还在台账上"的机器才带得上，
    # 已注销的那些留 None，改由 `object_label` 说当时是哪一台——见 app/oplog.py 顶上那段
    vm: dict | None = None
    expiry_date: str | None = None    # 只有到期那一档有：按掉它要拿这两个数去动 `reminder_reads`

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.note_key}"


@dataclass
class _Ctx:
    """一次现算要用的那几样：谁的连接、管理员是谁、窗口几天、这个人都按掉过哪些条。"""
    conn: object
    cur: object
    me: int
    admin_id: int | None
    days: int | None
    read: set = field(default_factory=set)

    def got(self, kind: str, note_key: str) -> bool:
        return (kind, note_key) in self.read

    def mine(self, recipient: int | None) -> bool:
        """这一条是不是发给我的。无主的那些收件人就是管理员账号，所以也走这一句。"""
        return recipient is not None and recipient == self.me


# ------------------------------------------------------------------ 时刻与措辞


def _day(v) -> str:
    """签名里那一段日期。datetime 与 date 都归成 `YYYY-MM-DD`——**跨天才算新的一条**，
    同一台机器今天探测三次不会刷出三张卡片。"""
    return v.strftime("%Y-%m-%d") if isinstance(v, date) else NO_STAMP


def _stamp(v) -> str | None:
    """给页面看的时刻：有几点就带到几点，纯日期（到期日、实扫那一天）就到日。
    交 `str` 而不是 `datetime`：DATE 列读回来没有时分，凑一个 `00:00:00` 上去是编造。"""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, date):
        return v.strftime("%Y-%m-%d")
    return None


def _text(v) -> str:
    """句子里那一个时刻。取不到就说「没记下时刻」，不拿今天顶上。"""
    got = _stamp(v)
    return got[:16] if got else "没记下时刻"


def _label(name, ip) -> str:
    """机器在收件箱里叫什么。与审计列表同一条口径：有名字用名字，否则用地址，不露 VMID。"""
    return name or ip or "未命名的机器"


# ------------------------------------------------------------------ 四档各自怎么现算


def _read_keys(cur, me: int) -> set:
    """这个人已经按掉过的那些条。整张表按人取一次就够了：一行三个短字段，
    而且每一把签名都带日期，攒不出大集合（读过的旧签名永远不会再命中，只是多占几行）。"""
    cur.execute("SELECT kind, note_key FROM notification_reads WHERE user_id = %s", (me,))
    return {(r["kind"], r["note_key"]) for r in cur.fetchall()}


def _alert_notes(ctx: _Ctx) -> list[_Note]:
    """台账还看得见、却已经摸不着的那些机器。

    存活结论走 `liveness.liveness_of`，失联四档走 `liveness.OFFLINE_KEYS`——与存活检测页
    那张「离线/失联」卡数出来的是同一批机器，两边的数必须一样。已回收与数据源读不到的
    不算：前者的处置已经闭了环，后者的"不见了"另有可见性那条证据链，都不该在这里再喊一遍。
    """
    out = []
    for r in _read_all(ctx.conn, _SEEN + " AND " + _NOT_RECYCLED):
        verdict = liveness_of(r["pwd_check"], r["power_state"], bool(r["has_pwd"]),
                              r["probe_reason"])
        if verdict not in OFFLINE_KEYS:
            continue
        recipient = r["owner_user_id"] or ctx.admin_id
        if not ctx.mine(recipient):
            continue
        at = r["pwd_checked_at"]
        nk = f"{r['id']}:{_day(at)}"
        out.append(_Note(
            kind=KIND_ALERT, note_key=nk,
            title=f"{_label(r['name'], r['ip'])} 失联（{LIVENESS_LABEL[verdict]}）",
            detail=f"{ALERT_TEXT[verdict]}。地址 {r['ip'] or '未登记'}，"
                   f"节点 {r['node']}，最近一次探测 {_text(at)}。",
            target=_label(r["name"], r["ip"]), recipient=recipient, occurred=at,
            vm_id=r["id"], ip=r["ip"], vm=oplog.vm_of(r),
            read=ctx.got(KIND_ALERT, nk),
        ))
    return out


def _due_notes(ctx: _Ctx) -> list[_Note]:
    """到期提醒：直接读系统设置页那一只窗口（`settings._window_rows`），判据一个字不重写。

    `include_read=True` 是这一页与那一栏唯一的做法差别：那一栏只要"还没读的"，这一页把
    读过的也画出来（画成已读的样子，右栏那格"已读归档"数的是它）。窗口、收件人、
    无主归 admin 三条判据两边同一条 SQL。

    那一条 SQL 端出来的是**全站窗内**的机器（系统设置页要把无主的那几条也摆在管理员面前），
    这一页只留发给我的那些——收件箱的定义就是"我的"，别人的机器到期不该数进我的未读。

    `admin_id` 由 `_collect` 那份端好的交进去：这一页开头已经查过一次 `users`，
    再让 `_window_rows` 自己查第二遍，就是为一行卡片多花一趟往返。
    """
    out = []
    for r in _window_rows(ctx.cur, ctx.me, ctx.days, include_read=True,
                          admin_id=ctx.admin_id):
        if not ctx.mine(r["recipient"]):
            continue
        expiry = _fmt_d(r["expiry_date"])
        left = r["days_left"]
        out.append(_Note(
            kind=KIND_DUE, note_key=f"{r['vm_id']}:{expiry}",
            title=f"{_label(r['name'], r['ip'])} 即将到期",
            detail=f"{expiry} 到期，还剩 {left} 天。"
                   + ("台账没有负责人，这条先发给你。" if r["ownerless"] else ""),
            target=_label(r["name"], r["ip"]), recipient=r["recipient"],
            occurred=r["expiry_date"], vm_id=r["vm_id"], ip=r["ip"],
            expiry_date=expiry, read=r["read_at"] is not None,
        ))
    return out


# 待处置的两条来源，与回收清单页那两条查询同一套判据（`recycle` 里那六段 WHERE），
# 只取这一页要用的那几栏——为一行卡片去跑整张清单的联表不值得。
# 名称/节点/VMID 三栏落库条目一律先读台账现值、读不到才用条目上的快照：机器注销之后
# `v.*` 整排是 NULL，那时快照就是唯一说得清"当时是哪一台"的证据。
#
# 两句合一句 `UNION ALL` 发（一趟往返 32 ms，各发一次就是两趟）。那一刻在两栏里分开摆：
# `marked_at` 是 DATETIME、`expiry_date` 是 DATE，并成一栏会被 MySQL 统一成 DATETIME，
# 卡片上那句"2026-11-07"就变成"2026-11-07 00:00:00"——`_stamp` 靠类型分辨有没有时刻。
_Q_RECYCLE = (
    "SELECT r.id AS item_id, r.reason AS origin, r.marked_at AS at_dt, "
    "NULL AS at_d, r.deadline AS deadline, "
    "COALESCE(v.name, r.vm_snapshot_name) AS name, "
    "COALESCE(v.node, r.vm_snapshot_node) AS node, "
    "COALESCE(v.vmid, r.vm_snapshot_vmid) AS vmid, "
    "v.id AS vm_id, v.ip AS ip, v.source_host_id AS source_host_id, "
    "v.owner_user_id AS owner_user_id "
    "FROM recycle_items r LEFT JOIN vms v ON v.id = r.vm_id "
    "WHERE r.dispose_state = 'pending'"
    " UNION ALL "
    # 派生那一档：到期日已过、有归属、还没人落过条目。与回收清单的派生行同一条 WHERE，
    # 所以这一页说"待处置"的那几台，清单上一台不多一台不少。
    "SELECT NULL AS item_id, 'expired' AS origin, NULL AS at_dt, "
    "v.expiry_date AS at_d, NULL AS deadline, "
    "v.name AS name, v.node AS node, v.vmid AS vmid, "
    "v.id AS vm_id, v.ip AS ip, v.source_host_id AS source_host_id, "
    "v.owner_user_id AS owner_user_id "
    "FROM vms v WHERE " + _SEEN + " AND " + _NOT_RECYCLED + " AND " + _EXPIRED
    + " AND NOT (" + _OWNERLESS + ") AND NOT " + _HAS_ITEM
)


def _recycle_notes(ctx: _Ctx) -> list[_Note]:
    """回收提醒：还挂着的待处置单。两种来源——人工落的条目、到期日自己越线的派生条目。

    落库条目那一档的签名用 `item:{条目号}`：一单就是一单，人工重新标记会是一条新条目，
    旧的已读不该把新的那一单也按掉。派生那一档用 `vm:{机器}:{到期日}`——它没有条目号，
    而"到期日"就是让它成为一件事的那个事实。
    """
    out = []
    ctx.cur.execute(_Q_RECYCLE)
    for r in ctx.cur.fetchall():
        r["at"] = r["at_dt"] or r["at_d"]     # 两栏并回一栏，下游那三处照旧读 `at`
        recipient = r["owner_user_id"] or ctx.admin_id
        if not ctx.mine(recipient):
            continue
        name = _label(r["name"], r["ip"])
        nk = (f"item:{r['item_id']}" if r["item_id"] is not None
              else f"vm:{r['vm_id']}:{_fmt_d(r['at'])}")
        # 机器已经注销的那一单没有快照可挂（台账行没了），留 None，
        # 由 `object_label` 那一栏说当时是哪一台——见 `oplog.insert` 的分工
        vm = oplog.vm_snapshot(vm_id=r["vm_id"], name=r["name"], node=r["node"],
                               vmid=r["vmid"], source_host_id=r["source_host_id"],
                               ip=r["ip"]) if r["vm_id"] else None
        out.append(_Note(
            kind=KIND_RECYCLE, note_key=nk,
            title=f"{name} 待处置",
            detail=_recycle_detail(r),
            target=name, recipient=recipient, occurred=r["at"],
            vm_id=r["vm_id"], ip=r["ip"], vm=vm,
            read=ctx.got(KIND_RECYCLE, nk),
        ))
    return out


def _recycle_detail(r: dict) -> str:
    """那一行卡片上的一句话。两种来源分开说，因为它们说的不是同一件事：
    人工那一单是"有人把它放上来了"，派生那一行是"到期日自己过了线、还没人管"。"""
    if r["item_id"] is None:
        return f"到期日 {_fmt_d(r['at'])} 已过，还没有人确认处置。"
    origin = ORIGIN_LABEL.get(r["origin"], r["origin"])
    return (f"{origin}，{_text(r['at'])} 进的回收清单。"
            + (f"限期 {_fmt_d(r['deadline'])}。" if r["deadline"] else ""))


def _todo_notes(ctx: _Ctx) -> list[_Note]:
    """两条聚合：台账还没补齐、地址有风险。

    它们说的不是某一台机器，是"有一批事没做完"，所以没有负责人可指——恒发管理员。
    签名带日期：聚合数每天是新的（今天 130 台没补齐、明天补齐了 20 台还剩 110 台，
    那是另一件没做完的事），按掉一次不许把它永久静音。
    """
    out = []
    cur = ctx.cur
    # 台数与点名的那三台一次拿回。台数写成套在 SELECT 列里的标量子查询，而不是
    # `COUNT(*) OVER ()`：窗口那一版要先为整批 117 行算完窗口再裁到三行，实测 49.4 ms，
    # 标量那一版 36.1 ms——两种都只发一趟，别为了让 SQL 好看而多花 13 ms。
    cur.execute("SELECT (SELECT COUNT(*) FROM vms v WHERE v.asset_status = 'pending' AND "
                + _SEEN + ") AS n, " + _COMPLETENESS_COLS + " " + _COMPLETENESS_FROM
                + " WHERE v.asset_status = 'pending' AND " + _SEEN
                + f" ORDER BY v.id DESC LIMIT {EXAMPLES}")
    rows = cur.fetchall()
    n = rows[0]["n"] if rows else 0
    if n and ctx.mine(ctx.admin_id):
        # 点名三台只是给个抓手；那九项判据缺什么的权威答案在台账页（`ledger._missing_items`）
        # 台账里同名机器是常态（VMID 才是身份），这一串只是给人个抓手，
        # 不去重就会读成"同一台点名了两遍"
        named = "、".join(dict.fromkeys(_label(r["name"], r["ip"]) for r in rows))
        nk = f"ledger:{_day(date.today())}"
        out.append(_Note(
            kind=KIND_TODO, note_key=nk, title=f"待补录资产 {n} 台",
            detail=f"{n} 台机器的九项登记判据还有缺项（例：{named}）。"
                   f"台账页按「待补录」筛就能一份不漏地看到。",
            target="台账", recipient=ctx.admin_id, occurred=date.today(),
            read=ctx.got(KIND_TODO, nk),
        ))
    got = scan.risk_counts(cur)
    if got["scanned"] and (got["conflict"] or got["zombie"]) and ctx.mine(ctx.admin_id):
        parts = []
        if got["conflict"]:
            parts.append(f"{got['conflict']} 枚地址有应答却没登记")
        if got["zombie"]:
            parts.append(f"{got['zombie']} 枚登了记却叫不应")
        nk = f"scan:{_day(got['scanned_at'])}"
        out.append(_Note(
            kind=KIND_TODO, note_key=nk, title="地址风险待核对",
            detail="、".join(parts) + f"。以 {_text(got['scanned_at'])} 那轮实扫为准；"
                   f"重新扫一轮就是一次新提醒。",
            target="地址池", recipient=ctx.admin_id, occurred=got["scanned_at"],
            read=ctx.got(KIND_TODO, nk),
        ))
    return out


_BUILDERS = (_alert_notes, _due_notes, _recycle_notes, _todo_notes)


def _collect(conn, cur, me: int, admin_id,
             vals: dict | None = None) -> tuple[list[_Note], list[str]]:
    """给这个人的一整摞通知，**含已经读过的**。返回（清单, 被上限截断的那几档）。

    每一档自己排一次（时刻从新到旧，同刻按标题），四档再按 `_BUILDERS` 的顺序接起来，
    所以刷新两次顺序一模一样——收件箱最烦人的不是排在后面，是每次刷新换个先后。

    `vals` 是调用方一次 `snapshot(cur)` 端回来的那份 `system_settings`（见 `settings.snapshot`
    顶上那段：这一台库单条往返 30~36ms，逐键问就是白扔）。不传就各函数自己查，结果同一只。
    """
    ctx = _Ctx(conn=conn, cur=cur, me=me, admin_id=admin_id,
               days=_remind_days(cur, vals), read=_read_keys(cur, me))
    notes: list[_Note] = []
    truncated: list[str] = []
    for build in _BUILDERS:
        rows = build(ctx)
        rows.sort(key=lambda n: n.title)
        rows.sort(key=lambda n: _stamp(n.occurred) or "", reverse=True)
        if len(rows) > KIND_LIMIT:
            truncated.append(KIND_LABEL[rows[0].kind])
            rows = rows[:KIND_LIMIT]
        notes += rows
    return notes, truncated


# ------------------------------------------------------------------ 对外契约


class NotificationOut(BaseModel):
    key: str                  # 「档位:签名」，「标记已读」原样带回来
    kind: str
    kind_label: str
    title: str
    detail: str
    target: str               # 机器名，或聚合那一档的「台账」「地址池」
    vm_id: int | None         # 给页面跳转用；聚合与已注销的机器没有
    ip: str | None
    occurred_at: str | None   # 事实自己的时刻；纯日期就只给日期
    read: bool
    channel: str              # 恒「站内」，见模块顶上那段话


class CountsOut(BaseModel):
    total: int
    unread: int
    read: int
    # 每一档几封（含已读）——页面筛选条上那五个角标就是 total/unread/这一本
    by_kind: dict[str, int]
    # 每一档几封**还没读**。这一本是给"等你处理几件"那几格用的：`by_kind` 含已读，
    # 拿它当"需关注"就会出现"五台全按掉了，那一格还是 5"（用户 2026-11-24 抓到的那条）。
    # 与 `by_kind` 数的是同一批对象，一次现算顺手多一个字典推导，不多一次往返。
    unread_by_kind: dict[str, int]


class ChannelOut(BaseModel):
    """「通知通道」那两行。全是库里的真值：`mail.read_config` 与 `notify.station.enabled`。"""
    station_enabled: bool
    email_enabled: bool
    email_ready: bool         # 开着且四栏齐（判据是 `mail.missing_fields`，与发送入口同一只）
    email_missing: list[str]  # 没配齐时缺哪几栏，页面直接贴出来


class NotifyOut(BaseModel):
    counts: CountsOut
    items: list[NotificationOut]
    channel: ChannelOut
    # 空名单有两种完全不同的原因，必须分开说：开关关着（没算）与窗口没配（算不出）。
    # 都不说就成了"没有要处理的事"，那是拿一句安慰话把人骗过去。
    notice: str | None
    # 「这一页到底算没算」让页面直接问这一栏，不去反推 `station_enabled or total != 0`——
    # 那种反推在窗内真零台机器时会翻车（开关开着、名单也真为空，页面上那句就不该出现）
    station_disabled: bool
    truncated: list[str]      # 撞了 `KIND_LIMIT` 的那几档，页面要补一句"没全列出"


def _out(n: _Note) -> NotificationOut:
    return NotificationOut(
        key=n.key, kind=n.kind, kind_label=KIND_LABEL[n.kind], title=n.title,
        detail=n.detail, target=n.target, vm_id=n.vm_id, ip=n.ip,
        occurred_at=_stamp(n.occurred), read=n.read, channel=CHANNEL_STATION)


def _counts(notes: list[_Note]) -> CountsOut:
    """那一摞的四个数，**一次推导全数完**：`unread_by_kind` 与 `by_kind` 数的是同一批对象。

    含已读的那一本（`by_kind`）给筛选条当角标——它要说的是"这一档摊开有几张卡"；
    不含已读的那一本（`unread_by_kind`）给"等你处理几件"那几格用。两本同源，
    所以顶栏未读数、页面 `unread` 与分档未读永远互相对得上。
    """
    unread = [n for n in notes if not n.read]
    return CountsOut(
        total=len(notes),
        unread=len(unread),
        read=sum(1 for n in notes if n.read),
        by_kind={k: sum(1 for n in notes if n.kind == k) for k in KINDS},
        unread_by_kind={k: sum(1 for n in unread if n.kind == k) for k in KINDS},
    )


def _channel(cur, vals: dict | None = None) -> ChannelOut:
    cfg = mail.read_config(cur, vals)
    lack = mail.missing_fields(cfg)
    return ChannelOut(station_enabled=_station_enabled(cur, vals), email_enabled=cfg.enabled,
                      email_ready=cfg.enabled and not lack, email_missing=lack)


def _page(cfg: ChannelOut, days: int | None, notes: list[_Note],
          truncated: list[str]) -> NotifyOut:
    """把「已经算好的那一摞」装成响应。闸门、`notice` 那句、计数全在这一处拼——
    `GET /notifications` 与「标记已读」的响应因此不可能各说一套。

    闸掉的代价说清楚：`counts` 全 0 说的不是"没有要处理的事"，是"这一页没在算"，
    所以那句 `notice` 是这一路唯一诚实的说法，页面不许把它省掉。
    """
    if not cfg.station_enabled:
        return NotifyOut(counts=_counts([]), items=[], channel=cfg,
                         notice="站内通知开关是关闭的，这一页没有在算。"
                                "要它在系统设置 → 通知渠道里打开「平台站内用户级通知」。",
                         station_disabled=True, truncated=[])
    notice = None if days is not None else \
        "到期提醒的提前天数没配好，到期那一档算不出来（其余三类照旧）。" \
        "去系统设置 → 通知渠道填一个 1~365 的天数。"
    return NotifyOut(counts=_counts(notes), items=[_out(n) for n in notes],
                     channel=cfg, notice=notice, station_disabled=False,
                     truncated=truncated)


def _payload(conn, cur, me: int, admin_id) -> NotifyOut:
    """整页那一手数：现算一遍那一摞，再交给 `_page` 装。

    一次请求里 `system_settings` 只端一回（`snapshot`），后面开关、天数、邮件四栏都从这一份
    里取——判据还是原来那几只函数，只是不再为每一栏单独跑一次网络往返。

    `conn` 是必给的：告警那一档要拿它开游标读存活流水（`liveness._read_all`），
    这一只连接与调用方那只 `cur` 是同一个事务里的东西，不是新借的一只。
    """
    vals = snapshot(cur)
    cfg = _channel(cur, vals)
    days = _remind_days(cur, vals)
    notes, truncated = _collect(conn, cur, me, admin_id, vals)
    return _page(cfg, days, notes, truncated)


@router.get("/notifications", response_model=NotifyOut)
def read_notifications(user: dict = Depends(current_user)):
    """这一页打开时那一声。名单是现算的，所以没有"要不要刷新"这一说——刷新就是重算。

    返回的是**发给我的**那些，不是全站的：收件人判据与系统设置页那一栏同一条 SQL
    （有负责人发负责人，无主发管理员）。全站汇总不在这里，去台账、存活检测、回收清单看。
    """
    with session() as conn:
        with conn.cursor() as cur:
            return _payload(conn, cur, user["id"], _admin_id(cur))


class SummaryOut(BaseModel):
    """导航栏那只铃铛要的一手数：几封没读，每类几封没读。"""
    unread: int
    unread_by_kind: dict[str, int]
    station_enabled: bool
    email_ready: bool


@router.get("/notifications/summary", response_model=SummaryOut)
def read_summary(user: dict = Depends(current_user)):
    """和 `GET /notifications` 同一只 `_collect`，只是不发清单。

    分两只接口是为了让顶栏那只角铛能便宜地反复问——它每次刷新都要数，而页面本体不必
    为了一个数字把整摞卡片重画一遍。两处数出来必须同源，所以这里不调 `/notifications`
    的返回值再拆一遍，而是走同一只函数。
    """
    with session() as conn:
        with conn.cursor() as cur:
            vals = snapshot(cur)
            cfg = _channel(cur, vals)
            if not cfg.station_enabled:
                # 闸没开就整摞都不算：那四类判据一条都不该跑，数出来也不该有人看
                return SummaryOut(unread=0, unread_by_kind={k: 0 for k in KINDS},
                                  station_enabled=False, email_ready=cfg.email_ready)
            notes, _trunc = _collect(conn, cur, user["id"], _admin_id(cur), vals)
            got = _counts(notes)      # 未读那两手数取自同一只 `_counts`，两处不各数一遍
            return SummaryOut(
                unread=got.unread,
                unread_by_kind=got.unread_by_kind,
                station_enabled=True, email_ready=cfg.email_ready)


# ------------------------------------------------------------------ 写侧：按掉一条

# 已读是幂等的：重复点同一行不报错，也不改第一次那个时刻（与 `reminder_reads` 同一条写法）。
# 幂等这件事由**数据库**保证，不靠内存：那句 UPSERT 撞主键时不给新值（`read_at=read_at`），
# MySQL 回报"零行受影响"。第九十九轮起留痕就认这个返回值——上一版只信 `note.read`，
# 两次快速点击进的是两个事务，第二个算整摞时第一个还没提交，于是它认定"这条没读过"，
# 实测 10:50:26 与 10:50:29 给同一台机器往时间线塞了两行"已读"（`notification_reads` 只有一行）。
_UPSERT_READ = ("INSERT INTO notification_reads (user_id, kind, note_key) VALUES (%s, %s, %s) "
                "ON DUPLICATE KEY UPDATE read_at = notification_reads.read_at")


class ReadIn(BaseModel):
    key: str

    @field_validator("key")
    @classmethod
    def _shape(cls, v: str) -> str:
        text = v.strip()
        kind, sep, note = text.partition(":")
        if sep != ":" or kind not in KINDS or not note or len(note) > 96:
            raise ValueError("通知键要写成「档位:签名」这样，从列表里原样带回来")
        return text


def _log_note_read(cur, user: dict, note: _Note) -> None:
    """按掉一条通知的留痕。到期那一档不走这里——`settings.mark_reminder_read` 里已经有了。

    有机器快照的就挂到机器上（`object_ref` 留空：那六栏已经说得出是哪一台，再抄一把
    就是第二份真值）；聚合那一档没有机器可挂，就挂到平台级、把签名本身当对象键。
    """
    oplog.insert(cur, event_type="platform_op",
                 object_type="vm" if note.vm else "platform",
                 action="mark_read", field=KIND_LABEL[note.kind], new="已读",
                 user=user, vm=note.vm,
                 ref=None if note.vm else note.key,
                 label=None if note.vm else note.target,
                 detail={"通知": note.title})


@router.post("/notifications/read", response_model=NotifyOut)
def mark_read(req: ReadIn, user: dict = Depends(current_user)):
    """把一条通知按掉。**只认此刻还成立、且确实发给这个人的那一条**。

    为什么先整摞重算一遍再找那一把键：这一页没有"通知表"可 UPDATE，唯一的真相就是现算
    出来的那一摞。键不在这一摞里只有两种可能——它已经不是事实（机器修好了、单闭环了），
    或者它压根是别人收件箱里的一行、甚至是人手编的。两种都不该写下去，所以给 404，
    而不是"看起来成功了"。这一道闸门与 `settings.mark_reminder_read` 验收件人同一用意。

    已经读过的再点一次是幂等的：不重写 `read_at`（第一次的时刻才是"什么时候看见的"），
    也不留第二行审计。

    **整摞只现算一次**。上一版按掉一条要算两遍——拿这一摞验键、写完再叫 `_payload` 重算一遍
    好把新计数发回去，而这两遍之间页面上什么都没变，只是白多花一次现算（实测 4.2 秒里有
    2.1 秒是第二次）。现在写完直接把**这一摞里那一条**的 `read` 翻成 `True` 再装箱：
    库里那一行与内存里那一个布尔说的是同一件事，`_counts`/`_page` 读的也是同一批对象，
    所以发回去的数与上一版逐字相同（对账见本轮的接口实测）。
    """
    kind, _, note_key = req.key.partition(":")
    with session() as conn:
        with conn.cursor() as cur:
            vals = snapshot(cur)
            cfg = _channel(cur, vals)
            days = _remind_days(cur, vals)
            admin_id = _admin_id(cur)
            notes, truncated = _collect(conn, cur, user["id"], admin_id, vals)
            note = next((n for n in notes if n.kind == kind and n.note_key == note_key), None)
            if note is None:
                raise HTTPException(
                    status_code=404, detail="这一条不在你的通知里，或者它已经不是事实")
            if not note.read:
                if kind == KIND_DUE:
                    mark_reminder_read(cur, user, note.vm_id, note.expiry_date)
                elif cur.execute(_UPSERT_READ, (user["id"], kind, note_key)) == 1:
                    # 只给"这一行是我新插的"那一次留审计。`note.read` 那道前置仍留着（省掉
                    # 已经读过的键的写入），但它挡不住并发——并发由这一行的受影响行数挡。
                    _log_note_read(cur, user, note)
                note.read = True
        conn.commit()
    log.info("notification_marked_read by=%s kind=%s note_key=%s", user["username"], kind, note_key)
    return _page(cfg, days, notes, truncated)
