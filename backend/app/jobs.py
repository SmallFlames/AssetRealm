"""
平台任务的三样东西在这一只文件里：**可调的那几个数**（`system_settings`）、**每一轮的流水**
（`job_runs`）、以及"同一个任务同一刻只跑一轮"这把锁的唯一出处。

**周期住在 `system_settings`，不再住在 `scheduled_jobs`**（第八十五轮，用户 2026-11-18：
「什么定时探测，cron 表达式不要了」）。上一版是"一行配置一个表达式"，现在是"一个任务一个数"：
排程进程每 20 秒醒一次，醒来先读这几个数，再决定那两桩任务到点没有。改一次值，下一个心跳就
跟着走——界面那句「配置修改后即时生效，无需重启服务」到这一轮才第一次是实话。
`scheduled_jobs` 与 `scheduled_job_segments` 两张表原地不动、代码不再读写，成为归档
（用户 2026-11-03 的老规矩：「数据可以迁，表结构什么的先保留，后续需要的时候再清理」）。

为什么这几个数不另开一张表：它们与 `recycle.remind_days_before`、`notify.station.enabled`、
`notify.email.*` 是同一类东西——一个键一个数，读者写在键名里。多开一张表就多一处"配置在哪"，而系统设置页那一栏
本来就在读 `system_settings`。

**每一轮的流水仍然一张表通吃**：`job_runs` 按 `job_key` 认任务，`fired_by` 分出是人点的还是
到点自己发的。`scheduled_jobs` 上那四栏 `last_*` 不再写——那一栏要说的是"这一行配置还活着吗"，
而"按 cron 存一行配置"这件事本身取消了。现在"跑没跑、几点跑、跑成什么样"只有 `job_runs` 一处，
加上审计时间线里的那两行。

**任务开跑与收尾各往 `vm_change_logs` 补一行**（`event_type='job_run'`，迁移 0042；用户点的
「当平台任何的任务触发时，同时落入平台的审计日志」）：这一档说的是"平台自己动了一次手"。
它没有对应的机器，所以 `vm_id` 与四栏快照一律留空——写一台不存在的机器比留空更糟；
按机器聚合那一页也因此要把这一档排除掉（`audit._where(vm_only=True)`：那一页只数关联对象
是虚拟机的行，第九十四轮起这条判据不再只针对任务一档）。

不加"下一次是几点"这一栏：那是"周期 + 上一次几点跑的"的派生值，存进库就成了第二份真值。
现在连表达式也没了，下一次更只剩一个算法——`MAX(job_runs.started_at) + 周期`。

**第八十九轮·续起，这一只文件还多管两件事**（判据不能在排程进程与 API 进程里各写一份）：
到点判据 `schedule_gap`（含周期改动后从**改动那一刻**重新起算）与排程进程的心跳
（`scheduler_state` 那一行、`beat`、`HEARTBEAT_STALE_SEC`），外加进程启动时的僵尸流水自愈
`reap_stale_runs`。`app/scheduler.py` 与 `GET /settings/schedule` 读的都是这里的同一份。
"""
from __future__ import annotations

import json
import os
import socket
import threading
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException

from . import oplog
from .db import connect
from .logger import get_logger

log = get_logger("jobs")

# `run_batch()` 的命名空间：固定值，换掉它历史那些批次号就对不上了，所以它一旦写定就不动
_RUN_NS = uuid5(NAMESPACE_URL, "assetrealm:job_run")

JOB_SCAN = "ip_scan"
JOB_LIVENESS = "liveness_probe"
JOB_SYNC = "ledger_sync"
# `ip_scan` 只有手点那一档：地址探测没有定时（第八十四轮整条删净），但这个 key 要在
# `job_runs` 的取值域里留着——记的是"有人点过一轮探测"这件事实。
JOB_KEYS = (JOB_SCAN, JOB_LIVENESS, JOB_SYNC)

# 审计时间线里那一行要说"跑的是什么"，中文只写在这一处（页面不抄第二份）
JOB_LABEL = {JOB_SCAN: "地址探测", JOB_LIVENESS: "存活探测", JOB_SYNC: "台账同步"}

