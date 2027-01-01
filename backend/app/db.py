"""数据库连接池与 SQL 脚本执行工具。"""
from __future__ import annotations

import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, LifoQueue

import pymysql
from pymysql.cursors import DictCursor

from .config import settings
from .logger import get_logger

log = get_logger("db")

SQL_DIR = Path(__file__).resolve().parent.parent / "sql"
SCHEMA_FILE = SQL_DIR / "01_schema.sql"
SEED_FILE = SQL_DIR / "02_seed.sql"

# 初始化时必须存在的表（缺一即判定数据库不完整）
RECYCLE_TABLES = {"service_recycle_runs", "vm_archive", "vm_archive_history"}
EXPECTED_TABLES = RECYCLE_TABLES | {
    "teams", "users", "projects", "project_members", "pve_hosts", "vms", "vm_ips", "vm_credentials", "vm_change_logs",
    "liveness_checks", "network_segments", "ip_scan_results", "recycle_items",
    "notifications", "system_settings", "nav_menus", "user_preferences", "reminder_reads",
    "notification_reads", "notification_events", "notification_recipients", "notification_deliveries", "notification_actions",
    "hw_probe_logs", "scan_schedules", "scan_schedule_segments", "segment_ip_overrides",
    "scheduled_jobs", "scheduled_job_segments", "job_runs", "email_logs", "scheduler_state",
    "node_storage_focus", "system_templates", "service_workflow_config",
    "db_meta",
}


def connect(with_db: bool = True):
    kwargs = settings.db_name_arg if with_db else settings.db_connect_args
    return pymysql.connect(cursorclass=DictCursor, **kwargs)


# 空闲超过该时长的连接取出时先探活，防止 wait_timeout 之后把死连接交出去；
# 保活线程每轮刷新时间戳，正常情况走不到这里，只作兜底。
_PING_AFTER_IDLE = 90.0
# 超过该时长的空闲连接直接丢弃，避免长期占着服务端的连接额度
_IDLE_TTL = 600.0
# 空闲连接保活间隔
_KEEPALIVE_INTERVAL = 60.0


class Pool:
    """按需增长、用完归还的线程安全连接池。

    到 MySQL 的握手要几百毫秒，请求级新建连接会把每个接口拖到秒级，所以连接必须复用。
    """

    def __init__(self, max_size: int) -> None:
        self._max = max(1, max_size)
        self._idle: LifoQueue = LifoQueue()
        self._lock = threading.Lock()
        self._created = 0

    def _new(self):
        started = time.perf_counter()
        conn = connect()
        ms = (time.perf_counter() - started) * 1000
        log.info("db_connection_created handshake_ms=%.0f pool=%d/%d", ms, self._created, self._max)
        return conn

    def _drop(self, conn) -> None:
        with self._lock:
            self._created -= 1
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - 丢弃死连接时的失败无需上抛
            pass

    def _usable(self, conn, idle_since: float) -> bool:
        age = time.monotonic() - idle_since
        if age > _IDLE_TTL:
            self._drop(conn)
            return False
        if age > _PING_AFTER_IDLE:
            try:
                conn.ping(reconnect=True)
            except Exception:  # noqa: BLE001
                log.warning("db_connection_ping_failed action=recreated")
                self._drop(conn)
                return False
        return True

    def acquire(self, timeout: float = 10.0):
        deadline = time.monotonic() + timeout
        while True:
            try:
                idle_since, conn = self._idle.get_nowait()
            except Empty:
                pass
            else:
                if self._usable(conn, idle_since):
                    return conn
                continue
            with self._lock:
                room = self._created < self._max
                if room:
                    self._created += 1
            if room:
                try:
                    return self._new()
                except Exception:
                    with self._lock:
                        self._created -= 1
                    raise
            try:
                idle_since, conn = self._idle.get(timeout=max(0.05, deadline - time.monotonic()))
            except Empty:
                raise TimeoutError(
                    f"数据库连接池已满（{self._max} 条），等待 {timeout} 秒超时") from None
            if self._usable(conn, idle_since):
                return conn

    def release(self, conn, broken: bool = False) -> None:
        if broken:
            self._drop(conn)
            return
        self._idle.put((time.monotonic(), conn))

    def keepalive(self) -> int:
        """空闲连接整轮探活：活着续期放回，死了丢弃（下次要用时自动重建）。"""
        drained = []
        while True:
            try:
                drained.append(self._idle.get_nowait())
            except Empty:
                break
        alive = 0
        for _, conn in drained:
            try:
                conn.ping(reconnect=True)
            except Exception:  # noqa: BLE001 - 服务端可能已回收，丢弃即可
                log.info("db_idle_connection_dead action=dropped")
                self._drop(conn)
            else:
                self._idle.put((time.monotonic(), conn))
                alive += 1
        return alive

    def stats(self) -> dict:
        return {"max": self._max, "created": self._created, "idle": self._idle.qsize()}

    @property
    def max_size(self) -> int:
        return self._max


