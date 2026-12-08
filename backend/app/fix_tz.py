"""
一次性回填：修正历史数据里的 DATETIME 时间偏移。

背景：MySQL 服务器 system_time_zone=UTC，早期连接未设会话时区，
CURRENT_TIMESTAMP 写入的是 UTC，比北京时间少 8 小时。
连接层已统一 SET time_zone（见 app.config.db_connect_args），本脚本只负责把
已有数据整体 +8 小时。

用法：  python -m app.fix_tz            # 预览，不改数据
        python -m app.fix_tz --apply    # 执行回填
幂等：  在 db_meta 写入 tz_backfill 标记，重复执行会自动跳过。
"""
from __future__ import annotations

import sys

from .config import settings
from .db import connect, get_meta
from .logger import get_logger

log = get_logger("fix_tz")

MARKER_KEY = "tz_backfill"
OFFSET_HOURS = 8


def datetime_columns(cur) -> dict[str, list[str]]:
    cur.execute(
        "SELECT TABLE_NAME AS t, COLUMN_NAME AS c FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = %s AND DATA_TYPE = 'datetime' "
        "ORDER BY TABLE_NAME, ORDINAL_POSITION",
        (settings.db_name,),
    )
    result: dict[str, list[str]] = {}
    for row in cur.fetchall():
        result.setdefault(row["t"], []).append(row["c"])
    return result


def main() -> int:
    apply_changes = "--apply" in sys.argv
    log.info("tz_backfill_start target=%s:%s/%s offset_hours=%d mode=%s",
             settings.db_host, settings.db_port, settings.db_name, OFFSET_HOURS,
             "apply" if apply_changes else "dry-run")

    conn = connect(with_db=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT @@session.time_zone AS tz, NOW() AS now_")
            env = cur.fetchone()
            log.info("session_timezone tz=%s session_time=%s", env["tz"], env["now_"])

            done = get_meta(conn, MARKER_KEY)
            if done:
                log.info("tz_backfill_already_done marker=%s=%s action=skip", MARKER_KEY, done)
                return 0

            cols = datetime_columns(cur)
            log.info("tz_backfill_scope table_count=%d column_count=%d",
                     len(cols), sum(len(v) for v in cols.values()))

            total_rows = 0
            for table, columns in cols.items():
                with conn.cursor() as cur:
                    cur.execute(f"SELECT COUNT(*) AS n FROM `{table}`")
                    rows = cur.fetchone()["n"]
                    if rows == 0:
                        log.info("tz_backfill_table_skipped table=%s reason=empty", table)
                        continue
                    sets = ", ".join(
                        f"`{c}` = COALESCE(`{c}` + INTERVAL {OFFSET_HOURS} HOUR, `{c}`)"
                        for c in columns
                    )
                    if apply_changes:
                        cur.execute(f"UPDATE `{table}` SET {sets}")
                        log.info("tz_backfill_table_applied table=%s row_count=%d column_count=%d columns=%s",
                                 table, rows, len(columns), ", ".join(columns))
                    else:
                        log.info("tz_backfill_table_pending table=%s row_count=%d column_count=%d columns=%s",
                                 table, rows, len(columns), ", ".join(columns))
                    total_rows += rows

            if not apply_changes:
                conn.rollback()
                log.warning("tz_backfill_dry_run_done pending_rows=%d action=rerun_with_--apply", total_rows)
                return 0

        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO db_meta (meta_key, meta_value) VALUES (%s, %s) "
                "ON DUPLICATE KEY UPDATE meta_value = VALUES(meta_value)",
                (MARKER_KEY, f"+{OFFSET_HOURS}H"),
            )
        conn.commit()
        log.info("tz_backfill_done affected_rows=%d marker_key=%s", total_rows, MARKER_KEY)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