# 运行留痕的状态档。`skipped` 专指"到点了但另一轮还在跑，这一轮没发出去"——
# 它既不是成功也不是失败，混进 failed 会让人以为任务坏了。
RUN_STATUS = ("running", "ok", "failed", "skipped")
# 触发来源：`schedule` = 排程进程到点自己动，`manual` = 有人在页面上点的。
# 一个任务的失败率要把人点的那些分开算，否则"手点三次都超时"会写成排程的坏名声。
FIRE_BY = ("schedule", "manual")
# 流水的状态档进审计那一行时的说法。`running` 不在这里出现：开跑那一行说的是「触发」。
RUN_LABEL = {"ok": "正常结束", "failed": "失败", "skipped": "跳过"}

# ------------------------------------------------------------------ 系统设置里那几个数
#
# 键名、值域、说明三份都在这里：接口与排程进程读的是同一处。页面上显示的数字与实际用的数字
# 必须出自同一次读（用户立的规矩），值域也只有一份，免得接口挡到 86400、页面 max 写着 600，
# 两处各判一次然后互相打脸。

SYNC_MIN_KEY = "sync.pve_interval_minutes"
PROBE_SEC_KEY = "liveness.probe_interval_sec"
TIMEOUT_SEC_KEY = "liveness.connect_timeout_sec"

SETTING_KEYS = (SYNC_MIN_KEY, PROBE_SEC_KEY, TIMEOUT_SEC_KEY)

# (下限, 上限)。
#   · 同步周期 1 分钟起：一轮全量拉取要跑几秒，比这更短只会让上一轮还没结、下一轮就来；
#     上限 1440 = 一天，再长就不叫同步周期。
#   · 探测周期 60 秒起：一轮 21 台按 8 并发发认证，最坏是「台数 ÷ 并发 × 超时」那一叠秒数；
#     低于一分钟会常态撞上"上一轮还在跑"，流水里就全是 skipped。上限一天。
#   · 超时 1~60 秒：它是每台机器"连接 + 认证"的整条预算。第八十一轮把默认档从 5 抬到 10，
#     因为 5 秒会把回话慢的机器顶成认证超时；再往上，一轮的整条耗时就要按分钟计了。
LIMITS = {
    SYNC_MIN_KEY: (1, 1440),
    PROBE_SEC_KEY: (60, 86400),
    TIMEOUT_SEC_KEY: (1, 60),
}

SETTING_LABEL = {
    SYNC_MIN_KEY: "PVE 台账同步周期（分钟）",
    PROBE_SEC_KEY: "存活探测周期（秒）",
    TIMEOUT_SEC_KEY: "探测超时阈值（秒）",
}


class Busy(Exception):
    """同一个任务已经有一轮在跑。由调用方换成它自己那句中文（409）。"""

    def __init__(self, job_key: str) -> None:
        super().__init__(job_key)
        self.job_key = job_key


# ------------------------------------------------------------------ 单飞：同进程 + 跨进程

# 进程内的锁按 job_key 分。手动那条通道（页面点「探测」）与排程器**不在同一个进程**，
# 这把锁管不到对面，所以它只解决"两个人同时点同一颗按钮"；跨进程见 `guard()`。
_slots: dict[str, threading.Lock] = {}
_slots_lock = threading.Lock()


def slot(job_key: str) -> threading.Lock:
    """这个任务在本进程里的那把单飞锁。判据只有这一处，`scan.py` 与 `liveness.py` 共用同一份。"""
    with _slots_lock:
        lock = _slots.get(job_key)
        if lock is None:
            lock = _slots[job_key] = threading.Lock()
        return lock


def _lock_name(job_key: str) -> str:
    return f"assetrealm:{job_key}"