_pool = Pool(settings.db_pool_size)


@contextmanager
def session():
    """借一条连接给一次请求：正常结束提交，异常回滚。

    归还前必须结束事务——autocommit 关闭时快照会一直带着，下一个借用者会读到旧数据。
    回滚都失败说明连接本身已经断了，丢弃不回收。
    """
    conn = _pool.acquire()
    try:
        yield conn
    except Exception:
        try:
            conn.rollback()
            _pool.release(conn)
        except Exception:  # noqa: BLE001 - 已有一个异常在往外走，这里只处理连接回收
            log.warning("db_rollback_failed action=connection_dropped", exc_info=True)
            _pool.release(conn, broken=True)
        raise
    try:
        conn.commit()
    except Exception:  # noqa: BLE001
        log.error("db_commit_failed action=connection_dropped", exc_info=True)
        _pool.release(conn, broken=True)
        raise
    _pool.release(conn)


def warm_pool(count: int = 4) -> None:
    """启动时预建若干连接，让第一个请求不必替程序付握手时间。

    必须一次借出多条再统一归还：借一条还一条会被自己刚放回去的那条复用，池子长不起来。
    """
    held = []
    try:
        for _ in range(min(count, _pool.max_size)):
            held.append(_pool.acquire())
    except Exception:  # noqa: BLE001 - 预热失败不阻断启动，请求路径会自行重连
        log.warning("db_pool_warmup_failed action=lazy_connect_on_first_request", exc_info=True)
    finally:
        for conn in held:
            _pool.release(conn)
    if held:
        log.info("db_pool_warmup_done stats=%s", _pool.stats())


def start_keepalive(interval: float = _KEEPALIVE_INTERVAL) -> threading.Thread:
    """后台定期给空闲连接续期。

    运维页面是"点一下看一会儿"的节奏，隔几分钟再操作不该重新付握手钱；
    服务端 wait_timeout 是 8 小时，真正需要防的是中途断链，探活一次几十毫秒。
    """
    def loop() -> None:
        while True:
            time.sleep(interval)
            try:
                n = _pool.keepalive()
                log.debug("db_pool_keepalive_tick alive_count=%d", n)
            except Exception:  # noqa: BLE001 - 保活线程不能因单次异常退出
                log.warning("db_pool_keepalive_error", exc_info=True)

    t = threading.Thread(target=loop, name="db-pool-keepalive", daemon=True)
    t.start()
    return t


def list_tables(conn) -> set[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT TABLE_NAME AS t FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'",
            (settings.db_name,),
        )
        return {row["t"] for row in cur.fetchall()}


def _split_statements(sql_text: str) -> list[str]:
    """去掉 -- 注释行后按分号切分；seed/schema 中字符串均不含分号。"""
    no_comments = "\n".join(
        line for line in sql_text.splitlines() if not line.strip().startswith("--")
    )
    return [s.strip() for s in no_comments.split(";") if s.strip()]


def run_sql_file(conn, path: Path) -> int:
    stmts = _split_statements(path.read_text(encoding="utf-8"))
    with conn.cursor() as cur:
        for stmt in stmts:
            cur.execute(stmt)
    conn.commit()
    return len(stmts)


def server_version(conn) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT VERSION() AS v")
        return cur.fetchone()["v"]


def get_meta(conn, key: str) -> str | None:
    with conn.cursor() as cur:
        cur.execute("SELECT meta_value AS v FROM db_meta WHERE meta_key = %s", (key,))
        row = cur.fetchone()
        return row["v"] if row else None
