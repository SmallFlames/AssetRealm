"""
资界 AssetRealm 后端启动自检 / 首次运行初始化。

流程：
  1. 连接 MySQL（先不带库，探测库是否存在，不存在则创建）
  2. 读取现有表集合
  3. 判定：
     - 空库            -> 执行 schema + seed，创建默认管理员，写 db_meta，标记首次初始化
     - 表齐全          -> 跳过（幂等），仅记录日志
     - 部分表存在缺失  -> 判定不完整，中止并告警（不破坏性建表，交人工决策）
  4. 全程写日志（控制台 + logs/assetrealm.log）

用法：  python -m app.init_db            # 执行自检/初始化
        python -m app.init_db --check    # 只检测不改动，返回码标识状态
"""
from __future__ import annotations

import sys

import bcrypt

from .config import settings
from .db import (
    EXPECTED_TABLES, RECYCLE_TABLES,
    SCHEMA_FILE,
    SEED_FILE,
    connect,
    get_meta,
    list_tables,
    run_sql_file,
    server_version,
)
from .logger import get_logger
from .migrate import mark_all_applied, record_schema_fingerprint, run_migrations

log = get_logger("init_db")

SCHEMA_VERSION = "1.47"


def ensure_database() -> None:
    """确保目标库存在，不存在则创建（utf8mb4）。"""
    conn = connect(with_db=False)
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW DATABASES LIKE %s", (settings.db_name,))
            if cur.fetchone():
                log.info("database_exists db=%s", settings.db_name)
                return
            if "--check" in sys.argv:
                log.error("database_missing db=%s mode=check_only_no_create", settings.db_name)
                sys.exit(3)
            log.warning("database_creating db=%s", settings.db_name)
            cur.execute(
                f"CREATE DATABASE `{settings.db_name}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        conn.commit()
        log.info("database_created db=%s", settings.db_name)
    finally:
        conn.close()


def create_admin(conn, team_id: int | None = None) -> int:
    """内置管理员：缺失则按 .env 建号；已存在只固定身份并补空白，绝不覆盖已有密码。"""
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM users WHERE username = %s", (settings.admin_user,))
        row = cur.fetchone()
        if row:
            # 姓名/邮箱/团队只填空值，用户改过的保留；password_hash 不在语句里
            cur.execute(
                "UPDATE users SET pinned = 1, role = 'admin', status = 1, "
                "  display_name = IFNULL(NULLIF(display_name, ''), %s), "
                "  email = IF(email IS NULL OR email = '', %s, email), "
                "  team_id = IFNULL(team_id, %s) "
                "WHERE id = %s",
                (settings.admin_display_name, settings.admin_email, team_id, row["id"]),
            )
            admin_id = row["id"]
            log.info("builtin_admin_pinned account=%s id=%s password=unchanged", settings.admin_user, admin_id)
        else:
            if not settings.admin_password.strip():
                raise RuntimeError("首次创建管理员账号时必须设置 ADMIN_PASSWORD")
            pw_hash = bcrypt.hashpw(settings.admin_password.encode(), bcrypt.gensalt()).decode()
            cur.execute(
                "INSERT INTO users (username, display_name, email, password_hash, role, team_id, status, pinned) "
                "VALUES (%s, %s, %s, %s, 'admin', %s, 1, 1)",
                (settings.admin_user, settings.admin_display_name, settings.admin_email, pw_hash, team_id),
            )
            admin_id = cur.lastrowid
            log.warning("builtin_admin_created account=%s action=change_password_after_first_login",
                        settings.admin_user)
    conn.commit()
    return admin_id


def ensure_builtin_team(conn) -> int:
    """内置团队固定在清单首行：缺失则创建，存在则打标记并置为启用。"""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO teams (name, note, status, pinned) VALUES (%s, %s, 1, 1) "
            "ON DUPLICATE KEY UPDATE pinned = 1, status = 1, "
            "  note = IFNULL(NULLIF(note, ''), VALUES(note))",
            (settings.builtin_team, "系统内置团队，不可停用或删除"),
        )
        # 同名团队可能本就存在（如历史数据里的「系统管理组」），ON DUPLICATE 已就地转正
        cur.execute("SELECT id FROM teams WHERE name = %s", (settings.builtin_team,))
        team_id = cur.fetchone()["id"]
    conn.commit()
    log.info("builtin_team_pinned name=%s id=%s", settings.builtin_team, team_id)
    return team_id


def ensure_builtin_leader(conn, team_id: int, admin_id: int) -> None:
    """内置团队负责人默认指向内置管理员，仅在未设置时写入，管理员手工改过就保留。"""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE teams SET leader_user_id = %s WHERE id = %s AND leader_user_id IS NULL",
            (admin_id, team_id),
        )
    conn.commit()