class Guard:
    """握着跨进程锁的那条专用连接。`release()` 幂等，且**连接已经断了也不抛**；
    进程被 kill 时服务端自己就放手了。

    这一条不是讲究：`_scan_round` 的 `finally` 里就调它，如果连接先一步死掉而 `release()`
    把 `InterfaceError` 抛出来，往外走的那个异常就变成了"还锁失败"，真正的失败原因
    （哪一段地址扫挂了）反而被顶掉——留痕那两栏也会跟着写成错的。
    """

    def __init__(self, conn, job_key: str) -> None:
        self._conn = conn
        self._name = _lock_name(job_key)

    def release(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            if conn.open:      # 连接早就断了：锁随会话一起没了，不必再问服务端
                with conn.cursor() as cur:
                    cur.execute("SELECT RELEASE_LOCK(%s) AS r", (self._name,))
        except Exception as exc:  # noqa: BLE001 - 还锁的失败不许顶掉任务自己的失败
            log.warning("lock_release_failed lock=%s err=%s note=auto_released_on_disconnect", self._name, exc)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - 已经关过一次了，再关不关不影响正确性
                pass


def acquire_guard(job_key: str) -> Guard:
    """跨进程单飞：在**一条专用连接**上抢 MySQL 的命名锁，抢不到就 `Busy`。

    生产机上 API 是多 worker、排程器又是独立进程，同一份配置可以在几个地方同时到点；
    进程内的 `slot()` 管不到这些，只有服务端记着的锁能（`GET_LOCK` 是**会话级**的，
    连接一断自动释放，所以进程崩溃或被 kill 都不会把任务永久锁死——这一条正是选它而不是
    新建一张 `locked_by` 表的理由：那张表要在进程暴死之后由别人来收拾残局）。
    锁必须挂在一条**不进池子**的连接上：池里的连接还回去就会被别的请求接走，
    带着锁回去等于替别人占了坑，而这一轮还没跑完。所以这里另开一条，跑完关掉。
    """
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, 0) AS got", (_lock_name(job_key),))
            row = cur.fetchone()
        if not row or row["got"] != 1:
            raise Busy(job_key)
    except BaseException:
        conn.close()
        raise
    return Guard(conn, job_key)


# ------------------------------------------------------------------ 那几个数的读与写

def int_settings(cur) -> dict[str, int | None]:
    """一次读出那几个数。**读不出就是 None，代码里不写第二份默认值**（与 `recycle` 同一口径）。

    能进库的值都是 `PUT` 那一侧按 `LIMITS` 挡过的，所以这里读到 None 只有两种来路：
    那一行被人从库里删了，或者有人绕过接口手写了一个值域外的数。两种都不猜——
    拿一个代码里的常量冒充"库里就是这么写的"，界面上那个数就再也不能信了。

    整表一次读回来再挑键（同 96 轮通知中心那条链路的口径）：`system_settings` 就只有十行，
    逐键 SELECT 是把一次往返花成了四次，而总览页现在每一趟都要算进等待里。
    """
    cur.execute("SELECT setting_key, value_json FROM system_settings")
    stored = {r["setting_key"]: r["value_json"] for r in cur.fetchall()}
    out: dict[str, int | None] = {}
    for key in SETTING_KEYS:
        value: int | None = None
        if key in stored:
            try:
                got = int(str(stored[key]).strip().strip('"'))
            except (TypeError, ValueError):
                got = None
            lo, hi = LIMITS[key]
            value = got if got is not None and lo <= got <= hi else None
        out[key] = value
    return out


def probe_timeout_sec(cur) -> int:
    """这一轮探测真拿去当预算的那几秒。页面上存的就是它，读的也是 `int_settings`。"""
    value = int_settings(cur)[TIMEOUT_SEC_KEY]
    if value is None:
        raise HTTPException(status_code=409,
                            detail="探测超时阈值没有可用的值，请先在系统设置「采集与探测」保存一次")
    return value


def put_settings(cur, values: dict[str, int], operator: str) -> None:
    """覆盖那几个数。值域由调用方按 `LIMITS` 挡过，这里只写。

    一条一条 UPSERT：这一批里没有的键保持原样（今天三栏一起来，将来加一栏也不必回头改这里）。
    """
    for key, value in values.items():
        cur.execute(
            "INSERT INTO system_settings (setting_key, value_json, description, updated_by) "
            "VALUES (%s, CAST(%s AS JSON), %s, %s) "
            "ON DUPLICATE KEY UPDATE value_json = VALUES(value_json), "
            "updated_by = VALUES(updated_by)",
            (key, str(value), SETTING_LABEL[key], operator))


