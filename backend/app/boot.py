"""容器启动前的两道闸：先合成密钥，再把库状态修到「应用能自己接下去」的那一格。

为什么要这一步（2026-11-23 那次「删了容器也起不来」的根因）：
MySQL 的 DDL 不是事务性的，首次初始化（30 张表 + 种子）如果在中途被打断，库里会留下
「表建了一半」的现场。`init_db.ensure_ready` 对此的口径是「拒绝启动以免破坏数据」——
那句判断本身没错，但后果是：容器删了重建没用、换口令没用，现场在数据卷里，永远停在那一格。

这里补的那一步只做加法：**仅当 `db_meta` 里没有任何初始化痕迹**（= 这一次初始化从来没跑完过）
时，把 schema/seed 原地回放一遍，只跳过「对象已经存在」这一类错误，一行数据都不删。
一旦 `db_meta` 里有记录（= 这是一次跑完过的库），仍然交回原来的口径：不动它，只说缺哪几张表。

空库同样在这一层建完再放行：supervisord 同时拉起 API 与排程两个进程，排程起来第一件事就是
写 `scheduler_state`；等 API 首启建表的话，两个进程会抢跑，排程撞 1146 崩一次（2026-11-27
服务器首次部署的日志）。boot 先建好，两边起来时库已是完整结构。

另外三件启动期常见死因也在这里翻成中文：
  · MySQL 尚未就绪        → 等，最多 180 秒
  · 1045 账号口令对不上   → 数据卷是上一套 DB_PASSWORD 初始化的，给出两条出路
  · 1049 库还不存在       → 交给应用首启建库

用法：  python -m app.boot                      # 只在容器 entrypoint 里调用
        python -m app.boot --secrets /data/secrets.env
"""
from __future__ import annotations

import os
import secrets
import sys
import time

import pymysql

from .config import settings
from .db import (
    EXPECTED_TABLES,
    SCHEMA_FILE,
    SEED_FILE,
    _split_statements,
    connect,
    get_meta,
    list_tables,
)
from .init_db import SCHEMA_VERSION, prepare_builtin
from .logger import get_logger
from .migrate import mark_all_applied, record_schema_fingerprint, run_migrations

log = get_logger("boot")

WAIT_SECONDS = 180
# 连不上/连接被掐/连满了：都是「MySQL 还没好」，等着就是
_RETRY_CODES = {2003, 2005, 2006, 2013, 1040}
# 回放 schema 时这几个错误码的意思是「这个对象已经在了」：
# 1050 表已存在 / 1060 列重复 / 1061 索引重名 / 1091 要删的东西不存在 / 1826 外键约束重名
_EXISTS_CODES = {1050, 1060, 1061, 1091, 1826}


def _write_secrets(path: str) -> None:
    """没有就生成一份并落到卷里；环境里给了就永远以环境为准（迁旧库时靠这个覆盖）。"""
    from cryptography.fernet import Fernet

    have: dict[str, str] = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                have[k.strip()] = v.strip()

    makers = {
        "JWT_SECRET": lambda: secrets.token_hex(32),
        "PVE_ENC_KEY": lambda: Fernet.generate_key().decode(),
    }
    out: dict[str, str] = {}
    for key, make in makers.items():
        if (os.environ.get(key) or "").strip():
            out[key] = os.environ[key].strip()
        elif have.get(key):
            out[key] = have[key]
        else:
            out[key] = make()
            log.warning("secret_generated key=%s path=%s note=persisted_in_volume", key, path)

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("# 由容器启动脚本生成，请勿手工编辑\n")
        for k, v in out.items():
            f.write(f"{k}={v}\n")
    os.chmod(path, 0o600)


def _connect():
    """等到 MySQL 能连上为止；连上时返回连接，库不存在返回 None。"""
    deadline = time.time() + WAIT_SECONDS
    while True:
        try:
            return connect(with_db=True)
        except pymysql.err.OperationalError as e:
            code = e.args[0] if e.args else None
            if code == 1045:
                log.critical(
                    "mysql_auth_failed code=1045 user=%s hint=password_mismatch_with_data_dir "
                    "action=restore_original_DB_PASSWORD_or_wipe_./data/mysql_to_discard_data",
                    settings.db_user,
                )
                sys.exit(3)
            if code == 1049:
                return None
            if code not in _RETRY_CODES:
                raise
            if time.time() > deadline:
                log.critical("mysql_wait_timeout waited_sec=%s host=%s:%s err=%s",
                             WAIT_SECONDS, settings.db_host, settings.db_port, e)
                sys.exit(2)
            log.warning("mysql_not_ready retry_in_sec=3 err=%s", e)
            time.sleep(3)


def _meta(conn, key: str) -> str | None:
    """db_meta 可能还没建出来（初始化正好停在它之前），那就当没有记录。"""
    try:
        return get_meta(conn, key)
    except pymysql.err.ProgrammingError:
        return None