def prepare_builtin(conn) -> None:
    """内置团队 + 内置管理员 + 负责人指向，每次启动都执行（幂等）。

    顺序不能换：teams 建表早于 users，负责人是外键，只能先有账号再回填。
    """
    team_id = ensure_builtin_team(conn)
    ensure_builtin_leader(conn, team_id, create_admin(conn, team_id))


def initialize(conn) -> None:
    log.info("db_init_start reason=empty_database")
    n1 = run_sql_file(conn, SCHEMA_FILE)
    log.info("schema_applied stmt_count=%d file=%s", n1, SCHEMA_FILE.name)
    n2 = run_sql_file(conn, SEED_FILE)
    log.info("seed_applied stmt_count=%d file=%s", n2, SEED_FILE.name)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO db_meta (meta_key, meta_value) VALUES "
            "('schema_version', %s), ('initialized_by', 'app.init_db') "
            "ON DUPLICATE KEY UPDATE meta_value = VALUES(meta_value)",
            (SCHEMA_VERSION,),
        )
    conn.commit()
    prepare_builtin(conn)
    # 这个库就是照当前 schema.sql 建的，历史迁移（给老库补列的）一条都不该重放；
    # 登记成已应用并打指纹，之后每次启动 run_migrations 都会在这里短路。
    n = mark_all_applied(conn)
    record_schema_fingerprint(conn)
    log.info("db_init_done migrations_marked_applied=%d", n)


def verify(conn) -> bool:
    tables = list_tables(conn)
    missing = EXPECTED_TABLES - tables
    if missing:
        log.error("schema_incomplete missing_count=%d tables=%s", len(missing), ", ".join(sorted(missing)))
        return False
    log.info(
        "schema_verified expected_count=%d actual_count=%d schema_version=%s",
        len(EXPECTED_TABLES), len(tables), get_meta(conn, "schema_version") or "-",
    )
    return True


def _can_upgrade_recycle(conn, tables: set[str]) -> bool:
    missing = EXPECTED_TABLES - tables
    return bool(missing and missing <= RECYCLE_TABLES and
                get_meta(conn, "migration:0074_instance_creation") and
                not get_meta(conn, "migration:0081_archive_recycled"))


def ensure_ready() -> None:
    """应用启动时自检：空库自动初始化；表不全则报错拒绝启动（不破坏数据）。"""
    log.info("startup_check_begin target=%s:%s/%s", settings.db_host, settings.db_port, settings.db_name)
    ensure_database()
    conn = connect(with_db=True)
    try:
        log.info("mysql_version version=%s", server_version(conn))
        tables = list_tables(conn)
        if len(tables) == 0:
            initialize(conn)
        elif _can_upgrade_recycle(conn,tables):
            run_migrations(conn)
            if not verify(conn):
                raise RuntimeError("回收归档表不完整，请检查迁移记录")
            prepare_builtin(conn)
        elif not EXPECTED_TABLES <= tables:
            verify(conn)
            raise RuntimeError("数据库存在但不完整，拒绝启动以免破坏数据，请人工处理缺失表")
        else:
            log.info("db_ready table_count=%d schema_version=%s", len(tables),
                     get_meta(conn, "schema_version") or "-")
            run_migrations(conn)
            prepare_builtin(conn)
    finally:
        conn.close()


def main() -> int:
    check_only = "--check" in sys.argv
    log.info("init_db_run_start target=%s:%s/%s mode=%s",
             settings.db_host, settings.db_port, settings.db_name,
             "check-only" if check_only else "init")
    try:
        ensure_database()
    except SystemExit:
        raise
    except Exception as e:
        log.critical("mysql_connect_failed host=%s:%s err=%s", settings.db_host, settings.db_port, e)
        return 2

    conn = connect(with_db=True)
    try:
        log.info("mysql_version version=%s", server_version(conn))
        tables = list_tables(conn)
        log.info("table_count_current count=%d", len(tables))

        if len(tables) == 0:
            if check_only:
                log.warning("db_empty mode=check_only_no_init")
                return 4
            initialize(conn)
        elif EXPECTED_TABLES <= tables or _can_upgrade_recycle(conn,tables):
            log.info("schema_complete action=skip_init")
            run_migrations(conn, check_only=check_only)
            # --check 只读：pinned 列可能还没迁移出来，此处不写库
            if not check_only:
                prepare_builtin(conn)
        else:
            verify(conn)
            log.error("schema_incomplete action=refuse_auto_create_tables require_manual_fix=true")
            return 5

        ok = verify(conn)
        log.info("init_db_run_done status=%s", "ok" if ok else "failed")
        return 0 if ok else 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