def settings_stamp(cur) -> tuple[str | None, object]:
    """这几栏里**最后一次**被改的来路与时刻。三行各有各的 `updated_at`，而页面只有一处
    "上次保存"，那就取最新那一行的那两个值——不是把三个时刻凑成一个。"""
    cur.execute("SELECT updated_by, updated_at FROM system_settings "
                "WHERE setting_key IN (%s, %s, %s) ORDER BY updated_at DESC LIMIT 1",
                SETTING_KEYS)
    row = cur.fetchone()
    return ((row or {}).get("updated_by"), (row or {}).get("updated_at"))


def period_stamp(cur, period_key: str):
    """**这一栏**周期最后一次被改的时刻。方案 A 里"调度计划何时发生变化"的那一枚标记就是它。

    为什么它可信：`put_settings` 是 `ON DUPLICATE KEY UPDATE`，同值重写 MySQL 返回
    `affected_rows=0`、`updated_at` 一动不动（第八十九轮在回滚事务里实测过）。所以这一列
    说的是"值真的换了"的那一刻，不是"有人按过保存"的那一刻。
    """
    cur.execute("SELECT updated_at FROM system_settings WHERE setting_key = %s", (period_key,))
    row = cur.fetchone()
    return (row or {}).get("updated_at")


# ------------------------------------------------------------------ 排程的三只数与到点判据
#
# 这三只数与 `PERIODIC` 住在这里，**不住在 `app/scheduler.py`**，理由不是整齐：
# 那颗「运行正常」是 API 进程算的（`GET /settings/schedule`），而它必须和真正决定发不发的那一侧
# 用同一份数。两处各写一个阈值或一个容差，页面就有资格说"正常"而那边其实已经不按时发了。

TICK_SECONDS = 20            # 重读设置、判到点的间隔
HEARTBEAT_SECONDS = 60       # 心跳间隔：独立的一只 job，与判到点那只互不相干
HEARTBEAT_STALE_SEC = 120    # 距最后一次心跳超过这么久 = 排程进程没在跳（用户 2026-11-20 定的两档）
# 到点判据的容差。实际间隔天生比周期长一点：判到点每 20 秒一次，600 秒的周期实测跑成 615s/619s
# （第八十六轮），所以"迟没迟"要先容下这一截取整，否则每一轮都会在收尾前被叫成迟发。
DUE_GRACE_SEC = 2 * TICK_SECONDS

# 每一栏的周期读哪个键：(任务 key, 周期的键, 周期的单位秒)。
# `ip_scan` 不在这里——地址探测的定时支路第八十四轮整条摘掉了，它的 key 只是留痕的取值域。
# 这张表也是「调度任务有几栏」的唯一出处：页面上那个数就数它，不是数流水里出现过几个 key
# （进程停一整天，出现过的 key 还是那两个，数流水等于说谎）。
PERIODIC: tuple[tuple[str, str, int], ...] = (
    (JOB_SYNC, SYNC_MIN_KEY, 60),
    (JOB_LIVENESS, PROBE_SEC_KEY, 1),
)
PERIOD_BY_JOB: dict[str, tuple[str, int]] = {
    job_key: (period_key, unit_sec) for job_key, period_key, unit_sec in PERIODIC
}


