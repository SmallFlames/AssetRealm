"""
排程进程：平台上唯一"到点自己动"的那一个（第八十三轮上线，第八十五轮改成按周期跑）。

它是**一个独立进程**，由 systemd 拉着，不住在 API 里。理由有两条，都不是审美：
  · 生产机上的 API 是多 worker（`uvicorn --workers N`），排程器进了 worker 就变成 N 份重复——
    同一批 VM 被认证 N 次；
  · API 一重启（改代码、换配置）就会把正在跑的那一轮一起掐掉，而重启 API 是常事。
进程之间不共享内存，所以"同一时刻只跑一轮"这件事不能只靠 `jobs.slot()` 那把线程锁，
必须靠 `jobs.acquire_guard()` 那道 MySQL 命名锁——锁的判据都在 `app/jobs.py`，这里只是用它。

**第八十五轮起没有 cron 表达式，也没有"启用定时"那颗开关**（用户原话：「什么定时探测，
cron 表达式不要了」）。到点的间隔就是系统设置页「采集与探测」上那两个数：
`sync.pve_interval_minutes` 与 `liveness.probe_interval_sec`（键、值域与读者都在 `app/jobs.py`）。
本进程每 20 秒重读一次，所以页面那句「修改后即时生效，无需重启服务」**第一次是真的**——
数一存，最迟 20 秒后这一侧就按新的间隔排，不需要谁去重启什么。`app/cron.py` 与
`scheduled_jobs` 那套表达式因此退出运行路径：表结构原地保留（用户 2026-11-03 的规矩：
结构先留着，需要时再清理），代码不再读写。

**判"到没到点"只认库里那一轮流水**：`job_runs` 里这个 key 最近一次开跑的时刻加上周期。
几个细节都是刻意的：
  · 那一栏排除 `skipped`——没抢到锁的那一轮一个包都没发，不该把下一次推后一整周期；
  · 减法在 MySQL 里做（`TIMESTAMPDIFF(..., NOW())`），不拿进程的墙钟去比库里读回来的时刻。
    两边时钟可以差好几分钟，一旦混用就会出现"到点连发两轮"或者"永远不到点"；
  · 起算点取"上次起跑"与"**这一栏周期最后一次被改**"里较新的那一个（`jobs.Gap`）——所以改周期
    等于从改动那一刻重新等一整周期，既不会立刻补发一轮，也不会停在旧周期上；正在跑的那一轮
    不受影响，判据只决定下一轮什么时候发；
  · 库里一行流水都没有时，基准取**本进程启动的那一刻**，而那一刻现在是**库里 `NOW()` 落的**
    （`scheduler_state.started_at`）：以前用的是 `time.monotonic()`，那是进程自己的墙，
    页面算健康时读不到它，两处就各说一套。
所以"把排程进程起来"这件事本身不发任何一个包，第一个动作最早也要等到满一个周期。

**第八十九轮·续多了一只会自己跳的 job**：`__heartbeat__` 每 `jobs.HEARTBEAT_SECONDS` 秒往
`scheduler_state` 那一行写一次"我还活着"。它挂在**独立**的 job 上而不是判到点那一只上——
判到点的一只在同步/探测里同步阻塞（实测一整跳 71 秒，中间三个 tick 被 `max_instances=1` 跳过），
心跳跟着它一起停的话，页面就会在一切正常的时候报故障。用户定的口径是：那颗灯要说的是
**进程活着并且按点在拉任务**，所以 API 那一侧把"心跳新鲜"与每一栏"没迟发"合起来判
（`GET /settings/schedule`，判据同样在 `jobs.py`）。

错过的那些点不补跑。SSH 认证那一轮补回来只是多敲一遍人家机器的门，而今天的结果本来就能由
下一轮给出——所以这是"间隔"语义，不是"时刻表"语义，也就没有 `misfire_grace_time` 那套补偿。

每一轮到点动作都往 `job_runs` 记一行流水，并往 `vm_change_logs` 落两条审计（开跑一条、收尾
一条），记法全在 `jobs.start_run` / `jobs.finish_run` 里，且被 `liveness._probe_round` 与
`ledger.run_sync` 自己调用——**页面点的那一轮与到点发的这一轮走同一只函数**，所以留痕、
单飞、上限都不会分叉。唯一的例外是"没抢到锁"那一档（`skipped`）：定时这一侧必须往流水里补
一行，因为没人看着屏幕；手点那一侧不需要，409 那一句当场就显示在页面上。

**此刻启动这个进程会发生什么**（他还没点头，所以它没在跑）：三个键由迁移 0041 种下
10 分钟 / 60 秒 / 10 秒，`job_runs` 目前 0 行，所以进程起来之后——
  · 满 60 秒：向**全部登记过口令的机器**发一轮 SSH 认证（对方机器留 auth 日志与 last login）；
  · 满 10 分钟：跑一轮台账同步（对 PVE 只有 GET，加换票据那一次 POST）。
要它什么都别动，就是别启动这个进程——这一版没有开关可以关，这是唯一的出口，也是运维把住
"要不要让平台自己动"这件事的那一道门。
"""
from __future__ import annotations