def _replay(conn) -> bool:
    """回放 schema + seed；只加缺的东西，遇到「已经存在」跳过，其余错误原样报出来。"""
    for path in (SCHEMA_FILE, SEED_FILE):
        log.info("schema_replay_start file=%s", path.name)
        for stmt in _split_statements(path.read_text(encoding="utf-8")):
            try:
                with conn.cursor() as cur:
                    cur.execute(stmt)
                conn.commit()
            except pymysql.err.MySQLError as e:
                conn.rollback()
                code = e.args[0] if e.args else None
                if code in _EXISTS_CODES:
                    continue
                log.critical("schema_replay_failed file=%s code=%s err=%s", path.name, code, e)
                return False
    return True


def _adopt_schema_built(conn) -> None:
    """老部署的库可能没留 schema 指纹：表齐 + 由初始化脚本建出 ⇒ 结构与当前 schema.sql 同版。

    这类库如果放任 API 去 run_migrations，会逐条重放「给老表补列」的历史迁移——例如
    0028 `ADD COLUMN segment_id … AFTER scope`，而全新库里没有 scope 列，直接 1054。
    只认初始化脚本自己落的标记（app.init_db / app.boot），迁移链升上来的库不动。
    """
    marker = _meta(conn, "initialized_by")
    if not marker:
        return
    version = _meta(conn, "schema_version")
    by_boot = marker == "app.boot" and version is None
    by_init = marker == "app.init_db" and version == SCHEMA_VERSION
    if not (by_boot or by_init):
        return
    n = mark_all_applied(conn)
    record_schema_fingerprint(conn)
    log.warning(
        "migrations_adopted initialized_by=%s schema_version=%s applied_count=%d "
        "note=marked_applied_not_replayed",
        marker, version or "-", n,
    )


def main() -> int:
    if "--secrets" in sys.argv:
        _write_secrets(sys.argv[sys.argv.index("--secrets") + 1])
        return 0

    # 这一行是给部署时看的：容器实际连的库就是这里打印的这台，别靠印象
    log.info("boot_target_db host=%s:%s db=%s user=%s",
             settings.db_host, settings.db_port, settings.db_name, settings.db_user)

    conn = _connect()
    if conn is None:
        log.warning(
            "db_not_exist db=%s action=deferred_to_app_first_boot",
            settings.db_name,
        )
        return 0
    try:
        tables = list_tables(conn)
        missing = EXPECTED_TABLES - tables
        if not missing:
            log.info("schema_complete table_count=%d", len(tables))
            # 建表和后续 ALTER / 归档并非一次提交。升级中断时按迁移记录继续，
            # 不能仅凭三张表存在就把尚未执行的数据迁移标为完成。
            if _meta(conn, "migration:0074_instance_creation") and not _meta(conn, "migration:0082_bind_builtin_services"):
                run_migrations(conn)
            else:
                _adopt_schema_built(conn)
            return 0

        marker = _meta(conn, "initialized_by")
        if marker:
            # 这是升级路径：新版本把一张新表加进 EXPECTED_TABLES、而那张表只由迁移创建。
            # 开发机上的正确顺序是「先 migrate 再重启」，容器里就由这里替你做，然后复核。
            log.info(
                "schema_upgrade_check initialized_by=%s missing_count=%d action=run_migrations",
                marker, len(missing),
            )
            run_migrations(conn)
            remaining = EXPECTED_TABLES - list_tables(conn)
            if remaining:
                log.critical(
                    "schema_still_incomplete_after_migrations missing_count=%d tables=%s "
                    "action=backup_./data/mysql_then_run_python_-m_app.init_db_--check",
                    len(remaining), ", ".join(sorted(remaining)),
                )
                return 5
            log.info("schema_complete_after_migrations table_count=%d", len(tables) + len(missing))
            return 0

        if not tables:
            # 空库也在这一层建：supervisord 会同时拉起 API 与排程两个进程，排程第一件事
            # 就是写 `scheduler_state`。以前空库直接 return 0 交给 API 首启建表，两个进程
            # 一起跑，排程先到就会撞 1146（表不存在）崩一次——首启日志里那条 traceback。
            log.info("db_empty table_count=0 action=build_schema_and_seed_before_handoff")
        else:
            log.warning(
                "init_interrupted_detected missing_count=%d action=replay_schema_and_seed "
                "note=no_data_deleted", len(missing),
            )
        if not _replay(conn):
            return 5

        missing = EXPECTED_TABLES - list_tables(conn)
        if missing:
            log.critical("schema_still_incomplete_after_replay missing_count=%d tables=%s",
                         len(missing), ", ".join(sorted(missing)))
            return 5

        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO db_meta (meta_key, meta_value) VALUES ('initialized_by', 'app.boot') "
                "ON DUPLICATE KEY UPDATE meta_value = VALUES(meta_value)"
            )
        conn.commit()
        prepare_builtin(conn)
        # 回放用的是当前 schema.sql，库此刻就是这一版；历史迁移（给老表补列的）逐条重放
        # 只会撞「列不存在」，登记为已应用即可。
        mark_all_applied(conn)
        record_schema_fingerprint(conn)
        log.info("schema_ready table_count=%d note=migrations_marked_applied_not_replayed",
                 len(EXPECTED_TABLES))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