class Gap:
    """一栏任务"到没到点"的完整答案。**这一只类是判据的唯一出处**：排程进程照着它发不发，
    页面照着它画绿不绿，两边读的是同一次 SQL 算出来的同一个 `waited`。

    `base_at`（起算时刻）取两个里较新的那一个：
      · 上一轮真起跑的时刻——`job_runs` 里这个 key 最近一条**不是 skipped** 的 `started_at`；
        一条流水都没有时退到**排程进程的启动时刻**（`scheduler_state.started_at`，由库里 `NOW()`
        落的，见 `mark_process_start`）；
      · 这一栏周期最后一次被改的时刻（`period_stamp`）。
    于是"把 600 秒改成 60 秒"不会立刻补发一轮（上一轮也许是 5 分钟前跑的），而是**从改动那一刻
    起重新等一个新周期**（用户 2026-11-20 第一条：「如果调度改变了，你就要从改变的时刻起
    重新计算后续的调度计划」）。

    减法全在 MySQL 里做（`TIMESTAMPDIFF`）：库里的时刻与 `NOW()` 同一只钟，而进程的墙钟不是。
    """

    def __init__(self, job_key: str, period_key: str, period: int, unit_sec: int,
                 base_at: datetime, waited: int, last_start: datetime | None,
                 changed_at: datetime | None) -> None:
        self.job_key = job_key
        self.period_key = period_key
        self.period = period
        self.unit_sec = unit_sec
        self.base_at = base_at
        self.waited = waited
        self.last_start = last_start
        self.changed_at = changed_at

    @property
    def span_sec(self) -> int:
        return self.period * self.unit_sec

    @property
    def due_at(self) -> datetime:
        """下一次应当起跑的时刻。页面那句"首次将在 HH:MM"就是它，不是估的。"""
        return self.base_at + timedelta(seconds=self.span_sec)

    @property
    def due(self) -> bool:
        return self.waited >= self.span_sec

    @property
    def on_time(self) -> bool:
        """按不按时：**还没到该发而没发的地步**。它是 `due` 加上容差，不是第二条判据。"""
        return self.waited < self.span_sec + DUE_GRACE_SEC


def schedule_gap(cur, job_key: str, period_key: str, unit_sec: int,
                 fallback_at: datetime | None) -> Gap | None:
    """算出这一栏此刻到点没有。周期读不出（那一行被删了或库里是值域外的数）返回 None——
    调用方**不许**按上一份或默认档继续跑，那是拿一个界面上没有的数去敲真实机器的门。

    `fallback_at` 是"库里一条流水都没有"时的起算基准，只应由排程进程传自己那一个
    （`scheduler_state.started_at`）。API 那一侧读心跳表拿的是同一只数，见 `state`。
    """
    period = int_settings(cur)[period_key]
    if period is None:
        return None
    changed_at = period_stamp(cur, period_key)
    # 一次 SELECT 把两个时刻都取回来：`NOW()` 与它们同源，减法才谈得上"在库里算"。
    # `changed_at` 不进这条 SQL：`%s AS changed_at` 送进去是个**字符串常量**，MySQL 原样按
    # VARCHAR 交回来，于是它和 `NOW()` 的 datetime 在 `max()` 里撞出一句
    # `'>' not supported between instances of 'str' and 'datetime.datetime'`（第八十九轮·续
    # 第一 tick 实测）。它本来就是从同一个库里 `SELECT` 出来的 datetime，直接拿来用是同一份数。
    cur.execute(
        "SELECT NOW() AS now_at, "
        "  (SELECT MAX(started_at) FROM job_runs "
        "     WHERE job_key = %s AND status <> 'skipped') AS last_start", (job_key,))
    row = cur.fetchone()
    now_at, last_start = row["now_at"], row["last_start"]
    # `changed_at` 不会是 None：`int_settings` 读得出值就说明那一行在，`updated_at` 是 NOT NULL
    base_at = max(x for x in (last_start or fallback_at, changed_at) if x is not None)
    return Gap(job_key, period_key, period, unit_sec, base_at,
               int((now_at - base_at).total_seconds()), last_start, changed_at)


# ------------------------------------------------------------------ 排程进程的心跳
#
# 心跳住在 `scheduler_state` 这一张**只有一行**的表里，由 `app/scheduler.py` 里一只**独立的 job**
# 每 `HEARTBEAT_SECONDS` 秒写一次。"独立"是这一条的全部要点：判到点的那只 job 同步跑着一轮任务
# 时（第八十六轮实测：同步 32s + 探测 39s 落在同一个 20 秒 tick 里，共 71 秒），会被
# `max_instances=1` 连跳三跳，心跳若挂在它身上，页面就会在一切正常时报"排程挂了"。
# 两只 job 落在同一只线程池（`BlockingScheduler` 默认 `ThreadPoolExecutor(max_workers=10)`）的
# 不同线程上，`max_instances` 是按 job 算的，不互相挡。