import os
import signal
import sys
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pymysql
from apscheduler.schedulers.blocking import BlockingScheduler

from . import recycle_worker, instance_worker, jobs, ledger, liveness, notification_inbox, resource_metrics, service_tickets
from .config import settings
from .db import session
from .logger import get_logger, setup_logging, set_batch
from .oplog import new_batch

log = get_logger("scheduler")

# 判到点的间隔、心跳间隔、容差、`PERIODIC` 全在 `app/jobs.py`：那颗「运行正常」是 API 进程算的，
# 它必须和这里决定发不发用的是同一份数，所以这里一个常量都不留。
TICK_SECONDS = jobs.TICK_SECONDS
# 流水里"谁跑的"这一栏。它同时进 `job_runs.actor` 与审计那一行，于是排查时一眼能分出
# 这一轮是人点的还是到点的。
SCHED_ACTOR = "scheduler"

# 本进程在库里的启动时刻：`job_runs` 空表时的起算基准。`main()` 里由 `mark_process_start` 填，
# 填的是**回读库里那一列**得到的 `NOW()`（不是进程自己的墙钟）。
# 第八十九轮·续之前这一档用的是 `time.monotonic()`：那只钟不在库里、也不在任何表里，
# 于是"页面显示的基准"与"发牌用的基准"是两套时刻，正是这次要收掉的。
_STARTED_AT: object = None

# 每一栏的周期读哪个键，见 `jobs.PERIODIC`。这里只补上"到点做什么"：
# 登记的清单只认那张表，`jobs.PERIODIC` 里有 key、这里没有 handler，那个周期就是假的——
# 页面上摆着一栏会动的数，到点却什么都不做。所以两者必须一起加。


# ------------------------------------------------------------------ 各任务到点要做的事

def _run_sync() -> None:
    """到点同步一轮台账。对 PVE 只做 GET（加换票据那一次 POST），写的是自己的库。"""
    ledger.run_sync(SCHED_ACTOR, "schedule")


def _run_liveness() -> None:
    """到点探一轮存活：全站所有登记过口令的机器，与页面上那颗按钮同一只 `_probe_round`。

    这一轮对真实 VM 发的是 **SSH 认证**（不下命令、不开 channel，`app/probe.py` 第一段就钉着
    这条），对方机器上会留 auth 日志与 last login。零操作不等于零痕迹——这一条向他交代过，
    并且是"要不要启动这个进程"由他点头的理由。
    """
    user = {"username": SCHED_ACTOR}
    liveness._probe_round(liveness.ProbeReq(vm_id=None), user, fired_by="schedule")


# 登记的清单只认这张表：`PERIODIC` 里有 key、这里没有 handler，那个周期就是假的——
# 页面上摆着一栏会动的数，到点却什么都不做。所以两者必须一起加。
HANDLERS = {
    jobs.JOB_SYNC: _run_sync,
    jobs.JOB_LIVENESS: _run_liveness,
}


# ------------------------------------------------------------------ 到点判断


def _fire_if_due(job_key: str, period_key: str, unit_sec: int) -> bool:
    """这一栏到点了就发一轮，没到就什么都不做。返回这一 tick 有没有发出去。

    判据整个搬进了 `jobs.schedule_gap`——页面那颗灯算的是同一只函数，两边不可能再各说一套。
    周期读不出（那一行被删了，或库里是值域外的数）时**不按上一份继续跑**，也不按默认档跑：
    后者等于拿一个界面上没有的数去敲真实机器的门。这种情况只在理由第一次出现时记一条日志，
    否则一个 60 秒的周期就会每 20 秒往日志里写一句同样的话。
    """
    with session() as conn:
        with conn.cursor() as cur:
            gap = jobs.schedule_gap(cur, job_key, period_key, unit_sec, _STARTED_AT)
    if gap is None:
        tag = f"noval:{job_key}"
        if tag not in _said:
            _said.add(tag)
            log.warning("job_skipped job=%s reason=missing_setting setting_key=%s",
                        job_key, period_key)
        return False
    _said.discard(f"noval:{job_key}")
    if not gap.due:
        return False
    if gap.last_start is None:
        # 库里从来没跑过，而进程已经起来了很久：这一轮是**本进程的第一轮**，说一声再发
        log.info("job_first_run job=%s waited_sec=%d span_sec=%d",
                 job_key, gap.waited, gap.span_sec)
    # 到点了就发：这一句在起跑**之前**打，因为起跑可能就是几分钟——排查时那句"到点"必须在
    log.info("job_due job=%s waited_sec=%d span_sec=%d base_at=%s",
             job_key, gap.waited, gap.span_sec, gap.base_at)
    HANDLERS[job_key]()
    return True