_STATE_ID = 1


def mark_process_start() -> datetime:
    """记下"本进程从这一刻起在排程"，返回**库里**那一刻。

    返回值必须回读而不是自己 `datetime.now()`：这一只是空流水时到点判据的基准，
    它和 `NOW()` 差几秒，第一轮的时机就差几秒。
    """
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO scheduler_state (id, pid, hostname, started_at, last_heartbeat_at, "
                "tick_seconds, heartbeat_seconds) "
                "VALUES (%s, %s, %s, NOW(), NOW(), %s, %s) "
                "ON DUPLICATE KEY UPDATE pid = VALUES(pid), hostname = VALUES(hostname), "
                "started_at = NOW(), last_heartbeat_at = NOW(), "
                "tick_seconds = VALUES(tick_seconds), heartbeat_seconds = VALUES(heartbeat_seconds)",
                (_STATE_ID, os.getpid(), socket.gethostname() or "unknown",
                 TICK_SECONDS, HEARTBEAT_SECONDS))
            cur.execute("SELECT started_at FROM scheduler_state WHERE id = %s", (_STATE_ID,))
            started_at = cur.fetchone()["started_at"]
        conn.commit()     # 不提交就等于没写：回读拿得到是**本事务内**的那一行，close() 一滚，
                          # 库里照旧空空如也，而 API 那一侧永远读不到心跳（第八十九轮·续实测）
        return started_at
    finally:
        conn.close()


def beat() -> None:
    """跳一下。它挂在一整只进程的健康上，所以写不进去必须说一声——但不是抛出去：
    心跳表临时写不进（比如库在维护）不该把排程进程自己打死，判到点那一侧照旧自己跑。
    """
    try:
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE scheduler_state SET last_heartbeat_at = NOW() WHERE id = %s",
                            (_STATE_ID,))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 心跳写不上只说，不打死排程
        log.warning("heartbeat_write_failed err=%s", exc)


def state(cur) -> dict | None:
    """排程进程此刻的来路与它上一次跳的时刻；`age_sec` 是**库里算出来的**"多久没跳"。
    表被清空过（还没进程起来过）就是 None。"""
    cur.execute(
        "SELECT pid, hostname, started_at, last_heartbeat_at, tick_seconds, heartbeat_seconds, "
        "CAST(TIMESTAMPDIFF(SECOND, last_heartbeat_at, NOW()) AS SIGNED) AS age_sec "
        "FROM scheduler_state WHERE id = %s", (_STATE_ID,))
    return cur.fetchone()


# ------------------------------------------------------------------ 启动自愈
#
# `running` 却一直没有收尾，只有**一种**来路：`start_run` 与 `finish_run` 是两次独立提交
# （留痕不许掺进任务自己的事务，见上面那段），这中间的窗口就是任务本体在跑的那几十秒，
# 进程被硬杀（关机 / kill / 断电）就留下一行僵尸。跑挂了走 `except` 会落 `failed`，
# 没抢到锁走 `note_skip` 落 `skipped`——所以这一档的判据没有歧义，可以自愈。
#
# 僵尸行的代价正好落在页面上：时间轴永远有一格亮着"执行中"，今日计数里混进一行假账，
# 而审计时间线那一轮缺一半（`job_runs` 与 `vm_change_logs` 是 1:2 配对）。

REAP_NOTE = "进程在上一轮收尾前退出，实际结束时刻没有留下"


def reap_stale_runs(before: datetime) -> list[int]:
    """把**不属于本进程**的僵尸行收尾成 `failed`，并补上缺的那条「任务结束」审计。返回收尾了几行。

    `before` 是本进程的启动时刻：只有在那之前开跑的行才可能是上一任留下的。
    但"在那之前"还不够——如果另一个进程正跑着这一轮（两个排程进程同时在），它的行也是
    在之前的，把它改成 failed 就是在替一场还在跑的活儿写坏名。所以逐行再问一次服务端：
    **`GET_LOCK` 是会话级的，锁还握在别人手里 = 那一轮真的还在跑**，那种行留着不动。
    `IS_USED_LOCK` 返回 NULL 就是没人握（进程暴死时服务端随会话一起放了锁），才收。

    `finished_at` 与 `duration_ms` 一律留 NULL：我们只知道它**没有**收尾，不知道它几点结束的，
    填一个时刻等于伪造一条时间线。
    """
    conn = connect()
    try:
        reaped: list[int] = []
        with conn.cursor() as cur:
            cur.execute("SELECT id, job_key, actor, fired_by FROM job_runs "
                        "WHERE status = 'running' AND started_at < %s ORDER BY started_at",
                        (before,))
            rows = cur.fetchall()
            for row in rows:
                cur.execute("SELECT IS_USED_LOCK(%s) AS holder", (_lock_name(row["job_key"]),))
                if (cur.fetchone() or {}).get("holder") is not None:
                    log.warning("stale_run_skip_still_locked run_id=%s job=%s "
                                "reason=lock_held_by_another_process",
                                row["id"], row["job_key"])
                    continue
                cur.execute("UPDATE job_runs SET status = 'failed', error = %s "
                            "WHERE id = %s", (REAP_NOTE[:255], row["id"]))
                _audit(cur, row["job_key"], AUDIT_FINISH, JOB_LABEL.get(row["job_key"]),
                       f"失败：{REAP_NOTE}", row["actor"], row["id"], row["fired_by"] or "manual")
                reaped.append(row["id"])
        conn.commit()
        return reaped
    finally:
        conn.close()


# ------------------------------------------------------------------ 运行留痕 + 审计
#
# 这几只函数**自己开连接、自己提交**，不掺进任务那一轮的事务里：一轮跑挂了，它自己的数据写入
# 该跟着回滚（第四十二轮的老规矩，未判出来的地址不许留下半个态），但"这一轮挂了、挂在几点、
# 挂了多久"必须留下——那正是下一次排查要看的唯一线索。挂同一个事务的结果是：失败得越彻底，
# 记录越少。

AUDIT_TRIGGER = "任务触发"
AUDIT_FINISH = "任务结束"


def run_batch(run_id: int) -> str:
    """一轮任务的批次号：由流水行号现算出来的 UUIDv5。

    开跑那一行与收尾那一行之间隔着一次外呼，台账同步那一轮的几十条采集留痕更是在另一段
    事务里——**没有任何地方存过这把号**，而它必须两处算出来一模一样。拿主键确定性地理出来
    比"往 `job_runs` 加一栏再读回来"少一份会过期的真值，也与 `vm_change_logs.batch_no`
    那一只 `CHAR(32)` 正好对齐（`.hex` 就是 32 位十六进制，不带连字符）。
    """
    return uuid5(_RUN_NS, str(run_id)).hex


def _audit(cur, job_key: str, field: str, old: str | None, new: str | None,
           actor: str | None, run_id: int, fired_by: str) -> None:
    """平台自己动了一次手——往审计时间线里补一行。

    没有对应的机器：`vm_id` 与四栏快照全留空（写一台不存在的机器比留空更糟），
    关联对象那一栏说的是**这个任务本身**（`object_type='job'`、`object_ref=job_key`）。
    写不进去只在日志里说一声：这一行是附加的账，不许因为它写不上就把任务那一轮顶掉
    ——与 `finish_run` 外面那层 `except` 同一个理由。
    """
    try:
        oplog.insert(cur, event_type="job_run", object_type="job",
                     action="trigger" if field == AUDIT_TRIGGER else "finish",
                     field=field, old=old, new=new,
                     operator=actor or fired_by, ref=job_key,
                     label=JOB_LABEL.get(job_key), batch=run_batch(run_id),
                     detail={"job_key": job_key, "run_id": run_id, "fired_by": fired_by})
    except Exception as exc:  # noqa: BLE001 - 审计那一行写不上，这一轮照跑
        log.warning("job_audit_write_failed job=%s field=%s run_id=%s err=%s", job_key, field, run_id, exc)