# 同一个理由只在**变成这个理由时**说一次（`_fire_if_due` 里用）。tick 每 20 秒一轮，
# 一句"配置读不出"每 20 秒重复一遍，三天就是 1.3 万行日志，那种日志等于没有日志。
_said: set[str] = set()


def _tick() -> None:
    """一次 tick：按 `jobs.PERIODIC` 的顺序逐栏判到点。

    这一只 job **会**被跑着的任务堵住（同步 + 探测连着跑实测 71 秒），那是刻意的；
    它堵不住心跳，因为 `__heartbeat__` 是另一只 job（见 `_beat` 上面那段）。

    同步一轮放在探测之前，只有"两个都到点"的那一次才相关——同步先跑，探测拿到的电源快照
    就是新的。串行跑（不开线程）是刻意的：一轮探测最长约 30 秒，跑的时候正好下一个 tick 到，
    APScheduler 会因 `max_instances=1` 跳过那一 tick，而"到没到点"是库里算的，跳过的 tick
    既不会丢轮次也不会补发。
    """
    set_batch(new_batch())
    for job_key, period_key, unit_sec in jobs.PERIODIC:
        try:
            _fire_if_due(job_key, period_key, unit_sec)
        except jobs.Busy:
            # handler 里面已经记过 `skipped` 并换成了 409，走到这里的只有漏网的那一种
            log.info("job_lock_busy job=%s", job_key)
        except Exception as exc:  # noqa: BLE001 - 一栏失败不许把心跳带下去
            # 这行是这一整个进程唯一会"吞掉"异常的地方，所以必须留字：探测挂了而心跳继续跳，
            # 界面上一切正常，只有这里写着为什么几小时没有新结论。
            log.warning("job_failed job=%s err=%s", job_key, exc)


def _notification_tick() -> None:
    """收件箱的唯一后台写入口：产生/恢复事件、排未认领催办、投递待发邮件。

    这条独立 job 不挂在同步或 SSH 探测的同步调用链上，避免 SMTP 的网络等待拖慢资产采集。
    未启动排程器时不会偷偷从 API GET 里发信；事件与邮件队列会留在库里，排程恢复后继续处理。
    """
    set_batch(new_batch())
    try:
        created = notification_inbox.reconcile()
        notification_inbox.prepare_reminders()
        if created:
            log.info("notification_tick_done created=%d", created)
    except Exception as exc:  # noqa: BLE001 - 不能让通知失败拖垮心跳/采集
        log.warning("notification_tick_failed err=%s", exc)


def _mail_tick() -> None:
    try:
        notification_inbox.pump_mail_queue()
    except Exception as exc:
        log.exception("notification_mail_tick_failed err=%s", exc)


def _resource_tick() -> None:
    try:
        resource_metrics.collect_once()
    except Exception as exc:
        log.exception("resource_collection_failed err=%s", exc)


def build() -> BlockingScheduler:
    missing = [k for k, _, _ in jobs.PERIODIC if k not in HANDLERS]
    if missing:
        # 登记了周期却没有 handler = 页面上有一栏会动的数，到点什么都不做。宁可不启动。
        raise ValueError(f"这些任务有周期没有 handler：{', '.join(missing)}")
    scheduler = BlockingScheduler(timezone=settings.scheduler_tz)
    # 执行器调用任务函数时**一个参数都不给**（`check_callable_args` 会当场把它顶成 ValueError），
    # 所以这一句用的是无参的 `_tick`；时区那一栏对"间隔"没有影响，留着是因为日志里的时刻
    # 要和库里 `NOW()` 落的那一份读得通。
    scheduler.add_job(_tick, trigger="interval", seconds=TICK_SECONDS,
                      id="__tick__", name="按周期判到点",
                      coalesce=True, max_instances=1)
    # 心跳必须是**另一只 job**：判到点的那一只在同步/探测里同步阻塞（实测一整跳 71 秒），
    # 挂在那上面的心跳会在一切正常的时候停跳一分钟。两只 job 共用默认线程池
    # （`max_workers=10`），`max_instances` 各按各的算，所以这一只跳得动。
    scheduler.add_job(jobs.beat, trigger="interval", seconds=jobs.HEARTBEAT_SECONDS,
                      id="__heartbeat__", name="排程进程心跳",
                      coalesce=True, max_instances=1)
    scheduler.add_job(_notification_tick, trigger="interval", seconds=60,
                      id="__notification_inbox__", name="通知事件与投递", coalesce=True,
                      max_instances=1)
    scheduler.add_job(recycle_worker.run_due, trigger="interval", seconds=3,
                      id="instance_recycle", name="虚拟机回收", max_instances=1, coalesce=True)
    scheduler.add_job(instance_worker.run_due, trigger="interval", seconds=3,
                      id="instance_creation", max_instances=1, coalesce=True)
    scheduler.add_job(service_tickets.assess_due, trigger="interval", seconds=3,
                      id="__ticket_assessments__", name="虚拟机工单资源评估", coalesce=True,
                      max_instances=1)
    scheduler.add_job(_mail_tick, trigger="interval", seconds=5,
                      id="__notification_mail__", name="邮件队列投递", coalesce=True,
                      max_instances=1)
    # Align five-minute samples to the clock so a 10:50 point is not collected at 10:53.
    scheduler.add_job(_resource_tick, trigger="cron", minute="*/5", second=3,
                      id="__resource_metrics__", name="资源指标采样", coalesce=True,
                      max_instances=1)
    return scheduler