def start_run(job_key: str, fired_by: str, actor: str | None) -> int:
    """记一轮开跑：流水插一行 `running`，并往审计时间线记一句「任务触发」。返回流水行号。

    `job_runs` 没有外键兜着（留痕要比配置活得久，而这些 key 现在压根没有配置行，
    挂了外键会让手点那一轮撞 1452 变 500），所以 key 的合法性在这里判掉——写进来的
    只能是 `JOB_KEYS` 里有的那一个。
    """
    if job_key not in JOB_KEYS:
        raise HTTPException(status_code=422, detail="没有这个定时任务")
    if fired_by not in FIRE_BY:
        raise HTTPException(status_code=422, detail="没有这种触发来源")
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO job_runs (job_key, started_at, fired_by, actor, status) "
                "VALUES (%s, NOW(), %s, %s, 'running')", (job_key, fired_by, actor))
            cur.execute("SELECT LAST_INSERT_ID() AS id")
            run_id = cur.fetchone()["id"]
            _audit(cur, job_key, AUDIT_TRIGGER, None, JOB_LABEL[job_key],
                   actor, run_id, fired_by)
        conn.commit()
        return run_id
    finally:
        conn.close()


def finish_run(run_id: int, job_key: str, status: str, rows_written: int | None = None,
               error: str | None = None) -> None:
    """收尾：流水与审计那一行一起改，时刻全部由库里 `NOW()` 落，代码不猜。

    `error` 截到 255：库栏就这个宽度，留全长的 MySQL 原文会让这条 UPDATE 本身失败，
    那时连"跑挂了"这件事都记不下来。截的是句尾，句首（异常类名）永远留着。
    """
    if status not in RUN_STATUS or status == "running":
        raise HTTPException(status_code=422, detail="运行状态只有收尾的那几档")
    reason = error[:255] if error else None
    try:
        conn = connect()
        try:
            with conn.cursor() as cur:
                # 来路与谁点的都从流水那一行现读：收尾只拿到行号，不认第二个出处
                cur.execute("SELECT actor, fired_by FROM job_runs WHERE id = %s", (run_id,))
                head = cur.fetchone() or {}
                cur.execute(
                    "UPDATE job_runs SET finished_at = NOW(), "
                    "duration_ms = CAST(TIMESTAMPDIFF(MICROSECOND, started_at, NOW()) / 1000 AS UNSIGNED), "
                    "status = %s, rows_written = %s, error = %s WHERE id = %s",
                    (status, rows_written, reason, run_id))
                outcome = RUN_LABEL[status]
                if rows_written is not None:
                    outcome += f"，写入 {rows_written} 行"
                if reason:
                    outcome += f"：{reason}"
                _audit(cur, job_key, AUDIT_FINISH, JOB_LABEL[job_key], outcome,
                       head.get("actor"), run_id, head.get("fired_by") or "manual")
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 记不上账不许把任务自己的异常顶掉
        # 这一句抛出去的话，往外走的就是"记录失败"而不是"这轮为什么失败"——最该留住的那条线索
        # 反而丢了。留痕写不进去只在日志里说一声。
        log.warning("job_run_finish_write_failed run_id=%s job=%s status=%s err=%s", run_id, job_key, status, exc)


def note_skip(job_key: str, fired_by: str, actor: str | None, reason: str) -> None:
    """没抢到锁的那一轮：开跑与收尾一次写完，状态 `skipped`。

    只有排程那一侧会走到这里（`scheduler` 与两处 `except jobs.Busy`）——人在页面上点的那一次，
    409 那句话当场就显示给他看了，不必再往流水里堆"同一分钟内连点五次"。
    """
    run_id = start_run(job_key, fired_by, actor)
    finish_run(run_id, job_key, "skipped", rows_written=0, error=reason)