# 库可能还没建好就该轮到这个进程（容器里 supervisord 同时拉起 API 与排程；升级时 API 可能
# 正在补列/建表）。结构化错误等一等再试，别把一次启动竞速打成一条 traceback：
#   1146 表不存在 / 1054 列不存在 / 2003 连不上 / 2006 连接被掐 / 2013 连接超时 / 1040 连接数满
_DB_WAIT_SECONDS = 120
_DB_BLOCK_CODES = {1146, 1054, 2003, 2006, 2013, 1040}


def _mark_process_start():
    deadline = time.time() + _DB_WAIT_SECONDS
    while True:
        try:
            return jobs.mark_process_start()
        except pymysql.err.MySQLError as e:
            code = e.args[0] if e.args else None
            if code not in _DB_BLOCK_CODES or time.time() > deadline:
                raise
            log.warning("schema_not_ready retry_in_sec=3 code=%s err=%s", code, e)
            time.sleep(3)


def main() -> int:
    global _STARTED_AT
    setup_logging()
    try:
        ZoneInfo(settings.scheduler_tz)
    except ZoneInfoNotFoundError:
        # 这一句第八十五轮从 `app/cron.py` 搬了过来：那一本表达式已经退出运行路径，但"时区
        # 名写错就一句话说明白、不许悄悄按 UTC 跑"这条纪律得跟着唯一读者走。
        log.error("invalid_timezone tz=%s hint=check_env_SCHEDULER_TZ",
                  settings.scheduler_tz)
        return 2
    # 先在库里落"我从这一刻起在排程"，再拿这一刻去清上一任留下的僵尸流水：顺序反了就会拿
    # 一个不存在的基准去判"哪几行比我老"。
    _STARTED_AT = _mark_process_start()
    reaped = jobs.reap_stale_runs(_STARTED_AT)
    if reaped:
        log.warning("stale_runs_reaped count=%d run_ids=%s",
                    len(reaped), ",".join(str(i) for i in reaped))
    scheduler = build()
    with session() as conn:
        with conn.cursor() as cur:
            got = jobs.int_settings(cur)
    log.info("scheduler_started tz=%s pid=%s started_at=%s sync_interval_min=%s "
             "probe_interval_sec=%s timeout_sec=%s tick_sec=%d heartbeat_sec=%d "
             "heartbeat_stale_sec=%d",
             settings.scheduler_tz, os.getpid(), _STARTED_AT,
             got[jobs.SYNC_MIN_KEY], got[jobs.PROBE_SEC_KEY],
             got[jobs.TIMEOUT_SEC_KEY], TICK_SECONDS, jobs.HEARTBEAT_SECONDS,
             jobs.HEARTBEAT_STALE_SEC)
    if got[jobs.SYNC_MIN_KEY] is None and got[jobs.PROBE_SEC_KEY] is None:
        # 这句话是本进程的诚实性所在：两栏周期都没有可用的值，那就真的什么都不会自己跑，
        # 别让它安静地待在那里被当成"排程器在跑了"。配置缺失导致整个排程失效，提升为 error。
        log.error("scheduler_disabled reason=no_interval_configured "
                  "hint=save_settings_page_sync_and_probe")

    def _stop(signo, _frame):
        log.info("scheduler_stopping signal=%s", signo)
        scheduler.shutdown(wait=True)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError, AttributeError):
            pass    # Windows 上 SIGTERM 送不到；开发机上 Ctrl+C 走 SIGINT 就够了

    scheduler.start()      # 阻塞；shutdown 之后返回
    log.info("scheduler_stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
