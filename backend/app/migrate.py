"""
轻量 DDL 迁移：按顺序补齐历史库缺失的结构变更。

约定（与 init_db 一致）：
  - 幂等：db_meta 记录已应用的迁移号；同时对已知列做存在性探测，人工改过也不会重复执行
  - 自检：探测不通过就无法执行，出现异常直接中止，不做破坏性动作
  - 日志：每一步写入控制台 + logs/assetrealm.log，并在 db_meta 留痕

用法：  python -m app.migrate            # 执行未应用的迁移
        python -m app.migrate --check    # 只报告待执行项，不改动
新增变更：在 MIGRATIONS 末尾追加一项，并同步更新 sql/01_schema.sql。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from dataclasses import dataclass
from typing import Callable

from .config import settings
from .db import SCHEMA_FILE, SEED_FILE, connect, get_meta
from .logger import get_logger
from .service_workflows import BUILTIN_IDS, DEFAULT_CONFIG, ConfigData
from .instance_schema import DDL as INSTANCE_DDL
from . import recycle_schema
from .ticket_schema import ASSESSMENTS, TABLES as TICKET_TABLES

log = get_logger("migrate")

Probe = Callable[[object], bool]


def column_exists(table: str, column: str) -> Probe:
    def probe(cur) -> bool:
        cur.execute(
            "SELECT 1 FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s",
            (settings.db_name, table, column),
        )
        return cur.fetchone() is not None
    return probe


def all_exist(*probes: Probe) -> Probe:
    """ALTER TABLE 没有 IF NOT EXISTS，多项变更要一次探测齐全才敢跳过。"""
    def probe(cur) -> bool:
        return all(p(cur) for p in probes)
    return probe


def column_absent(table: str, column: str) -> Probe:
    probe = column_exists(table, column)
    return lambda cur: not probe(cur)


def fk_exists(table: str, constraint: str) -> Probe:
    def probe(cur) -> bool:
        cur.execute(
            "SELECT 1 FROM information_schema.TABLE_CONSTRAINTS "
            "WHERE CONSTRAINT_SCHEMA = %s AND TABLE_NAME = %s "
            "AND CONSTRAINT_NAME = %s AND CONSTRAINT_TYPE = 'FOREIGN KEY'",
            (settings.db_name, table, constraint),
        )
        return cur.fetchone() is not None
    return probe


def index_exists(table: str, index: str) -> Probe:
    """DROP INDEX 没有 IF EXISTS，删与建必须各拆一条迁移，各自有跳过判据。"""
    def probe(cur) -> bool:
        cur.execute(
            "SELECT 1 FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND INDEX_NAME = %s LIMIT 1",
            (settings.db_name, table, index),
        )
        return cur.fetchone() is not None
    return probe


def index_absent(table: str, index: str) -> Probe:
    probe = index_exists(table, index)
    return lambda cur: not probe(cur)


def table_exists(table: str) -> Probe:
    """建表迁移的跳过判据：库里已经有这张表（人工建过或上一轮建过）就不再执行。"""
    def probe(cur) -> bool:
        cur.execute(
            "SELECT 1 FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
            (settings.db_name, table),
        )
        return cur.fetchone() is not None
    return probe


def column_width(table: str, column: str, width: int) -> Probe:
    """列宽实测。放宽列这种变更，光看"列在不在"判不出来——列一直在，宽度才是变的本身。"""
    def probe(cur) -> bool:
        cur.execute(
            "SELECT CHARACTER_MAXIMUM_LENGTH AS n FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s",
            (settings.db_name, table, column),
        )
        row = cur.fetchone()
        return row is not None and row["n"] == width
    return probe


def ids_compact(table: str) -> Probe:
    """主键是否已从 1 起连续无空洞。空洞来自删行（AUTO_INCREMENT 只增不减），
    整理过一次的库不需要再动，所以拿它当 0008/0009 的跳过判据。"""
    def probe(cur):
        cur.execute(f"SELECT COUNT(*) AS c, MIN(id) AS mn, MAX(id) AS mx FROM {table}")
        r = cur.fetchone()
        return bool(r["c"]) and r["mn"] == 1 and r["mx"] == r["c"]
    return probe


def builtin_id_is_one(table: str) -> Probe:
    """内置行（pinned=1）是否占着 1 号主键。库里没有内置行时视为通过。"""
    def probe(cur):
        cur.execute(f"SELECT id FROM {table} WHERE pinned = 1 LIMIT 1")
        row = cur.fetchone()
        return row is None or row["id"] == 1
    return probe


def enum_lacks_member(table: str, column: str, member: str) -> Probe:
    """枚举成员改名后，列定义里是否再也看不到旧成员。
    ALTER TABLE ... MODIFY 会把列写回给定样子，重复执行就等于把新值改回旧值，
    所以跳过判据只能看 COLUMN_TYPE 本身，不能靠 UPDATE 影响行数为 0 来认定做过。"""
    def probe(cur) -> bool:
        cur.execute(
            "SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s",
            (settings.db_name, table, column),
        )
        row = cur.fetchone()
        return row is None or f"'{member}'" not in (row["t"] or "")
    return probe


def column_comment_is(table: str, column: str, text: str) -> Probe:
    """列注释是否已是目标口径。MODIFY COLUMN 会把注释一并覆写，所以判据只能读
    information_schema 的 COLUMN_COMMENT，不能凭"执行了没报错"认定做过。"""
    def probe(cur) -> bool:
        cur.execute(
            "SELECT COLUMN_COMMENT AS c FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s",
            (settings.db_name, table, column),
        )
        row = cur.fetchone()
        return row is not None and (row["c"] or "") == text
    return probe


def enum_has_member(table: str, column: str, member: str) -> Probe:
    """枚举里是否**已经**有这一档。与 `enum_lacks_member` 是相反的那一半：
    往 ENUM 尾部追加成员时，"已经有了"才是跳过判据（`MODIFY COLUMN` 重复执行会把列写回给定样子，
    靠 UPDATE 影响行数认不出做过没有）。"""
    def probe(cur) -> bool:
        cur.execute(
            "SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s",
            (settings.db_name, table, column),
        )
        row = cur.fetchone()
        return row is not None and f"'{member}'" in (row["t"] or "")
    return probe


def setting_exists(key: str) -> Probe:
    """这条 `system_settings` 键是否已经在库里。补种子的迁移用它认"人工已经种过"。"""
    def probe(cur) -> bool:
        cur.execute("SELECT 1 FROM system_settings WHERE setting_key = %s", (key,))
        return cur.fetchone() is not None
    return probe


def setting_absent(key: str) -> Probe:
    """这条键是否已经不在库里了——删设置行的迁移用它认"已经删过"，与 `setting_exists` 成对。"""
    def probe(cur) -> bool:
        cur.execute("SELECT 1 FROM system_settings WHERE setting_key = %s", (key,))
        return cur.fetchone() is None
    return probe


def menu_desc_equals(menu_key: str, text: str) -> Probe:
    """菜单文案是否已是目标值：人工改过（既不是旧值也不是新值）就不再覆盖。"""
    def probe(cur):
        cur.execute("SELECT desc_text FROM nav_menus WHERE menu_key = %s", (menu_key,))
        row = cur.fetchone()
        return row is None or row["desc_text"] == text
    return probe


# 菜单的标准页面地址（第一百轮）。前端换成 React Router 之后，路由表归它自己一份
# （`frontend-v2/lib/routes.ts` 的 `PAGE_ROUTES`），库里这一栏只剩两个用处：页面上那一行
# 回链，和旧地址的兼容别名——它把与标准地址不同的那一条当别名跳，同名的直接跳过不加别名。
# 所以库里存的必须是标准地址：存着 `/inventory` 这种前端已经不再用的路径，审计「页面访问」
# 那一行记的路由就跟着过期（`app/audit.py::note_page_view` 写的是这一栏的当前值）。
# 这一份清单同时是迁移 0050 的改写内容和它的跳过判据，两处不许各写一份。
MENU_ROUTES: tuple[tuple[str, str], ...] = (
    ("dashboard", "/overview"),
    ("physicalhosts", "/assets/physical-hosts"),
    ("ledger", "/assets/virtual-machines"),
    ("pvehosts", "/integrations/pve-hosts"),
    ("segments", "/network/segments"),
    ("ipscan", "/network/discovery"),
    ("audit", "/operations/audit"),
    ("liveness", "/operations/liveness"),
    ("recycle", "/lifecycle/recycle"),
    ("notifications", "/notifications"),
    ("masterdata", "/system/directory"),
    ("settings", "/system/settings"),
)


def menu_routes_are(routes: tuple[tuple[str, str], ...]) -> Probe:
    """每一栏菜单的 `route_path` 是否都已经是标准地址。

    改的是数据不是结构，跳过判据就只能读数据本身。这里整份比对而不是"只数改掉的行数"：
    有人在库里往菜单加了一页（`menu_key` 与路由由他定），那一行不在这份清单里，比对就不通过——
    不通过的后果是把这条幂等的 UPDATE 再跑一遍（每栏按 `menu_key` 定位，多出来那一栏谁也不碰），
    比"判成已迁移、实际没改"坏得轻。
    """
    want = dict(routes)

    def probe(cur):
        cur.execute("SELECT menu_key, route_path FROM nav_menus "
                    "WHERE parent_id IS NOT NULL AND route_path IS NOT NULL")
        return {r["menu_key"]: r["route_path"] for r in cur.fetchall()} == want
    return probe


# 主机密钥指纹的两种合法形状（与 `pvehosts._ADDR_RE`、`config.ssh_host_keys` 同一口径）。
# 迁移语句是纯 SQL 字符串、不带参数，所以从 .env 拼进来的每一个值都要先过这两道正则——
# 形状不对的条目宁可丢掉，也不让一个环境文件里的字符串决定一条 UPDATE 长什么样。
_ADDR_SHAPE = re.compile(r"^[A-Za-z0-9._:\-\[\]]{1,128}$")
_FP_SHAPE = re.compile(r"^(?:[0-9a-f]{32}|[0-9a-f]{64})$")


def _seed_host_key_stmts() -> list[str]:
    """把 `.env` 里已登记的指纹原样搬进 `pve_hosts.ssh_host_key_fp`（第一百零九轮）。

    这一步不是新建信任，是**沿用已经信了的那把**：现场 198.51.101.6/.1 两枚已经跑了 355 轮
    采集，若迁移只加列，这两台会当场退回"未登记指纹、不采"。库里没有对应数据源的地址，
    UPDATE 影响 0 行；`.env` 从此只剩"给老库补种子"这一个用处，新库以列为准。
    """
    stmts = []
    for addr, fp in settings.ssh_host_keys.items():
        if _ADDR_SHAPE.match(addr) and _FP_SHAPE.match(fp):
            stmts.append("UPDATE pve_hosts SET ssh_host_key_fp = "
                         f"'{fp}' WHERE api_addr = '{addr}'")
    return stmts


@dataclass(frozen=True)
class Migration:
    mid: str
    desc: str
    stmts: list[str]
    present: Probe | None = None   # 结构已存在的判定，True 表示无需再执行
    migrate_data: Callable | None = None


def _bind_builtin_services(cur) -> None:
    """只补缺少的内置配置。保留原状态、审批及自建流程的相对顺序。"""
    cur.execute("SELECT config_json FROM service_workflow_config WHERE id=1 FOR UPDATE")
    row = cur.fetchone()
    if not row:
        raise RuntimeError("流程配置未初始化")
    config = json.loads(row["config_json"])
    flows = config["workflows"]
    by_id = {f["id"]: f for f in flows}
    names = {f["name"].strip().casefold() for f in flows}
    for preset in DEFAULT_CONFIG["workflows"]:
        key = preset["id"]
        if key in by_id:
            continue
        name = preset["name"]
        if name.casefold() in names:
            name += "（内置）"
            while name.casefold() in names:
                name += "·"
        by_id[key] = dict(preset, name=name, status="draft")
    ordered = [by_id[key] for key in BUILTIN_IDS] + [f for f in flows if f["id"] not in BUILTIN_IDS]
    config["workflows"] = ordered
    ConfigData.model_validate(config)
    if ordered != flows:
        cur.execute("UPDATE service_workflow_config SET config_json=%s, revision=revision+1 WHERE id=1",
                    (json.dumps(config, ensure_ascii=False),))


def _workflow_statuses(cur) -> None:
    cur.execute("SELECT config_json FROM service_workflow_config WHERE id=1 FOR UPDATE")
    row = cur.fetchone()
    if not row:
        return
    config = json.loads(row["config_json"])
    changed = False
    for flow in config["workflows"]:
        if "status" not in flow:
            flow["status"] = "enabled" if flow["id"] == "create" else "draft"
            changed = True
        if flow.get("approval") == "custom":
            # 旧选项没有可执行的审批规则，保留审批对象，停用后由管理员确认。
            flow["approval"] = "single"
            if flow["status"] == "enabled":
                flow["status"] = "disabled"
            changed = True
    if changed:
        cur.execute("UPDATE service_workflow_config SET config_json=%s, revision=revision+1 WHERE id=1",
                    (json.dumps(config, ensure_ascii=False),))


def _renumber_sql(table: str, refs: list[tuple[str, str]]) -> list[str]:
    """把主键压成从 1 起连续（内置行占 1 号），并同步全部引用列。

    先整体抬到一百万再落回目标值：主键重排是个置换，直接改会撞上还没搬走的旧值。
    抬升期间引用列短暂悬空，所以整段关外键检查，最后一条必须还原。
    """
    m = f"_map_{table}"
    stmts = [
        "SET SESSION FOREIGN_KEY_CHECKS = 0",
        f"DROP TEMPORARY TABLE IF EXISTS {m}",
        f"CREATE TEMPORARY TABLE {m} AS "
        f"SELECT id AS old_id, ROW_NUMBER() OVER (ORDER BY pinned DESC, id) AS new_id "
        f"FROM {table}",
        f"UPDATE {table} t JOIN {m} ON t.id = {m}.old_id SET t.id = {m}.new_id + 1000000",
        f"UPDATE {table} t JOIN {m} ON t.id = {m}.new_id + 1000000 SET t.id = {m}.new_id",
    ]
    stmts += [
        f"UPDATE {child} c JOIN {m} ON c.{col} = {m}.old_id SET c.{col} = {m}.new_id"
        for child, col in refs
    ]
    stmts += [
        f"SET @ai = (SELECT COUNT(*) + 1 FROM {table})",
        f"SET @sql = CONCAT('ALTER TABLE {table} AUTO_INCREMENT = ', @ai)",
        "PREPARE renumber_stmt FROM @sql",
        "EXECUTE renumber_stmt",
        "DEALLOCATE PREPARE renumber_stmt",
        f"DROP TEMPORARY TABLE {m}",
        "SET SESSION FOREIGN_KEY_CHECKS = 1",
    ]
    return stmts


# email_logs.smtp_code 这一栏到底记什么：0043 建表和 0044 校正注释说的是同一句话，
# 两处不许各写一份——写错了整个仓库一起错，也一起对。
EMAIL_CODE_COMMENT = ("失败时服务器回的那个数；发成功是 NULL（这版 smtplib 拿不到成功侧回码），"
                      "没走到那一步也是 NULL")


MIGRATIONS: list[Migration] = [
    Migration(
        mid="0002_users_last_login_ip",
        desc="users 增加 last_login_ip 列（记录最近成功登录来源 IP）",
        stmts=["ALTER TABLE users ADD COLUMN last_login_ip VARCHAR(45) NULL "
               "COMMENT '最近一次成功登录来源 IP' AFTER last_login_at",
               "UPDATE db_meta SET meta_value = '1.1' WHERE meta_key = 'schema_version'"],
        present=column_exists("users", "last_login_ip"),
    ),
    Migration(
        mid="0003_users_email",
        desc="users 增加 email 列（告警与到期提醒的投递地址，用户档案必填）",
        stmts=["ALTER TABLE users ADD COLUMN email VARCHAR(128) NULL "
               "COMMENT '邮箱，用于告警与到期提醒' AFTER display_name",
               "UPDATE db_meta SET meta_value = '1.2' WHERE meta_key = 'schema_version'"],
        present=column_exists("users", "email"),
    ),
    Migration(
        mid="0004_teams_status",
        desc="teams 增加 status 列（支持团队停用，停用团队不再出现在归属候选项）",
        stmts=["ALTER TABLE teams ADD COLUMN status TINYINT NOT NULL DEFAULT 1 "
               "COMMENT '1=启用 0=停用' AFTER note",
               "UPDATE db_meta SET meta_value = '1.3' WHERE meta_key = 'schema_version'"],
        present=column_exists("teams", "status"),
    ),
    Migration(
        mid="0005_pinned_builtin",
        desc="teams/users 增加 pinned 列（内置团队与初始化账号固定，不可停用/禁用/删除）",
        stmts=["ALTER TABLE teams ADD COLUMN pinned TINYINT NOT NULL DEFAULT 0 "
               "COMMENT '1=内置团队，不可停用/删除' AFTER status",
               "ALTER TABLE users ADD COLUMN pinned TINYINT NOT NULL DEFAULT 0 "
               "COMMENT '1=内置初始化账号，不可禁用/删除/降权' AFTER status",
               "UPDATE db_meta SET meta_value = '1.4' WHERE meta_key = 'schema_version'"],
        present=all_exist(column_exists("teams", "pinned"), column_exists("users", "pinned")),
    ),
    Migration(
        mid="0006_teams_leader_user_id",
        desc="teams 增加 leader_user_id 列（负责人改为引用用户档案，一个团队只有一个负责人）",
        stmts=["ALTER TABLE teams ADD COLUMN leader_user_id BIGINT UNSIGNED NULL "
               "COMMENT '负责人，引用 users.id' AFTER leader",
               "ALTER TABLE teams ADD KEY idx_teams_leader (leader_user_id)",
               "UPDATE db_meta SET meta_value = '1.5' WHERE meta_key = 'schema_version'"],
        present=column_exists("teams", "leader_user_id"),
    ),
    Migration(
        mid="0007_teams_leader_fk",
        desc="teams.leader_user_id 加外键并回填历史负责人（同名唯一匹配才回填，避免张冠李戴）",
        stmts=["ALTER TABLE teams ADD CONSTRAINT fk_teams_leader "
               "FOREIGN KEY (leader_user_id) REFERENCES users(id) ON DELETE SET NULL",
               "UPDATE teams t SET t.leader_user_id = ("
               "  SELECT MIN(u.id) FROM users u "
               "  WHERE u.username = t.leader OR u.display_name = t.leader) "
               "WHERE t.leader_user_id IS NULL AND NULLIF(t.leader, '') IS NOT NULL "
               "  AND (SELECT COUNT(DISTINCT u2.id) FROM users u2 "
               "       WHERE u2.username = t.leader OR u2.display_name = t.leader) = 1"],
        present=fk_exists("teams", "fk_teams_leader"),
    ),
    Migration(
        mid="0008_teams_id_renumber",
        desc="整理 teams.id：内置团队占 1 号、其余顺延，新增团队从 max+1 接着排",
        stmts=_renumber_sql("teams", [("users", "team_id")])
              + ["UPDATE db_meta SET meta_value = '1.6' WHERE meta_key = 'schema_version'"],
        present=all_exist(ids_compact("teams"), builtin_id_is_one("teams")),
    ),
    Migration(
        mid="0009_users_id_renumber",
        desc="整理 users.id：初始化账号占 1 号、其余顺延，新增用户从 max+1 接着排",
        stmts=_renumber_sql("users", [
            ("teams", "leader_user_id"),
            ("vms", "owner_user_id"),
            ("vms", "registrar_id"),
            ("recycle_items", "marked_by"),
            ("recycle_items", "disposed_by"),
            ("notifications", "user_id"),
        ]),
        present=all_exist(ids_compact("users"), builtin_id_is_one("users")),
    ),
    Migration(
        mid="0010_masterdata_menu_desc",
        desc="用户管理菜单文案订正：成员由团队负责人自助维护，不再写“管理员统一登记”",
        stmts=["UPDATE nav_menus SET desc_text = '团队清单、用户档案与录入责任人；成员由各团队负责人自助维护' "
               "WHERE menu_key = 'masterdata' AND desc_text = '团队清单、用户档案与录入责任人，管理员统一登记'"],
        present=menu_desc_equals(
            "masterdata", "团队清单、用户档案与录入责任人；成员由各团队负责人自助维护"),
    ),
    Migration(
        mid="0011_pve_hosts_probe",
        desc="pve_hosts 增加 pve_version 与 last_probe_at（连接测试的结论要有出处，光杆状态不可追溯）",
        stmts=["ALTER TABLE pve_hosts ADD COLUMN pve_version VARCHAR(32) NULL "
               "COMMENT '最近一次连接测试拿到的 PVE 版本' AFTER status",
               "ALTER TABLE pve_hosts ADD COLUMN last_probe_at DATETIME NULL "
               "COMMENT '最近一次连接测试时间' AFTER last_sync_at",
               "UPDATE db_meta SET meta_value = '1.7' WHERE meta_key = 'schema_version'"],
        present=all_exist(column_exists("pve_hosts", "pve_version"),
                          column_exists("pve_hosts", "last_probe_at")),
    ),
    Migration(
        mid="0012_segments_drop_uk_cidr",
        desc="network_segments 去掉 cidr 唯一索引：同一个大段按用途切多块可分配池子是常规规划，重叠判定改看池子",
        stmts=["ALTER TABLE network_segments DROP INDEX uk_seg_cidr"],
        present=index_absent("network_segments", "uk_seg_cidr"),
    ),
    Migration(
        mid="0013_segments_uk_pool",
        desc="network_segments 建 (cidr, alloc_start, alloc_end) 唯一索引，兜住并发下的重复池子登记",
        stmts=["ALTER TABLE network_segments ADD UNIQUE KEY uk_seg_pool (cidr, alloc_start, alloc_end)",
               "UPDATE db_meta SET meta_value = '1.8' WHERE meta_key = 'schema_version'"],
        present=index_exists("network_segments", "uk_seg_pool"),
    ),
    Migration(
        mid="0014_segments_color",
        desc="network_segments 增加 color：标签由用户自选配色，地址探测页用它描卡片轮廓",
        stmts=["ALTER TABLE network_segments ADD COLUMN color VARCHAR(16) NULL "
               "COMMENT '标签配色 key（前端静态表，NULL=默认色）' AFTER purpose",
               "UPDATE db_meta SET meta_value = '1.9' WHERE meta_key = 'schema_version'"],
        present=column_exists("network_segments", "color"),
    ),
    Migration(
        mid="0015_segments_uk_purpose",
        desc="network_segments 建 purpose 唯一索引：标签是卡片上的身份，重名就没法认段（NULL 不参与判重）",
        stmts=["ALTER TABLE network_segments ADD UNIQUE KEY uk_seg_purpose (purpose)"],
        present=index_exists("network_segments", "uk_seg_purpose"),
    ),
    Migration(
        mid="0016_vms_provenance",
        desc="vms 增加 source_host_id / first_seen_sync_at / missing_since：台账必须说得出这条记录来自哪个数据源",
        stmts=["ALTER TABLE vms ADD COLUMN source_host_id BIGINT UNSIGNED NULL "
               "COMMENT '数据源：哪条 PVE 主机接入记录同步而来' AFTER node",
               "ALTER TABLE vms ADD COLUMN first_seen_sync_at DATETIME NULL "
               "COMMENT '首次由同步发现的时间' AFTER last_seen_sync_at",
               "ALTER TABLE vms ADD COLUMN missing_since DATETIME NULL "
               "COMMENT '数据源上最后一次可见之后的同步时间；NULL 表示最近一次同步仍能看到' AFTER first_seen_sync_at",
               "UPDATE db_meta SET meta_value = '1.10' WHERE meta_key = 'schema_version'"],
        present=all_exist(column_exists("vms", "source_host_id"),
                          column_exists("vms", "first_seen_sync_at"),
                          column_exists("vms", "missing_since")),
    ),
    Migration(
        mid="0017_vms_source_key",
        desc="vms 的数据源外键与唯一键：同一节点名可能出现在不同集群，纳管身份只能是（数据源, 节点, VMID）",
        stmts=["ALTER TABLE vms ADD CONSTRAINT fk_vms_source "
               "FOREIGN KEY (source_host_id) REFERENCES pve_hosts(id) ON DELETE RESTRICT",
               "ALTER TABLE vms ADD UNIQUE KEY uk_vms_source_node_vmid (source_host_id, node, vmid)"],
        present=all_exist(fk_exists("vms", "fk_vms_source"),
                          index_exists("vms", "uk_vms_source_node_vmid")),
    ),
    Migration(
        mid="0018_vms_drop_old_uk",
        desc="vms 去掉 (node, vmid) 唯一键并补 node 普通索引：跨集群同名节点（各集群都叫 pve 很常见）不该被当成同一台机器",
        stmts=["ALTER TABLE vms DROP INDEX uk_vms_node_vmid",
               "ALTER TABLE vms ADD KEY idx_vms_node (node)"],
        present=index_absent("vms", "uk_vms_node_vmid"),
    ),
    Migration(
        mid="0019_vm_ips",
        desc="新建 vm_ips：一台虚拟机多网卡是常态，附加地址一行一个（主 IP 仍留在 vms.ip，"
             "网段占用/搜索/CSV/审计定位那四处按单值消费的口径不动）",
        stmts=[
            "CREATE TABLE IF NOT EXISTS vm_ips ("
            " id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,"
            " vm_id BIGINT UNSIGNED NOT NULL,"
            " ip VARCHAR(45) NOT NULL,"
            " created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,"
            " UNIQUE KEY uk_vip_vm_ip (vm_id, ip),"
            " KEY idx_vip_ip (ip),"
            " CONSTRAINT fk_vip_vm FOREIGN KEY (vm_id) REFERENCES vms(id) ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='虚拟机附加 IP 地址'",
            "UPDATE db_meta SET meta_value = '1.11' WHERE meta_key = 'schema_version'",
        ],
        present=table_exists("vm_ips"),
    ),
    Migration(
        mid="0020_vm_ips_label",
        desc="vm_ips 增加 label：附加地址要说清是哪块网卡的地址（业务/管理/存储/日志/心跳/带外/其他），"
             "主 IP 不占这一栏——它天然就是主地址，页面上固定显示「主 IP」且不给选",
        stmts=[
            "ALTER TABLE vm_ips ADD COLUMN label VARCHAR(16) NULL "
            "COMMENT '地址标签，NULL=未标注' AFTER ip",
            "UPDATE db_meta SET meta_value = '1.12' WHERE meta_key = 'schema_version'",
        ],
        present=column_exists("vm_ips", "label"),
    ),
    Migration(
        mid="0021_vms_env_dmz_to_demo",
        desc="vms.env 枚举成员改名 dmz → demo：这一栏页面上叫资产标签、显示名「演示」不变，改的是存值；"
             "先加宽枚举、再搬历史行、最后收窄，中间不停写也不丢行",
        stmts=[
            "ALTER TABLE vms MODIFY COLUMN env ENUM('prod','test','dev','dmz','demo') NULL",
            "UPDATE vms SET env = 'demo' WHERE env = 'dmz'",
            "ALTER TABLE vms MODIFY COLUMN env ENUM('prod','test','dev','demo') NULL",
            "UPDATE db_meta SET meta_value = '1.13' WHERE meta_key = 'schema_version'",
        ],
        present=enum_lacks_member("vms", "env", "dmz"),
    ),
    Migration(
        mid="0022_vms_disk_gb_comment",
        desc="vms.disk_gb 的口径换成挂载总量：索引里的 maxdisk 只是主盘，一台机器挂三块盘就少报两块，"
             "现在同步时逐台读虚拟机配置把数据盘相加；列注释跟着改，存的仍是整数 GB",
        stmts=[
            "ALTER TABLE vms MODIFY COLUMN disk_gb INT NOT NULL DEFAULT 0 "
            "COMMENT '磁盘总量 GB：全部数据盘相加，不含 CD-ROM 挂载的镜像'",
            "UPDATE db_meta SET meta_value = '1.14' WHERE meta_key = 'schema_version'",
        ],
        present=column_comment_is("vms", "disk_gb",
                                  "磁盘总量 GB：全部数据盘相加，不含 CD-ROM 挂载的镜像"),
    ),
    Migration(
        mid="0023_vms_created_at_pve_comment",
        desc="vms.created_at_pve 开始由同步写入（读虚拟机配置里的 creation_time），但现场 40 台一台都没有——"
             "PVE 只在较新版本创建机器时才写这个字段，克隆与恢复来的机器不带，所以空是常态；"
             "列注释把「空等于什么」写清楚，别让人以为漏采了",
        stmts=[
            "ALTER TABLE vms MODIFY COLUMN created_at_pve DATETIME NULL "
            "COMMENT 'PVE 侧创建时间：同步读虚拟机配置得到，空=数据源没记这个字段'",
            "UPDATE db_meta SET meta_value = '1.15' WHERE meta_key = 'schema_version'",
        ],
        present=column_comment_is(
            "vms", "created_at_pve",
            "PVE 侧创建时间：同步读虚拟机配置得到，空=数据源没记这个字段"),
    ),
    Migration(
        mid="0024_vms_mac",
        desc="vms 在 ip 之后加 mac：详情抽屉要能看到这台机器的网卡物理地址。来源是 PVE 虚拟机配置里的 net0"
             "（现场 40 台全是单网卡且都带 MAC），与磁盘、创建时间同一次请求，不多发一个包",
        stmts=[
            "ALTER TABLE vms ADD COLUMN mac VARCHAR(17) NULL "
            "COMMENT '主网卡 MAC：同步读虚拟机配置的 net0 得到，大写冒号分隔' AFTER ip",
            "UPDATE db_meta SET meta_value = '1.16' WHERE meta_key = 'schema_version'",
        ],
        present=column_exists("vms", "mac"),
    ),
    Migration(
        mid="0025_user_preferences",
        desc="新建 user_preferences：列显隐这类每用户界面偏好要有地方存，跟账号走而不跟浏览器走。"
             "值里存栏位的内部 id 而非中文栏名（栏名改名不该把用户的勾选冲掉），"
             "(user_id, pref_key) 唯一，删除用户随外键级联清掉（与 notifications 同一做法）",
        stmts=[
            "CREATE TABLE IF NOT EXISTS user_preferences ("
            " id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,"
            " user_id BIGINT UNSIGNED NOT NULL,"
            " pref_key VARCHAR(64) NOT NULL COMMENT '偏好维度，如 ledger.columns',"
            " value_json JSON NOT NULL COMMENT '偏好内容，存栏位的内部 id 而不是中文栏名',"
            " created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,"
            " updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,"
            " UNIQUE KEY uk_pref_user_key (user_id, pref_key),"
            " CONSTRAINT fk_pref_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='用户偏好：只影响本人界面，不写审计'",
            "UPDATE db_meta SET meta_value = '1.17' WHERE meta_key = 'schema_version'",
        ],
        present=table_exists("user_preferences"),
    ),
    Migration(
        mid="0026_hw_probe_logs",
        desc="新建 hw_probe_logs：物理机面板用 SSH 登录主机读硬件事实（整机型号、网卡速率），"
             "这是真实环境，每一次登录都要说得出是谁触发的、连的哪个数据源、读到还是失败。"
             "只插入不更新；detail 只存读到的字段值与失败原因，绝不含口令",
        stmts=[
            "CREATE TABLE IF NOT EXISTS hw_probe_logs ("
            " id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,"
            " source_host_id BIGINT UNSIGNED NOT NULL,"
            " api_addr VARCHAR(128) NOT NULL COMMENT '本次连接的主机地址（取自 pve_hosts，不接受外部输入）',"
            " account VARCHAR(64) NOT NULL COMMENT '登录用的系统账户名，只存名字',"
            " operator VARCHAR(64) NOT NULL COMMENT '点刷新的那个人',"
            " ok TINYINT NOT NULL COMMENT '1=读到 0=没读到',"
            " model VARCHAR(128) NULL COMMENT '厂商 + 机型名',"
            " detail JSON NULL COMMENT '逐网口链路结论或失败原因',"
            " occurred_at DATETIME NOT NULL,"
            " KEY idx_hwprobe_host_time (source_host_id, occurred_at),"
            " KEY idx_hwprobe_time (occurred_at),"
            " CONSTRAINT fk_hwprobe_host FOREIGN KEY (source_host_id) REFERENCES pve_hosts(id) ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='物理机 SSH 硬件采集留痕：只插入，禁止 UPDATE/DELETE'",
            "UPDATE db_meta SET meta_value = '1.18' WHERE meta_key = 'schema_version'",
        ],
        present=table_exists("hw_probe_logs"),
    ),
    Migration(
        mid="0027_scan_schedules",
        desc="新建 scan_schedules：定时扫描的配置（开关、间隔档位、范围、CIDR、谁改的）。"
             "本期只落库不排程——到点自己扫还没有实现，所以这张表只有一行，"
             "存的是「用户想要什么」，不是「系统正在做什么」",
        stmts=[
            "CREATE TABLE IF NOT EXISTS scan_schedules ("
            " id TINYINT UNSIGNED NOT NULL PRIMARY KEY,"
            " enabled TINYINT NOT NULL DEFAULT 0,"
            " interval_key VARCHAR(8) NOT NULL COMMENT '间隔档位键：1h / 6h / 1d / 7d，中文映射在前端',"
            " scope ENUM('pool','segment') NOT NULL DEFAULT 'pool' COMMENT '可分配范围 / 整段',"
            " cidr VARCHAR(43) NULL COMMENT '留空 = 全部启用网段；填了必须是已登记的网段',"
            " updated_by VARCHAR(64) NULL COMMENT '最后一次改配置的人',"
            " created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,"
            " updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='定时扫描配置：只存不跑，本期无排程器'",
            "UPDATE db_meta SET meta_value = '1.19' WHERE meta_key = 'schema_version'",
        ],
        present=table_exists("scan_schedules"),
    ),
    Migration(
        mid="0028_scan_schedule_segment_id",
        desc="scan_schedules 的扫描目标从 cidr 换成 segment_id：探测范围要按「网段规划」里那条"
             "可分配 IP 范围来定，CIDR 太粗——同一条 198.51.100.0/23 登记着 4 号与 11 号两条规划，"
             "各自的池子不同，存 CIDR 就成了一个 id 对两个范围的二义值。"
             "存量行的 CIDR 只在「恰好匹配一条启用规划」时搬成那个编号，一条 CIDR 对两条规划时"
             "不猜，落回 NULL（= 全部启用网段）；规划删除时外键置 NULL，同样回到全部启用网段",
        stmts=[
            "ALTER TABLE scan_schedules ADD COLUMN segment_id BIGINT UNSIGNED NULL "
            "COMMENT '定时扫哪条规划条目，NULL=全部启用网段' AFTER scope",
            "ALTER TABLE scan_schedules ADD CONSTRAINT fk_scan_sched_seg FOREIGN KEY "
            "(segment_id) REFERENCES network_segments(id) ON DELETE SET NULL",
            "UPDATE scan_schedules SET segment_id = ("
            " SELECT MIN(n.id) FROM network_segments n"
            " WHERE n.cidr = scan_schedules.cidr AND n.status = 1"
            " HAVING COUNT(*) = 1) "
            "WHERE cidr IS NOT NULL AND segment_id IS NULL",
            "ALTER TABLE scan_schedules DROP COLUMN cidr",
            "UPDATE db_meta SET meta_value = '1.20' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(column_exists("scan_schedules", "segment_id"),
                          column_absent("scan_schedules", "cidr"),
                          fk_exists("scan_schedules", "fk_scan_sched_seg")),
    ),
    Migration(
        mid="0029_scan_schedule_cidr",
        desc="0028 那条走偏了，这里改回来：scan_schedules 的扫描目标回到 cidr，并把 scope 整栏删掉。"
             "用户要的是「我输入一个网段，你就探测它」，不要「可分配范围 / 整段」这一档选择，"
             "也不要只能从已登记规划里挑——所以探测范围这一维在接口和库里一起消失。"
             "存量行的 segment_id 反查回那条规划的 CIDR 原样搬过来；没有 segment_id（= 全部启用网段）"
             "的行照旧留 NULL。这一栏不再有外键：它存的是一条网段本身，不是指向某条规划的引用，"
             "规划删了它照样有效",
        stmts=[
            "ALTER TABLE scan_schedules ADD COLUMN cidr VARCHAR(43) NULL "
            "COMMENT '定时扫哪条网段（CIDR），留空 = 全部启用网段；不要求已登记' AFTER interval_key",
            "UPDATE scan_schedules SET cidr = ("
            " SELECT n.cidr FROM network_segments n WHERE n.id = scan_schedules.segment_id)"
            " WHERE segment_id IS NOT NULL",
            "ALTER TABLE scan_schedules DROP FOREIGN KEY fk_scan_sched_seg",
            "ALTER TABLE scan_schedules DROP COLUMN segment_id",
            "ALTER TABLE scan_schedules DROP COLUMN scope",
            "UPDATE db_meta SET meta_value = '1.21' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(column_absent("scan_schedules", "segment_id"),
                          column_absent("scan_schedules", "scope"),
                          column_exists("scan_schedules", "cidr")),
    ),
    Migration(
        mid="0030_scan_schedule_plan_target",
        desc="定时扫描的目标从「用户敲的一条 CIDR」换成「网段规划里的那一条」：cidr → segment_id"
             "（外键 ON DELETE SET NULL，规划删掉就回到全部网段）。弹窗里选的是标签分类，而标签"
             "唯一（uk_seg_purpose）也能改名，所以库里存内部编号而不是标签文字——标签改了名，"
             "配置照样指着同一条规划，不会留一个到点没人认得的旧名字。"
             "存量行的 CIDR 只在「恰好匹配一条规划」时搬成那个编号，一条 CIDR 对两条规划时不猜，"
             "落回 NULL（= 全部网段）",
        stmts=[
            "ALTER TABLE scan_schedules ADD COLUMN segment_id BIGINT UNSIGNED NULL "
            "COMMENT '定时扫哪条规划（页面显示它的标签分类），NULL=全部网段' AFTER cidr",
            "ALTER TABLE scan_schedules ADD CONSTRAINT fk_scan_sched_seg FOREIGN KEY "
            "(segment_id) REFERENCES network_segments(id) ON DELETE SET NULL",
            "UPDATE scan_schedules SET segment_id = ("
            " SELECT MIN(n.id) FROM network_segments n"
            " WHERE n.cidr = scan_schedules.cidr"
            " HAVING COUNT(*) = 1) "
            "WHERE cidr IS NOT NULL AND segment_id IS NULL",
            "ALTER TABLE scan_schedules DROP COLUMN cidr",
            "UPDATE db_meta SET meta_value = '1.22' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(column_exists("scan_schedules", "segment_id"),
                          column_absent("scan_schedules", "cidr"),
                          fk_exists("scan_schedules", "fk_scan_sched_seg")),
    ),
    Migration(
        mid="0031_scan_schedule_cron",
        desc="定时扫描频率从四档键换成 crontab 五段表达式：interval_key VARCHAR(8) → "
             "cron_expr VARCHAR(32)，四档写不出「工作日下午每 15 分钟」。存量一次性映射："
             "1h→'0 * * * *'、6h→'0 */6 * * *'、1d→'0 0 * * *'、7d→'0 0 * * 1'——"
             "语义从「每隔多久」变成「哪些时刻」，7d 落的是每周一 0 点而非滚动 168 小时；"
             "认不出的旧键 CASE 不给 ELSE，留 NULL 让页面要求重填。仍无排程器读这一栏",
        stmts=[
            "ALTER TABLE scan_schedules ADD COLUMN cron_expr VARCHAR(32) NULL "
            "COMMENT 'crontab 五段：分 时 日 月 周（本机时区），NULL=没有可用时刻表' AFTER enabled",
            "UPDATE scan_schedules SET cron_expr = CASE interval_key"
            " WHEN '1h' THEN '0 * * * *'"
            " WHEN '6h' THEN '0 */6 * * *'"
            " WHEN '1d' THEN '0 0 * * *'"
            " WHEN '7d' THEN '0 0 * * 1' END",
            "ALTER TABLE scan_schedules DROP COLUMN interval_key",
            "UPDATE db_meta SET meta_value = '1.23' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(column_exists("scan_schedules", "cron_expr"),
                          column_absent("scan_schedules", "interval_key")),
    ),
    Migration(
        mid="0032_scan_schedule_targets",
        desc="定时扫描的网段从一条改成多条：新表 scan_schedule_segments(schedule_id, segment_id)，"
             "两栏都是外键 ON DELETE CASCADE，存量那条非空的 segment_id 搬进子表，然后删掉 "
             "scan_schedules.segment_id 与它的外键。用子表不用 JSON 数组列：这是引用，删掉一条规划"
             "只该少一条目标（老的外键 SET NULL 在多条时会把剩下的也一起清空）。空清单 = 全部启用网段",
        stmts=[
            "CREATE TABLE IF NOT EXISTS scan_schedule_segments ("
            "schedule_id TINYINT UNSIGNED NOT NULL "
            "COMMENT '哪一份定时配置，本期只有 id=1 这一行', "
            "segment_id BIGINT UNSIGNED NOT NULL "
            "COMMENT '一条扫描目标（网段规划的内部编号，标签不入库）', "
            "PRIMARY KEY (schedule_id, segment_id), "
            "CONSTRAINT fk_scan_tgt_sched FOREIGN KEY (schedule_id) "
            "REFERENCES scan_schedules(id) ON DELETE CASCADE, "
            "CONSTRAINT fk_scan_tgt_seg FOREIGN KEY (segment_id) "
            "REFERENCES network_segments(id) ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='定时扫描的网段目标：一行一条，空清单=全部启用网段'",
            "INSERT IGNORE INTO scan_schedule_segments (schedule_id, segment_id) "
            "SELECT 1, segment_id FROM scan_schedules WHERE segment_id IS NOT NULL",
            "ALTER TABLE scan_schedules DROP FOREIGN KEY fk_scan_sched_seg",
            "ALTER TABLE scan_schedules DROP COLUMN segment_id",
            "UPDATE db_meta SET meta_value = '1.24' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(table_exists("scan_schedule_segments"),
                          column_absent("scan_schedules", "segment_id")),
    ),
    Migration(
        mid="0033_segment_ip_overrides",
        desc="新建 segment_ip_overrides：网段规划的特殊 IP，一行一枚，kind 分补录/移除；"
             "可分配 = 区间 ∪ 补录 − 移除。子表而不是 JSON 栏：不定长清单塞进一栏就得由存储定上限",
        stmts=[
            "CREATE TABLE IF NOT EXISTS segment_ip_overrides ("
            "segment_id BIGINT UNSIGNED NOT NULL "
            "COMMENT '哪条网段规划（删规划时这一行跟着走）', "
            "ip VARCHAR(45) NOT NULL COMMENT '一枚手工指定或手工除外的地址', "
            "kind ENUM('added','removed') NOT NULL "
            "COMMENT 'added=区间外补进来 removed=区间内除出去', "
            "PRIMARY KEY (segment_id, ip), "
            "KEY idx_ipov_ip (ip), "
            "CONSTRAINT fk_ipov_seg FOREIGN KEY (segment_id) "
            "REFERENCES network_segments(id) ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='网段规划的特殊 IP：补录与移除，一行一枚'",
            "UPDATE db_meta SET meta_value = '1.25' WHERE meta_key = 'schema_version'",
        ],
        present=table_exists("segment_ip_overrides"),
    ),
    Migration(
        mid="0034_audit_ip_snapshot",
        desc="审计日志补一栏变更当时的主 IP（vm_snapshot_ip），与 name/node/vmid 同一套快照，"
             "机器注销或改地址后这条仍读得懂。存量只在空值上按台账现值回填一次，回填不到就留空",
        stmts=[
            "ALTER TABLE vm_change_logs ADD COLUMN vm_snapshot_ip VARCHAR(45) NULL "
            "COMMENT '变更发生时台账上的主 IP，机器注销或日后改地址都不影响这条读得懂' "
            "AFTER vm_snapshot_vmid",
            # 这张表的纪律是「仅插入」，回填是它唯一的一次 UPDATE，而且只填新栏的空值、
            # 不碰任何既有事实；跑完这一次就再也不动（新行由三条写路径当场带上地址）。
            "UPDATE vm_change_logs l JOIN vms v ON v.id = l.vm_id "
            "SET l.vm_snapshot_ip = v.ip WHERE l.vm_snapshot_ip IS NULL",
            "UPDATE db_meta SET meta_value = '1.26' WHERE meta_key = 'schema_version'",
        ],
        present=column_exists("vm_change_logs", "vm_snapshot_ip"),
    ),
    Migration(
        mid="0035_vms_record_source",
        desc="vms 加 record_source：分得清一行台账是同步从数据源建档，还是人工手动登记一台不在任何"
             "数据源里的机器。手动行 VMID 恒为 0、没有数据源、不参与同步认领；存量行都由同步建立，"
             "默认值 sync 就是它们的事实",
        stmts=[
            "ALTER TABLE vms ADD COLUMN record_source ENUM('sync','manual') NOT NULL DEFAULT 'sync' "
            "COMMENT '建档来源：sync=同步从数据源发现，manual=人工手动登记（不在任何数据源里）' "
            "AFTER source_host_id",
            "UPDATE db_meta SET meta_value = '1.27' WHERE meta_key = 'schema_version'",
        ],
        present=column_exists("vms", "record_source"),
    ),
    Migration(
        mid="0036_audit_source_snapshot",
        desc="审计日志补一栏变更当时的数据源（vm_snapshot_source_host_id），与 name/node/vmid 同一套快照。"
             "一台机器认 (数据源, 节点, VMID)：只按后两栏会把不同集群上撞名的两台并成一台。"
             "存量只在空值上按台账现值回填一次；手动登记本就没有数据源，回填不到的留空",
        stmts=[
            "ALTER TABLE vm_change_logs ADD COLUMN vm_snapshot_source_host_id "
            "BIGINT UNSIGNED NULL "
            "COMMENT '变更发生时这条台账钉在哪个数据源上；手动登记的机器没有数据源，留空' "
            "AFTER vm_snapshot_name",
            # 这张表的纪律仍是「仅插入」，回填是它唯一的一次 UPDATE，只填新栏的空值；
            # 台账行已注销的那些（vm_id 已被 SET NULL）本来无从判断来源，按事实留空。
            "UPDATE vm_change_logs l JOIN vms v ON v.id = l.vm_id "
            "SET l.vm_snapshot_source_host_id = v.source_host_id "
            "WHERE l.vm_snapshot_source_host_id IS NULL",
            "UPDATE db_meta SET meta_value = '1.28' WHERE meta_key = 'schema_version'",
        ],
        present=column_exists("vm_change_logs", "vm_snapshot_source_host_id"),
    ),
    Migration(
        mid="0037_vm_host_key_and_scheduled_jobs",
        desc="存活探测开工前补三处：vm_credentials 加 host_key_fp（首次见到的主机密钥指纹记下来，之后"
             "同一台变了就硬断开、口令一个字节都不发）；新建 scheduled_jobs 存平台定时任务的开关与"
             "crontab 表达式（job_key 唯一），ip_scan 那一份从 scan_schedules 搬进来；"
             "扫描目标另起 scheduled_job_segments 引用子表。旧的两张扫描表原地不动、代码不再读写",
        stmts=[
            "ALTER TABLE vm_credentials ADD COLUMN host_key_fp VARCHAR(64) NULL "
            "COMMENT '首次连上这台机器时记下的主机密钥指纹（十六进制）；之后对不上就断开' "
            "AFTER pwd_checked_at",
            "CREATE TABLE IF NOT EXISTS scheduled_jobs ("
            "id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY, "
            "job_key VARCHAR(32) NOT NULL COMMENT '任务标识：ip_scan / liveness_probe', "
            "enabled TINYINT NOT NULL DEFAULT 0, "
            "cron_expr VARCHAR(32) NULL COMMENT 'crontab 五段（本机时区），NULL=没有可用时刻表', "
            "params_json JSON NULL COMMENT '各任务自己的标量参数；引用型目标不进这里，走子表', "
            "updated_by VARCHAR(64) NULL, "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP, "
            "UNIQUE KEY uk_job_key (job_key)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='平台定时任务配置：只存不跑，执行器上线前没有任何东西到点自己动'",
            # 扫描目标继续是一张引用子表，不进 params_json：删一条网段规划时那一行要跟着 CASCADE
            # 消失（第四十九轮的口径），塞进 JSON 数组就没了这层保护，而且数组里存编号没人管得住。
            # 挂在 job_key 上而不是 id=1：一个 key 就是一个任务，将来第三个任务不用抢那唯一一行。
            "CREATE TABLE IF NOT EXISTS scheduled_job_segments ("
            "job_key    VARCHAR(32) NOT NULL COMMENT '哪一份定时任务', "
            "segment_id BIGINT UNSIGNED NOT NULL COMMENT '一条扫描目标（网段规划的内部编号）', "
            "PRIMARY KEY (job_key, segment_id), "
            "CONSTRAINT fk_job_seg_job FOREIGN KEY (job_key) REFERENCES scheduled_jobs(job_key) "
            "ON DELETE CASCADE, "
            "CONSTRAINT fk_job_seg_seg FOREIGN KEY (segment_id) REFERENCES network_segments(id) "
            "ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='定时任务的网段目标：一行一条，空清单=全部启用网段'",
            # 开关与表达式整行搬过来，一次都不改语义；params_json 给 ip_scan 留一个空对象，
            # 它这一轮没有标量参数，将来加就加在这里。
            "INSERT INTO scheduled_jobs (job_key, enabled, cron_expr, params_json, updated_by) "
            "SELECT 'ip_scan', s.enabled, s.cron_expr, JSON_OBJECT(), s.updated_by "
            "FROM scan_schedules s WHERE s.id = 1 "
            "ON DUPLICATE KEY UPDATE enabled = VALUES(enabled), cron_expr = VALUES(cron_expr)",
            # 目标清单原样搬：老表里的 schedule_id=1 就是这一份配置，新表按 key 认它。
            "INSERT IGNORE INTO scheduled_job_segments (job_key, segment_id) "
            "SELECT 'ip_scan', t.segment_id FROM scan_schedule_segments t WHERE t.schedule_id = 1",
            "UPDATE db_meta SET meta_value = '1.29' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(column_exists("vm_credentials", "host_key_fp"),
                          table_exists("scheduled_jobs"),
                          table_exists("scheduled_job_segments")),
    ),
    Migration(
        mid="0038_job_runs_and_widened_cron",
        desc="执行器上线前把这张表补成能看的样子：scheduled_jobs 加 last_run_at/last_finish_at/"
             "last_status/last_error（每轮回写，系统将来看「上次跑成什么样」）、cron_expr 32→64"
             "（合法表达式实测最长 356 字符，32 会被静默截断）、给裸栏位补注释；新建 job_runs，"
             "一次运行一行、所有任务共用",
        stmts=[
            "ALTER TABLE scheduled_jobs MODIFY COLUMN job_key VARCHAR(32) NOT NULL "
            "COMMENT '任务标识；有哪些任务是代码里 JOB_KEYS 说了算，这里只是它的配置行'",
            "ALTER TABLE scheduled_jobs MODIFY COLUMN enabled TINYINT NOT NULL DEFAULT 0 "
            "COMMENT '0=到点什么都不动，排程进程压根不登记它'",
            # 32 装不下合法表达式：`0,1,2,...,59 * * * *` 这一串就是 356 字符。strict 模式报
            # 1406 变 500，非 strict 更坏——静默截断后「归一化串==库里串」那条预览判据会静默失效，
            # 执行器跑的就不是页面承诺的那一份。
            "ALTER TABLE scheduled_jobs MODIFY COLUMN cron_expr VARCHAR(64) NULL "
            "COMMENT 'crontab 五段：分 时 日 月 周，按 SCHEDULER_TZ 的墙上时钟（默认北京时间）；"
            "NULL=没有可用时刻表'",
            "ALTER TABLE scheduled_jobs MODIFY COLUMN updated_by VARCHAR(64) NULL "
            "COMMENT '最后一次改配置的人'",
            "ALTER TABLE scheduled_jobs MODIFY COLUMN created_at DATETIME NOT NULL "
            "DEFAULT CURRENT_TIMESTAMP COMMENT '这一行第一次存下来的时刻'",
            "ALTER TABLE scheduled_jobs MODIFY COLUMN updated_at DATETIME NOT NULL "
            "DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP "
            "COMMENT '最后一次改配置的时刻；迁移搬家也会碰它，不等于有人在页面上点过保存'",
            "ALTER TABLE scheduled_jobs ADD COLUMN last_run_at DATETIME NULL "
            "COMMENT '上一轮开始发的时刻；没跑过就是 NULL' AFTER updated_at",
            "ALTER TABLE scheduled_jobs ADD COLUMN last_finish_at DATETIME NULL "
            "COMMENT '上一轮结束的时刻；还在跑就是 NULL' AFTER last_run_at",
            "ALTER TABLE scheduled_jobs ADD COLUMN last_status "
            "ENUM('running','ok','failed','skipped') NULL "
            "COMMENT '上一轮结果；skipped=没抢到锁，本轮归本轮，不补' AFTER last_finish_at",
            "ALTER TABLE scheduled_jobs ADD COLUMN last_error VARCHAR(255) NULL "
            "COMMENT '上一轮为什么失败，一句话说清，不堆栈' AFTER last_status",
            "ALTER TABLE scheduled_jobs COMMENT = '平台定时任务：配置 + 上一轮运行的快照'",
            # 一次运行一行的通用留痕：各任务自己的留痕表（liveness_checks / ip_scan_results）
            # 记的是"每台机器/每个地址"，压根没有"这一轮整体成没成、跑了多久、谁点的"这一层。
            # `trigger` 是 MySQL 保留字，这一栏叫 fired_by。
            # **这一张表不挂外键**——两张配置子表挂外键是为了"删掉规划时目标跟着消失"，
            # 而留痕要的恰恰相反：它要比配置活得久。更要命的是 `liveness_probe` 此刻在库里
            # 还没有配置行（没人保存过那份定时设置，页面给的是默认档），挂了外键的话，
            # 「探测」按钮上一次就往 job_runs 插一行，撞 1452 变成 500——记痕的那张表
            # 把自己记录的那个动作打挂了。job_key 的合法性由 jobs.start_run 按 JOB_KEYS 判。
            "CREATE TABLE IF NOT EXISTS job_runs ("
            "id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, "
            "job_key VARCHAR(32) NOT NULL COMMENT '哪个任务；取值与代码里的 JOB_KEYS 同源，"
            "没有配置行的任务也要记下手点的那一轮', "
            "started_at DATETIME NOT NULL COMMENT '这一轮开始的时刻', "
            "finished_at DATETIME NULL COMMENT '结束的时刻；还在跑就是 NULL', "
            "duration_ms INT UNSIGNED NULL COMMENT '跑了多久', "
            "fired_by ENUM('schedule','manual') NOT NULL COMMENT '到点自己跑的还是人点的', "
            "actor VARCHAR(64) NULL COMMENT '人点的是谁；排程固定写 scheduler', "
            "status ENUM('running','ok','failed','skipped') NOT NULL "
            "COMMENT 'skipped=没抢到锁或表达式读不出，不算失败', "
            "rows_written INT UNSIGNED NULL COMMENT '这一轮往自己的留痕表里写了几行', "
            "error VARCHAR(255) NULL COMMENT '失败原因一句话', "
            "KEY idx_job_runs_key_started (job_key, started_at)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='定时任务运行留痕：一次运行一行，所有任务共用这张'",
            "UPDATE db_meta SET meta_value = '1.30' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(column_width("scheduled_jobs", "cron_expr", 64),
                          column_exists("scheduled_jobs", "last_run_at"),
                          column_exists("scheduled_jobs", "last_finish_at"),
                          column_exists("scheduled_jobs", "last_status"),
                          column_exists("scheduled_jobs", "last_error"),
                          table_exists("job_runs")),
    ),
    Migration(
        mid="0039_drop_scheduled_scan_and_dead_settings",
        desc="定时扫描这条支路整条删净（用户 2026-11-17 点的：弹窗删、两接口删、排程不再登记）："
             "删 scheduled_jobs 里 job_key='ip_scan' 那一行（删时 enabled=1、cron='0 * * * *'、"
             "updated_by=admin），名下目标行随外键 CASCADE；再删 system_settings 里六条没有读者的种子"
             "——留一行没人读的数就是让人改一个不会生效的开关；系统设置副标题同步。"
             "手动探测仍往 job_runs 记痕，旧两张扫描表照 0037 归档。",
        stmts=[
            # 主行一处删，目标行不写 DELETE：`fk_job_seg_job` 就是为"配置没了目标跟着没"建的。
            # 删掉的这一行不是草稿——它是 enabled=1 + `0 * * * *`，排程进程一旦启动就会每小时
            # 向 509 枚真实地址发一轮 ICMP。用户点的是"整条支路删净"，所以这一行就此没了；
            # 要再要定时扫描得重新保存一份配置，那是新决定，不是从旧行里读出来的。
            "DELETE FROM scheduled_jobs WHERE job_key = 'ip_scan'",
            # 六条：sync.pve_interval_seconds / liveness.ping_interval_seconds /
            # liveness.ping_timeout_seconds / liveness.fail_threshold / notify.email.enabled /
            # notify.email.smtp。代码里没有任何一处 SELECT 它们，也没有 SMTP 通道。
            # `recycle.remind_days_before`（本轮接上读者）与 `recycle.deadline_days`
            # （回收清单在读）两条留在库里。
            "DELETE FROM system_settings WHERE setting_key IN ("
            "'sync.pve_interval_seconds', 'liveness.ping_interval_seconds', "
            "'liveness.ping_timeout_seconds', 'liveness.fail_threshold', "
            "'notify.email.enabled', 'notify.email.smtp')",
            # 副标题里那句「同步周期」「通知渠道」指的正是这六条，改文案是迁移不是改字符串：
            # 这一栏存在库里，人工改过就别再覆盖。
            "UPDATE nav_menus SET desc_text = '存活探测定时与到期提醒的可视化配置' "
            "WHERE menu_key = 'settings' "
            "AND desc_text = '同步周期、探测阈值、到期提醒与通知渠道可视化配置'",
            "UPDATE db_meta SET meta_value = '1.31' WHERE meta_key = 'schema_version'",
        ],
    ),
    Migration(
        mid="0040_reminder_reads",
        desc="新建 reminder_reads：到期提醒的已读，一行=一个人读过一台机器的某一次到期，"
             "主键 (user_id, vm_id, expiry_date)。提醒本体不落库——它是（到期日, 今天, 窗口天数）"
             "的派生值，存下来就凭空多出第二份真值，续期、改窗口、注销都没法把旧行纠正过来；"
             "只有「谁读过」是既成事实，才配占一行。键里带到期日：机器续期之后旧的已读"
             "不许压住新的提醒。",
        stmts=[
            "CREATE TABLE IF NOT EXISTS reminder_reads ("
            "user_id BIGINT UNSIGNED NOT NULL COMMENT '谁读的', "
            "vm_id BIGINT UNSIGNED NOT NULL COMMENT '哪台机器的到期提醒', "
            "expiry_date DATE NOT NULL COMMENT '读的是哪一次到期；到期日一变这一行就不再压住新的提醒', "
            "read_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '读的时刻', "
            "PRIMARY KEY (user_id, vm_id, expiry_date), "
            "CONSTRAINT fk_reminder_read_user FOREIGN KEY (user_id) REFERENCES users(id) "
            "ON DELETE CASCADE, "
            "CONSTRAINT fk_reminder_read_vm FOREIGN KEY (vm_id) REFERENCES vms(id) "
            "ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='到期提醒的已读：提醒读时现算，这里只存谁读过哪一次到期'",
            "UPDATE db_meta SET meta_value = '1.32' WHERE meta_key = 'schema_version'",
        ],
        present=table_exists("reminder_reads"),
    ),
    Migration(
        mid="0041_probe_settings",
        desc="补回三条采集与探测的配置键（sync.pve_interval_minutes=10 / liveness.probe_interval_sec=60 "
             "/ liveness.connect_timeout_sec=10），这一回每一栏都有真读者：前两条由排程进程每个心跳"
             "现读，第三条就是探测那一轮发出去时用的那份预算。0039 删掉的是「页面摆着输入框、代码里"
             "没人读」那一档，用户 2026-11-18 明确要这些数做成真实的，所以按新的口径补回来"
             "（INSERT IGNORE：人工改过的值不覆盖）。",
        stmts=[
            # 值直接写成 JSON 整数（与 recycle.* 那两条同一种写法），读侧 `jobs.int_settings` 认。
            "INSERT IGNORE INTO system_settings (setting_key, value_json, description, updated_by) "
            "VALUES ('sync.pve_interval_minutes', '10', 'PVE 台账同步周期（分钟）', 'system'), "
            "('liveness.probe_interval_sec', '60', '存活探测周期（秒）', 'system'), "
            "('liveness.connect_timeout_sec', '10', '探测超时阈值（秒）', 'system')",
            "UPDATE db_meta SET meta_value = '1.33' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(setting_exists("sync.pve_interval_minutes"),
                          setting_exists("liveness.probe_interval_sec"),
                          setting_exists("liveness.connect_timeout_sec")),
    ),
    Migration(
        mid="0042_audit_job_run",
        desc="vm_change_logs.event_type 追加一档 'job_run'：平台每一轮任务开跑与收尾都往审计"
             "时间线里补一行（用户 2026-11-18 点的「当平台任何的任务触发时，同时落入平台的审计日志」）。"
             "这些行没有对应机器（vm_id 与四栏快照全空），所以按机器聚合那一页要把它们排除掉，"
             "否则那台不存在的「机器」会落进「无数据源」桶里冒充一台。",
        stmts=[
            "ALTER TABLE vm_change_logs MODIFY COLUMN event_type "
            "ENUM('sync_change','manual_edit','liveness_change','pwd_access','job_run') NOT NULL "
            "COMMENT '采集变更/人工登记/状态跃迁/密码访问/任务运行'",
            "UPDATE db_meta SET meta_value = '1.34' WHERE meta_key = 'schema_version'",
        ],
        present=enum_has_member("vm_change_logs", "event_type", "job_run"),
    ),
    Migration(
        mid="0043_email_channel",
        desc="新建 email_logs：一封信一个收件人一行，记服务器收没收下、回码是几（凭证不进这张表，"
             "正文也不进）。并补种 notify.email.enabled=false。0039 删掉那两条 notify.* 是因为"
             "页面摆着输入框、代码里零读者；本轮 SMTP 通道真的建起来了（app/mail.py），"
             "开关成了发送入口的总闸，另外四栏每封信现读，所以按新口径把开关种回来。",
        stmts=[
            # 与 job_runs 同一口径：留痕要比配置和收件人都活得久，所以一个外键都不挂。
            # recipient 尤其不能挂——测试发送的收件人可以压根不是 users 里的某个人。
            "CREATE TABLE IF NOT EXISTS email_logs ("
            "id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, "
            "sent_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '投递的时刻（会话时区）', "
            "kind VARCHAR(32) NOT NULL COMMENT '哪条通道发的；取值与代码里的 MAIL_KINDS 同源，"
            "本轮只有 test', "
            "recipient VARCHAR(254) NOT NULL COMMENT '收件人地址；一封一行，部分收件人被拒时"
            "只有那几行 ok=0', "
            "subject VARCHAR(255) NOT NULL COMMENT '邮件主题；正文不落库，它是配置的派生值', "
            "ok TINYINT(1) NOT NULL COMMENT '1=服务器收下了这个收件人，不等于人已读到', "
            "smtp_code SMALLINT UNSIGNED NULL COMMENT '" + EMAIL_CODE_COMMENT + "', "
            "error VARCHAR(255) NULL COMMENT '失败原因一句话，绝不含凭证', "
            "actor VARCHAR(64) NULL COMMENT '人点的是谁；排程固定写 scheduler', "
            "KEY idx_email_logs_sent (sent_at), "
            "KEY idx_email_logs_recipient (recipient)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='邮件发送留痕：一封信一个收件人一行，发没发出去以这张表为准'",
            # 开关的初值写 false：邮件是一条会往平台外发东西的通道，默认不开着。
            "INSERT IGNORE INTO system_settings (setting_key, value_json, description, updated_by) "
            "VALUES ('notify.email.enabled', 'false', '邮件通知总开关', 'system')",
            "UPDATE db_meta SET meta_value = '1.35' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(table_exists("email_logs"), setting_exists("notify.email.enabled")),
    ),
    Migration(
        mid="0044_email_code_comment",
        desc="email_logs.smtp_code 的注释原来写「服务器最后回的那个数」，是句空头承诺：这版 smtplib "
             "的连接对象上不挂回码，发成功那一侧根本读不到数，那一栏只能留 NULL。真正拿得到回码的"
             "只有失败——异常对象带 smtp_code。注释改成写清「只有失败侧有值」，省得将来有人看见一栏"
             "NULL 以为漏采。表是本轮 0043 刚建的，这里只改注释，不动数据。",
        stmts=[
            "ALTER TABLE email_logs MODIFY COLUMN smtp_code SMALLINT UNSIGNED NULL "
            "COMMENT '" + EMAIL_CODE_COMMENT + "'",
            "UPDATE db_meta SET meta_value = '1.36' WHERE meta_key = 'schema_version'",
        ],
        present=column_comment_is("email_logs", "smtp_code", EMAIL_CODE_COMMENT),
    ),
    Migration(
        mid="0045_settings_align_page",
        desc="按系统设置页可填参数重排配置表：删掉页面没有那一栏的 recycle.deadline_days"
             "（用户 2026-11-20「处置期限这个配置在我们设置里面没有配置项，直接删除该记录」），"
             "补种页面有开关而库里没有的 notify.station.enabled=true（站内通知总闸，"
             "读者在 settings.py 的提醒名单那一侧）。",
        stmts=[
            # 页面摆的每一栏都得有读者，反过来库里也不该留着页面够不着的键：
            # 那一行留着，运维在页面上找不到它、却在库里看得见一个 14，两张皮。
            "DELETE FROM system_settings WHERE setting_key = 'recycle.deadline_days'",
            # INSERT IGNORE：万一人工已经建过这一行，不覆盖他填的值。
            "INSERT IGNORE INTO system_settings (setting_key, value_json, description, updated_by) "
            "VALUES ('notify.station.enabled', 'true', '站内用户级通知开关', 'system')",
            "UPDATE db_meta SET meta_value = '1.37' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(setting_absent("recycle.deadline_days"),
                          setting_exists("notify.station.enabled")),
    ),
    Migration(
        mid="0046_scheduler_state",
        desc="新建 scheduler_state（只有一行）：排程进程把「我是谁、几点起来、最后一次心跳」写进"
             "这一行，API 进程读它来判那颗「运行正常」。用户 2026-11-20：状态显示要证明的不是"
             "进程活着，而是它活着并且按点在拉任务——所以心跳必须挂在独立的 job 上，"
             "一轮任务跑三分半钟不许让灯变脸。",
        stmts=[
            # 一行足矣：全站只有一个排程进程，多一行就得多问一次"该信哪一行"。
            # started_at 由库里 NOW() 落，是因为它同时是"流水为空"时到点判据的基准——
            # 那个基准过去用 time.monotonic()，是进程自己的墙，与库里的时刻不同源。
            "CREATE TABLE IF NOT EXISTS scheduler_state ("
            "id TINYINT UNSIGNED NOT NULL PRIMARY KEY COMMENT '恒为 1：这张表只有一行',"
            "pid INT NOT NULL COMMENT '排程进程的进程号；两个进程抢着写这一行时它是对不上的那一个',"
            "hostname VARCHAR(255) NOT NULL COMMENT '哪台机器上的进程在排程',"
            "started_at DATETIME NOT NULL COMMENT '本进程启动时刻（库里 NOW() 落的），也是空流水时的起算基准', "
            "last_heartbeat_at DATETIME NOT NULL COMMENT '最后一次心跳，与任务跑到哪一步无关', "
            "tick_seconds SMALLINT UNSIGNED NOT NULL COMMENT '判到点的间隔，写库是为了让页面看见排程进程怎么活的', "
            "heartbeat_seconds SMALLINT UNSIGNED NOT NULL COMMENT '心跳间隔', "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='排程进程心跳：只有一行，说此刻是哪个进程在排程、它还活着吗'",
            "UPDATE db_meta SET meta_value = '1.38' WHERE meta_key = 'schema_version'",
        ],
        present=table_exists("scheduler_state"),
    ),
    Migration(
        mid="0047_audit_subject_batch",
        desc="审计留痕补上「对谁、干了什么、哪一批、从哪来」：object_type/object_ref/object_label/"
             "action/batch_no/operator_ip 六栏 + event_type 加 platform_op 档 + 三条索引。"
             "第九十三轮（用户 2026-11-21「改了 PVE 同步周期却没有用户操作记录」）：改配置、"
             "动账号这些平台侧动作压根没有写入者。历史行一律留空不回填——这张表只插不改，"
             "空值由读侧按老判据现算，昨天的时间线一行都不许因为这次改表而变样。",
        stmts=[
            # 一条 ALTER 改完：MySQL 8.0 的 DDL 是原子的，六栏 + 枚举 + 索引要么一起成，
            # 要么一起没有——分四条语句就跑出一半的结构，那比不迁更坏。
            "ALTER TABLE vm_change_logs "
            "MODIFY event_type ENUM('sync_change','manual_edit','liveness_change',"
            "'pwd_access','job_run','platform_op') NOT NULL "
            "COMMENT '这一行是谁发的：sync_change=数据源采集、manual_edit=人工改台账、"
            "pwd_access=Root 凭据、job_run=平台任务、platform_op=平台侧的用户操作；"
            "页面那四档分类由 app/audit.py 现算，不存这里', "
            "ADD COLUMN object_type ENUM('vm','user','team','pve_host','segment','setting',"
            "'job','platform') NULL "
            "COMMENT '关联对象是哪一类。0047 之前的行为空，读侧退回老判据现算' "
            "AFTER event_type, "
            "ADD COLUMN object_ref VARCHAR(64) NULL "
            "COMMENT '对象的主键或配置键（users.id、system_settings.setting_key 这种）。"
            "虚拟机那些行不填：它的身份已经在快照六栏里，抄第二份就是两个真值' "
            "AFTER object_type, "
            "ADD COLUMN object_label VARCHAR(255) NULL "
            "COMMENT '对象当时叫什么名字。故意不挂外键：这张表要活过被记对象的死亡' "
            "AFTER object_ref, "
            "ADD COLUMN action VARCHAR(32) NULL "
            "COMMENT '动作档位，取值与中文只在 app/oplog.ACTION_LABEL 有一份。"
            "不建 ENUM：动词表以后会长，多一档不该动一次 DDL' "
            "AFTER object_label, "
            "ADD COLUMN batch_no CHAR(32) NULL "
            "COMMENT '同一次操作写下的多条留痕共用这一把号（一次请求一把）。"
            "0047 之前的行没有批次可言，留空而不是补一把假号' "
            "AFTER operator, "
            "ADD COLUMN operator_ip VARCHAR(45) NULL "
            "COMMENT '操作来源 IP，取反代转发头的第一跳；采集与排程进程没有来源，留空' "
            "AFTER batch_no, "
            "ADD KEY idx_logs_batch (batch_no), "
            "ADD KEY idx_logs_object (object_type, occurred_at), "
            "ADD KEY idx_logs_operator (operator, occurred_at)",
            "UPDATE db_meta SET meta_value = '1.39' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(
            column_exists("vm_change_logs", "object_type"),
            column_exists("vm_change_logs", "object_ref"),
            column_exists("vm_change_logs", "object_label"),
            column_exists("vm_change_logs", "action"),
            column_exists("vm_change_logs", "batch_no"),
            column_exists("vm_change_logs", "operator_ip"),
            index_exists("vm_change_logs", "idx_logs_batch"),
            index_exists("vm_change_logs", "idx_logs_object"),
            index_exists("vm_change_logs", "idx_logs_operator"),
        ),
    ),
    Migration(
        mid="0048_audit_access_events",
        desc="审计留痕补上「访问记录」那一路的写入者：event_type 追加 auth_event（登录、登出、"
             "会话过期）与 page_view（页面访问）两档，object_type 追加 page 一档。"
             "第九十四轮（用户 2026-11-21「每个用户的每个操作都要进入审计」）：只在枚举尾部"
             "追加成员，已写的 1500 余行一个字节都不动；不另立新表——那两档与其余留痕读的是"
             "同一套筛选、同一个时间线，拆两张表就要在页面上拼第二份。",
        stmts=[
            # 追加在末尾是这一条迁移全部的安全性所在：ENUM 存的是成员序号，中间插入或重排会
            # 把已写下的每一行改指到别的成员上，尾部追加不会。两条 MODIFY 同一条 ALTER：
            # MySQL 8.0 的 DDL 原子，要么两栏一起成，要么一栏都不动。
            "ALTER TABLE vm_change_logs "
            "MODIFY event_type ENUM('sync_change','manual_edit','liveness_change',"
            "'pwd_access','job_run','platform_op','auth_event','page_view') NOT NULL "
            "COMMENT '这一行是谁发的：sync_change=数据源采集、manual_edit=人工改台账、"
            "pwd_access=Root 凭据、job_run=平台任务、platform_op=平台侧的用户操作、"
            "auth_event=登录与会话、page_view=谁打开了哪一页；页面那几档分类由 "
            "app/audit.py 现算，不存这里', "
            "MODIFY object_type ENUM('vm','user','team','pve_host','segment','setting',"
            "'job','platform','page') NULL "
            "COMMENT '关联对象是哪一类。page 只有访问记录那些行用（对象是菜单那一页）。"
            "0047 之前的行为空，读侧退回老判据现算'",
            "UPDATE db_meta SET meta_value = '1.40' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(
            enum_has_member("vm_change_logs", "event_type", "auth_event"),
            enum_has_member("vm_change_logs", "event_type", "page_view"),
            enum_has_member("vm_change_logs", "object_type", "page"),
        ),
    ),
    Migration(
        mid="0049_notification_reads",
        desc="新建 notification_reads：通知中心四类通知的已读。第九十五轮（用户 2026-11-22"
             "「通知中心整页都是 mock，做它的后端」）。四类通知本体一行都不落库——告警说的"
             "是「这台机器现在失联」、到期说的是「到期日进了窗口」，都是判据的派生值，"
             "存下来就是第二份真值，事实一变没人纠正它。只有「谁看过哪一条」是既成事实，"
             "所以这张表只有四栏。到期那一类不在这里：它的已读已住在 reminder_reads，"
             "两个页签点的是同一件事。旧的 notifications 表本轮不动。",
        stmts=[
            # 主键 (user_id, kind, note_key)：一行 = 一个人对一条通知的某一次发生按过已读。
            # 唯一索引就是主键，所以重复点同一行天然幂等，不需要额外的唯一键。
            # note_key 存的是**发生签名**（<对象>:<让它成为新事实的那一天>），不存标题正文：
            # 那些是判据的派生值，抄一份进库就会过期。签名带日期与 reminder_reads 主键带
            # expiry_date 同一套道理——失联第二天还失联是新的一天里那条没做完的事，
            # 一条永久已读会把这台机器从此静音。
            # 故意不给签名里的对象建外键：一行已读比它指的机器活得久是常态，不是异常。
            "CREATE TABLE IF NOT EXISTS notification_reads ("
            "user_id BIGINT UNSIGNED NOT NULL COMMENT '谁读的', "
            "kind ENUM('alert','recycle','todo') NOT NULL "
            "COMMENT '哪一类通知的已读：告警 / 回收提醒 / 待办。到期不在这里，它的已读在 "
            "reminder_reads，两处各记一份迟早打脸', "
            "note_key VARCHAR(96) NOT NULL "
            "COMMENT '发生签名（<对象>:<让它成为新事实的那一天>），构造唯一出处在 app/notify.py',"
            "read_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '读的时刻', "
            "PRIMARY KEY (user_id, kind, note_key), "
            "KEY idx_note_reads_time (user_id, read_at), "
            "CONSTRAINT fk_note_reads_user FOREIGN KEY (user_id) REFERENCES users(id) "
            "ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='通知中心的已读：四类通知读时现算，这里只存谁看过哪一条的哪一次'",
            "UPDATE db_meta SET meta_value = '1.41' WHERE meta_key = 'schema_version'",
        ],
        present=table_exists("notification_reads"),
    ),
    Migration(
        mid="0050_menu_standard_routes",
        desc="菜单 route_path 换成前端的标准页面地址（/inventory→/assets/virtual-machines "
             "这类十栏，menu_key 一字未动）。第一百轮（用户 2026-11-24 前端换成 React Router，"
             "见 frontend-v2/docs/frontend-routing.md §1）：路由表归前端一份，库里这一栏只剩"
             "展示与旧地址别名，存旧路径会让审计「页面访问」记一条前端已不再用的地址。"
             "只改数据不动结构；历史审计行不回改——那一行记的是当时那一栏的值。",
        stmts=[
            # 一栏一条 UPDATE，按有唯一键的 menu_key 定位；地址全来自上面那份代码里的常量，
            # 没有一处拼外部输入。两条本来就是标准地址的（dashboard/notifications）照写不误：
            # 清单要能整份代表"库里这一摞应该长什么样"，漏两栏就成了第二份判据。
            *[f"UPDATE nav_menus SET route_path = '{path}' WHERE menu_key = '{key}'"
              for key, path in MENU_ROUTES],
            "UPDATE db_meta SET meta_value = '1.42' WHERE meta_key = 'schema_version'",
        ],
        present=menu_routes_are(MENU_ROUTES),
    ),
    Migration(
        mid="0051_node_storage_focus",
        desc="新建 node_storage_focus：物理机面板「关注存储」从浏览器搬到库里，按（数据源, 节点）"
             "一行、全站共用一份。第一百零五轮（用户 2026-11-25「换个浏览器、清一下缓存又得重新"
             "设置，这个不用区分用户」）。没有这一行 = 自动选择，存空数组 = 明确一个都不关注。",
        stmts=[
            # 建表语句与 sql/01_schema.sql §13k 同一份（新库走基线、老库走这里）。
            # 故意不建 users 外键、也不存 updated_by：这一份是全站共用的展示口径，
            # 谁改的那一问审计页答得出来，抄进库就是第二份真值。
            "CREATE TABLE IF NOT EXISTS node_storage_focus ("
            "source_host_id BIGINT UNSIGNED NOT NULL COMMENT '哪个数据源。节点名跨集群会重复"
            "（现场两个集群都叫 node-01），只按节点名会把两台并成一台', "
            "node VARCHAR(64) NOT NULL COMMENT 'PVE 节点名。读不到节点清单的那一台不进这张表"
            "——它本轮也没有存储池可关注', "
            "storage_names JSON NOT NULL COMMENT '关注哪几个存储池，存 PVE 的 storage id 而不是"
            "显示名。空数组 = 明确一个都不关注；没有这一行 = 自动选择', "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP "
            "COMMENT '最后一次改的时刻；是谁改的去审计页查，这里不抄第二份', "
            "PRIMARY KEY (source_host_id, node), "
            "CONSTRAINT fk_focus_source FOREIGN KEY (source_host_id) REFERENCES pve_hosts(id) "
            "ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='物理机面板关注存储：全站共用，按（数据源, 节点）一行'",
            "UPDATE db_meta SET meta_value = '1.43' WHERE meta_key = 'schema_version'",
        ],
        present=table_exists("node_storage_focus"),
    ),
    Migration(
        mid="0052_host_key_fingerprint",
        desc="pve_hosts 加 ssh_host_key_fp：物理机面板那条 SSH 通道的指纹原先只住在 .env，"
             "5 个数据源只有 2 枚，另三台因没指纹根本不开采集。第一百零九轮把指纹搬进库："
             "接入数据源时只握手建档，变更了要人显式接受；连接测试（REST:8006）不碰这一栏。",
        stmts=[
            "ALTER TABLE pve_hosts ADD COLUMN ssh_host_key_fp VARCHAR(64) NULL "
            "COMMENT '主机密钥指纹（MD5 十六进制）：只握手不发口令时读回，之后每次采集比对，"
            "对不上就在发口令之前断开' AFTER account",
            # 现有两枚按 .env 原值种入（沿用已经信了的那把，不新建信任）
            *_seed_host_key_stmts(),
            "UPDATE db_meta SET meta_value = '1.44' WHERE meta_key = 'schema_version'",
        ],
        present=column_exists("pve_hosts", "ssh_host_key_fp"),
    ),
    Migration(
        mid="0053_owner_type_project",
        desc="vms.owner_type 追加 'project'（项目）：台账登记页原先只有团队/个人两档。第一百一十轮"
             "用户「项目其实是建立在团队之上的，选项目时归属对象直接复用团队即可」。新档加在枚举"
             "尾部，历史行一个字节没动；归属对象那栏存法不变（还是名字文本），项目档填的也是团队名。",
        stmts=[
            "ALTER TABLE vms MODIFY COLUMN owner_type "
            "ENUM('team','personal','project') NULL",
            "UPDATE db_meta SET meta_value = '1.45' WHERE meta_key = 'schema_version'",
        ],
        present=enum_has_member("vms", "owner_type", "project"),
    ),
    Migration(
        mid="0054_projects",
        desc="新建 projects + project_members，用户管理页在团队管理后面加一页项目管理。第一百一十"
             "一轮用户「后端逻辑和团队管理基本一致，不同的是一个用户可以加入多个不同的项目」——"
             "这句差别落在结构上就是关联表：成员不能像 users.team_id 那样占一个人的一栏。"
             "vm_change_logs.object_type 尾部追加 project 一档，这一路的留痕才进得了审计。",
        stmts=[
            # 与 01_schema.sql 的 2b/2c 逐字对齐（新库以那一栏为准，老库走这一条）
            "CREATE TABLE IF NOT EXISTS projects ("
            "id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, "
            "name VARCHAR(64) NOT NULL COMMENT '项目名称', "
            "leader_user_id BIGINT UNSIGNED NULL COMMENT '负责人，引用 users.id', "
            "note VARCHAR(255) NULL, "
            "status TINYINT NOT NULL DEFAULT 1 COMMENT '1=启用 0=停用', "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP, "
            "UNIQUE KEY uk_projects_name (name), "
            "KEY idx_projects_leader (leader_user_id), "
            "CONSTRAINT fk_projects_leader FOREIGN KEY (leader_user_id) REFERENCES users(id) "
            "ON DELETE SET NULL"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='项目清单'",
            # 一个用户可加入多个项目，所以（项目, 用户）做主键。两边都级联删除：这一行只是
            # "两者之间的一次加入"，任一方没了它就没有载体——与 users.team_id 的 SET NULL 不同，
            # 那一栏说的是"这个人现在归谁"，删团队要留空归属而不是删掉人。
            "CREATE TABLE IF NOT EXISTS project_members ("
            "project_id BIGINT UNSIGNED NOT NULL, "
            "user_id BIGINT UNSIGNED NOT NULL, "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '加入时刻', "
            "PRIMARY KEY (project_id, user_id), "
            "KEY idx_pm_user (user_id), "
            "CONSTRAINT fk_pm_project FOREIGN KEY (project_id) REFERENCES projects(id) "
            "ON DELETE CASCADE, "
            "CONSTRAINT fk_pm_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci "
            "COMMENT='项目成员（多对多）'",
            # 尾部追加：ENUM 存成员序号，中间插入会把已写下的行改指到别的对象类型上
            "ALTER TABLE vm_change_logs MODIFY object_type "
            "ENUM('vm','user','team','pve_host','segment','setting','job','platform','page',"
            "'project') NULL "
            "COMMENT '关联对象是哪一类。page 只有访问记录那些行用（对象是菜单那一页）；"
            "project 是第一百一十一轮的项目清单（projects.id）。0047 之前的行为空，"
            "读侧退回老判据现算'",
            "UPDATE db_meta SET meta_value = '1.46' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(
            table_exists("projects"),
            table_exists("project_members"),
            enum_has_member("vm_change_logs", "object_type", "project"),
        ),
    ),
    Migration(
        mid="0055_notification_inbox",
        desc="新增可审计通知收件箱的事件、收件人、投递与操作四表；旧动态通知表保留以便回退。",
        stmts=[
            "CREATE TABLE IF NOT EXISTS notification_events ("
            "id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, open_key VARCHAR(191) NULL, kind VARCHAR(32) NOT NULL, "
            "severity ENUM('critical','high','medium','low') NOT NULL DEFAULT 'medium', title VARCHAR(255) NOT NULL, detail TEXT NULL, "
            "resource_type VARCHAR(32) NULL, resource_id VARCHAR(64) NULL, resource_label VARCHAR(255) NULL, vm_id BIGINT UNSIGNED NULL, "
            "source_host_id BIGINT UNSIGNED NULL, observed_at DATETIME NULL, origin ENUM('live','cutover') NOT NULL DEFAULT 'live', "
            "state ENUM('open','claimed','resolved','closed') NOT NULL DEFAULT 'open', claimed_by BIGINT UNSIGNED NULL, claimed_at DATETIME NULL, "
            "resolved_at DATETIME NULL, closed_at DATETIME NULL, resolution_note VARCHAR(1000) NULL, payload JSON NULL, "
            "next_remind_at DATETIME NULL, last_reminded_at DATETIME NULL, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP, "
            "UNIQUE KEY uk_notification_open_key (open_key), KEY idx_notification_events_state (state, created_at), "
            "KEY idx_notification_events_kind (kind, created_at), KEY idx_notification_events_remind (state, next_remind_at), "
            "KEY idx_notification_events_vm (vm_id, created_at), "
            "CONSTRAINT fk_notification_events_vm FOREIGN KEY (vm_id) REFERENCES vms(id) ON DELETE SET NULL, "
            "CONSTRAINT fk_notification_events_source FOREIGN KEY (source_host_id) REFERENCES pve_hosts(id) ON DELETE SET NULL, "
            "CONSTRAINT fk_notification_events_claimed FOREIGN KEY (claimed_by) REFERENCES users(id) ON DELETE SET NULL"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='通知事件：可追溯事实'",
            "CREATE TABLE IF NOT EXISTS notification_recipients ("
            "id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, event_id BIGINT UNSIGNED NOT NULL, user_id BIGINT UNSIGNED NULL, "
            "recipient_name VARCHAR(128) NOT NULL, recipient_email VARCHAR(128) NULL, recipient_role ENUM('system_group','owner') NOT NULL, "
            "in_app_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, read_at DATETIME NULL, acknowledged_at DATETIME NULL, "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE KEY uk_notification_recipient (event_id, user_id), "
            "KEY idx_notification_recipient_inbox (user_id, read_at, created_at), "
            "CONSTRAINT fk_notification_recipients_event FOREIGN KEY (event_id) REFERENCES notification_events(id) ON DELETE CASCADE, "
            "CONSTRAINT fk_notification_recipients_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='通知收件人与阅读事实'",
            "CREATE TABLE IF NOT EXISTS notification_deliveries ("
            "id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, delivery_key VARCHAR(191) NOT NULL, event_id BIGINT UNSIGNED NOT NULL, "
            "recipient_id BIGINT UNSIGNED NOT NULL, channel ENUM('station','email') NOT NULL, purpose ENUM('initial','reminder') NOT NULL, "
            "status ENUM('queued','sending','sent','failed','blocked') NOT NULL DEFAULT 'queued', attempts SMALLINT UNSIGNED NOT NULL DEFAULT 0, "
            "available_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, locked_at DATETIME NULL, sent_at DATETIME NULL, error VARCHAR(255) NULL, "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP, "
            "UNIQUE KEY uk_notification_delivery_key (delivery_key), KEY idx_notification_deliveries_queue (channel, status, available_at), "
            "KEY idx_notification_deliveries_event (event_id, created_at), "
            "CONSTRAINT fk_notification_deliveries_event FOREIGN KEY (event_id) REFERENCES notification_events(id) ON DELETE CASCADE, "
            "CONSTRAINT fk_notification_deliveries_recipient FOREIGN KEY (recipient_id) REFERENCES notification_recipients(id) ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='通知投递结果'",
            "CREATE TABLE IF NOT EXISTS notification_actions ("
            "id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, event_id BIGINT UNSIGNED NOT NULL, actor_id BIGINT UNSIGNED NULL, "
            "actor_name VARCHAR(128) NOT NULL, action ENUM('created','read','acknowledged','claimed','resolved','closed','comment','reminded','condition_cleared') NOT NULL, "
            "note VARCHAR(1000) NULL, detail JSON NULL, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "KEY idx_notification_actions_event (event_id, created_at), "
            "CONSTRAINT fk_notification_actions_event FOREIGN KEY (event_id) REFERENCES notification_events(id) ON DELETE CASCADE, "
            "CONSTRAINT fk_notification_actions_actor FOREIGN KEY (actor_id) REFERENCES users(id) ON DELETE SET NULL"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='通知操作时间线'",
            "INSERT INTO system_settings (setting_key, value_json, description, updated_by) VALUES "
            "('notify.inbox.cutover_done', 'false', '事件型通知收件箱切换基线是否已建立', 'system') "
            "ON DUPLICATE KEY UPDATE description = VALUES(description)",
            "UPDATE db_meta SET meta_value = '1.47' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(table_exists("notification_events"), table_exists("notification_recipients"),
                          table_exists("notification_deliveries"), table_exists("notification_actions")),
    ),
    Migration(
        mid="0056_notification_actions_unclaimed",
        desc="notification_actions.action 枚举追加 unclaimed（认领超时自动退回）与 recipient_synced（补发收件人）。",
        stmts=[
            # 尾部追加：ENUM 存成员序号，中间插入会把已写下的行改指到别的动作上
            "ALTER TABLE notification_actions MODIFY action "
            "ENUM('created','read','acknowledged','claimed','resolved','closed','comment',"
            "'reminded','condition_cleared','unclaimed','recipient_synced') NOT NULL "
            "COMMENT 'unclaimed：认领超过 48 小时未关闭，系统自动退回 open（历史认领行不删，"
            "这里只追加一行说明退回这件事）；recipient_synced：事件仍开放时，系统管理组新成员"
            "或 VM 新负责人被补发为收件人'",
            "UPDATE db_meta SET meta_value = '1.48' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(enum_has_member("notification_actions", "action", "unclaimed"),
                          enum_has_member("notification_actions", "action", "recipient_synced")),
    ),
    Migration(
        mid="0057_notification_remind_cycle",
        desc="notification_events/notification_actions 加 remind_cycle：催办封顶 7 次，认领超时退回后重新计数。",
        stmts=[
            "ALTER TABLE notification_events ADD COLUMN remind_cycle INT UNSIGNED NOT NULL DEFAULT 0 "
            "COMMENT '当前催办周期号，从 0 起。认领超时自动退回 open 时 +1——催办次数按"
            "（event_id, 这个周期号）数，退回之后天然从 0 开始重算，不必清理历史 reminded 记录' "
            "AFTER next_remind_at",
            "ALTER TABLE notification_actions ADD COLUMN remind_cycle INT UNSIGNED NULL "
            "COMMENT '只有 action=reminded 的行才写：这一次催办发生在事件的第几个周期"
            "（抄自 notification_events.remind_cycle 当时的值）。其余动作留 NULL，不参与计数' "
            "AFTER action",
            "UPDATE db_meta SET meta_value = '1.49' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(column_exists("notification_events", "remind_cycle"),
                          column_exists("notification_actions", "remind_cycle")),
    ),
    Migration(
        mid="0058_notification_delivery_batch",
        desc="通知邮件投递记录增加批次标识，汇总邮件可与逐事件投递状态及发送尝试对应。",
        stmts=[
            "ALTER TABLE notification_deliveries ADD COLUMN batch_id VARCHAR(64) NULL "
            "COMMENT '同一封汇总邮件对应的投递批次' AFTER recipient_id, ADD KEY idx_notification_deliveries_batch (batch_id)",
            "UPDATE db_meta SET meta_value = '1.50' WHERE meta_key = 'schema_version'",
        ],
        present=column_exists("notification_deliveries", "batch_id"),
    ),
    Migration(
        mid="0059_notification_delivery_skipped",
        desc="邮件投递记录增加 skipped 状态：邮件通道关闭时只记审计，不进入发送队列。",
        stmts=[
            "ALTER TABLE notification_deliveries MODIFY status ENUM('queued','sending','sent','failed','blocked','skipped') NOT NULL DEFAULT 'queued'",
            "UPDATE db_meta SET meta_value = '1.51' WHERE meta_key = 'schema_version'",
        ],
        present=enum_has_member("notification_deliveries", "status", "skipped"),
    ),
    Migration(
        mid="0060_email_delivery_audit",
        desc="审计事件类型增加邮件投递，用于在系统事件中记录实际邮件发送结果。",
        stmts=[
            "ALTER TABLE vm_change_logs MODIFY event_type ENUM('sync_change','manual_edit','liveness_change','pwd_access','job_run','platform_op','auth_event','page_view','email_delivery') NOT NULL",
            "UPDATE db_meta SET meta_value = '1.52' WHERE meta_key = 'schema_version'",
        ],
        present=enum_has_member("vm_change_logs", "event_type", "email_delivery"),
    ),
    Migration(
        mid="0061_notification_manual_delivery",
        desc="通知增加独立手动邮件投递类型及收件邮箱快照。",
        stmts=[
            "ALTER TABLE notification_deliveries MODIFY purpose ENUM('initial','reminder','manual') NOT NULL, ADD COLUMN delivery_email VARCHAR(128) NULL AFTER batch_id",
            "UPDATE db_meta SET meta_value = '1.53' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(enum_has_member("notification_deliveries", "purpose", "manual"), column_exists("notification_deliveries", "delivery_email")),
    ),
    Migration(
        mid="0062_notification_manual_action",
        desc="通知时间线增加手动投递操作。",
        stmts=["ALTER TABLE notification_actions MODIFY action ENUM('created','read','acknowledged','claimed','resolved','closed','comment','reminded','condition_cleared','unclaimed','recipient_synced','manual_delivery') NOT NULL", "UPDATE db_meta SET meta_value = '1.54' WHERE meta_key = 'schema_version'"],
        present=enum_has_member("notification_actions", "action", "manual_delivery"),
    ),
    Migration(
        mid="0063_recycle_application_reason",
        desc="回收申请原因与处置说明分开保存。",
        stmts=["ALTER TABLE recycle_items ADD COLUMN application_reason VARCHAR(255) NULL AFTER reason", "UPDATE db_meta SET meta_value = '1.55' WHERE meta_key = 'schema_version'"],
        present=column_exists("recycle_items", "application_reason"),
    ),
    Migration(
        mid="0064_vms_superseded_at",
        desc="vms 增加 superseded_at：同一 VMID 被另一台机器重新占用时，原记录在此留下被取代的时间。",
        stmts=[
            "ALTER TABLE vms ADD COLUMN superseded_at DATETIME NULL "
            "COMMENT '被同 VMID 的另一台机器取代的时间；非空表示这行是历史记录，不再参与同步' AFTER missing_since",
            "UPDATE db_meta SET meta_value = '1.56' WHERE meta_key = 'schema_version'",
        ],
        present=column_exists("vms", "superseded_at"),
    ),
    # 唯一键的加与删放在同一条 ALTER 里：外键 fk_vms_source 需要一个以 source_host_id 开头的索引，
    # 拆成两条的话，中间那一刻要么两把键并存、要么外键失去索引。一条语句在 8.0 里是原子的。
    Migration(
        mid="0065_vms_active_vmid_unique",
        desc="vms 唯一键改为 (数据源, 节点, active_vmid)：已回收或已被取代的行不再占用 VMID，同号可开新机器。",
        stmts=[
            "ALTER TABLE vms "
            "ADD COLUMN active_vmid INT GENERATED ALWAYS AS "
            "(IF(asset_status = 'recycled' OR superseded_at IS NOT NULL, NULL, vmid)) VIRTUAL "
            "COMMENT '占用 VMID 的那一行才有值；已回收或已被取代时为 NULL，唯一键因此放行同号新机器', "
            "ADD UNIQUE KEY uk_vms_source_node_active_vmid (source_host_id, node, active_vmid), "
            "DROP INDEX uk_vms_source_node_vmid",
            "UPDATE db_meta SET meta_value = '1.57' WHERE meta_key = 'schema_version'",
        ],
        present=all_exist(column_exists("vms", "active_vmid"),
                          index_exists("vms", "uk_vms_source_node_active_vmid"),
                          index_absent("vms", "uk_vms_source_node_vmid")),
    ),
    Migration(
        mid="0066_resource_samples",
        desc="新增节点资源采样记录。",
        stmts=["CREATE TABLE IF NOT EXISTS resource_samples (id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY, source_host_id BIGINT UNSIGNED NOT NULL, sample_kind VARCHAR(16) NOT NULL, sampled_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, success TINYINT NOT NULL, payload JSON NULL, error VARCHAR(500) NULL, INDEX idx_resource_kind_time (sample_kind, sampled_at), INDEX idx_resource_source_kind_time (source_host_id, sample_kind, sampled_at)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='节点资源只读采样'"],
        present=table_exists("resource_samples"),
    ),
    Migration(
        mid="0067_service_menus",
        desc="登记服务管理菜单，保留已有菜单配置。",
        stmts=[
            "INSERT IGNORE INTO nav_menus (parent_id, menu_key, label, sort_order) "
            "VALUES (NULL, 'services', '服务管理', 15)",
            *[
                "INSERT IGNORE INTO nav_menus "
                "(parent_id, menu_key, label, icon, route_path, desc_text, sort_order) "
                f"SELECT id, '{key}', '{label}', '{icon}', '{path}', '{desc}', {order} "
                "FROM nav_menus WHERE menu_key = 'services' AND parent_id IS NULL"
                for key, label, icon, path, desc, order in (
                    ("catalog", "服务目录", "LayoutGrid", "/services/catalog", "选择所需服务，提交申请并跟踪资源交付", 10),
                    ("tickets", "工单中心", "Tickets", "/services/tickets", "连接资产，自动化交付 · 让资产管理更高效", 20),
                    ("workflows", "流程配置", "Workflow", "/services/workflows", "灵活配置工单审批与执行流程，满足不同业务场景需求", 30),
                )
            ],
        ],
    ),
    Migration(
        mid="0068_service_menu_ids",
        desc="统一服务管理菜单编号并调整分组位置。",
        stmts=[
            # 先复制分组再迁移所有子项，避免关闭外键检查，也保留自定义菜单属性。
            "INSERT INTO nav_menus (id, parent_id, menu_key, label, icon, route_path, desc_text, "
            "sort_order, visible, roles, updated_by, created_at, updated_at) "
            "SELECT 7, NULL, '__services_id_migration__', label, icon, route_path, desc_text, "
            "15, visible, roles, updated_by, created_at, updated_at FROM nav_menus "
            "WHERE menu_key = 'services' AND parent_id IS NULL AND id <> 7",
            "UPDATE nav_menus child JOIN nav_menus old_group ON child.parent_id = old_group.id "
            "JOIN nav_menus new_group ON new_group.menu_key = '__services_id_migration__' "
            "SET child.parent_id = new_group.id WHERE old_group.menu_key = 'services'",
            "DELETE old_group FROM nav_menus old_group JOIN nav_menus new_group "
            "ON new_group.menu_key = '__services_id_migration__' "
            "WHERE old_group.menu_key = 'services' AND old_group.id <> 7",
            "UPDATE nav_menus SET menu_key = 'services' WHERE menu_key = '__services_id_migration__'",
            "UPDATE nav_menus SET sort_order = 15 WHERE menu_key = 'services' AND parent_id IS NULL",
            "UPDATE nav_menus SET id = 701 WHERE menu_key = 'catalog' AND id <> 701",
            "UPDATE nav_menus SET id = 702 WHERE menu_key = 'tickets' AND id <> 702",
            "UPDATE nav_menus SET id = 703 WHERE menu_key = 'workflows' AND id <> 703",
        ],
    ),
    Migration(
        mid="0069_system_templates",
        desc="新增虚拟机系统模板登记表。",
        stmts=[
            "CREATE TABLE IF NOT EXISTS system_templates ("
            "id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, "
            "source_host_id BIGINT UNSIGNED NOT NULL, os VARCHAR(50) NOT NULL, "
            "vmid INT UNSIGNED NOT NULL, size INT UNSIGNED NOT NULL COMMENT '系统盘下限 GB', "
            "enabled TINYINT NOT NULL DEFAULT 1, "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP, "
            "UNIQUE KEY uk_system_template_source_os (source_host_id, os), "
            "UNIQUE KEY uk_system_template_source_vmid (source_host_id, vmid), "
            "CONSTRAINT fk_system_template_host FOREIGN KEY (source_host_id) REFERENCES pve_hosts(id) ON DELETE RESTRICT"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='虚拟机系统模板登记'"
        ],
        present=table_exists("system_templates"),
    ),
    Migration(
        mid="0070_service_workflows",
        desc="新增服务流程配置并初始化默认流程。",
        stmts=[
            "CREATE TABLE IF NOT EXISTS service_workflow_config ("
            "id TINYINT UNSIGNED PRIMARY KEY, config_json JSON NOT NULL, "
            "revision INT UNSIGNED NOT NULL DEFAULT 0, updated_by VARCHAR(64) NULL, "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='服务流程配置'",
            "INSERT IGNORE INTO service_workflow_config (id, config_json) VALUES (1, '" +
            json.dumps(DEFAULT_CONFIG, ensure_ascii=False).replace("'", "''") + "')",
        ],
    ),
    Migration(
        mid="0071_workflow_statuses",
        desc="持久化服务流程的草稿、启用和禁用状态，移除自定义审批选项。",
        stmts=[],
        migrate_data=_workflow_statuses,
    ),
    Migration(
        mid="0072_service_tickets",
        desc="新增服务工单及申请步骤、事件、资源候选和预留表。",
        stmts=TICKET_TABLES,
    ),
    Migration(
        mid="0073_ticket_assessments",
        desc="持久化后台资源评估队列，接续尚未完成的资源评估。",
        stmts=[
            ASSESSMENTS,
            "INSERT IGNORE INTO service_ticket_assessments (ticket_id) "
            "SELECT id FROM service_tickets WHERE current_step='assessment' AND status IN ('评估中','待处理')",
            "UPDATE service_ticket_steps s JOIN service_tickets t ON t.id=s.ticket_id AND t.attempt=s.attempt "
            "SET s.status='running',s.detail=NULL,s.started_at=COALESCE(s.started_at,NOW(6)),s.finished_at=NULL "
            "WHERE t.current_step='assessment' AND t.status IN ('评估中','待处理') AND s.step_key='assessment'",
            "UPDATE service_tickets SET status='评估中',progress=17,revision=revision+1 "
            "WHERE current_step='assessment' AND status IN ('评估中','待处理')",
        ],
    ),
    Migration(
        mid="0074_instance_creation",
        desc="实例创建模板版本、持久化任务与分步结果，台账用途与工单长度一致。",
        stmts=[*INSTANCE_DDL, "ALTER TABLE vms MODIFY COLUMN purpose VARCHAR(500) NULL COMMENT '用途'"],
    ),
    Migration(mid="0075_recycle_runs", desc="回收执行队列与只读资产档案", stmts=recycle_schema.TABLES),
    *[Migration(mid=f"00{n}_archive_{table}", desc=f"{table} 回收工单类型或只读档案关联",
                stmts=[stmt], present=column_exists(table, "kind" if table=="service_tickets" else "archive_vm_id"))
      for n,(table,stmt) in enumerate(recycle_schema.ALTERS.items(),76)],
    Migration(mid="0081_archive_recycled", desc="迁移已回收台账及历史关联，清除凭据", stmts=[],
              migrate_data=recycle_schema.migrate),
    Migration(mid="0082_bind_builtin_services", desc="补齐虚拟机续期草稿并按服务目录固定内置流程顺序",
              stmts=[], migrate_data=_bind_builtin_services),
]


def _mark(conn, mig: Migration) -> None:
    if len(mig.desc) > 255:
        # 走到这里结构多半已经改完了（DDL 自动提交），只说清是哪一条写不进去
        raise RuntimeError(f"迁移 {mig.mid} 的说明超过 255 字，写不进 db_meta.meta_value")
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO db_meta (meta_key, meta_value) VALUES (%s, %s) "
            "ON DUPLICATE KEY UPDATE meta_value = VALUES(meta_value)",
            (f"migration:{mig.mid}", mig.desc),
        )


FINGERPRINT_KEY = "schema_file_sha"


def schema_fingerprint() -> str:
    """当前 schema+seed 两份 SQL 的指纹。

    迁移写的是**历史中间态**（例如 0028 要给 scan_schedules 加 segment_id、位置在 scope 列
    之后），照当前 schema.sql 直接建出来的库里那几列压根不存在，逐条重放只会撞 1054。
    所以「库是照这一版 SQL 建出来的」这件事必须落一个标记，而表齐全与否分辨不出来。
    """
    h = hashlib.sha256()
    for path in (SCHEMA_FILE, SEED_FILE):
        h.update(path.read_bytes())
    return h.hexdigest()


def record_schema_fingerprint(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO db_meta (meta_key, meta_value) VALUES (%s, %s) "
            "ON DUPLICATE KEY UPDATE meta_value = VALUES(meta_value)",
            (FINGERPRINT_KEY, schema_fingerprint()),
        )
    conn.commit()


def mark_all_applied(conn) -> int:
    """库由当前 schema.sql 建出：把全部迁移登记成已应用，一条都不执行。"""
    n = 0
    for mig in MIGRATIONS:
        if get_meta(conn, f"migration:{mig.mid}") is None:
            _mark(conn, mig)
            n += 1
    conn.commit()
    return n


def run_migrations(conn, check_only: bool = False) -> int:
    """应用待执行的迁移，返回待执行/已执行数量。"""
    if get_meta(conn, FINGERPRINT_KEY) == schema_fingerprint():
        log.info("migrations_skipped reason=fingerprint_matches_current_schema")
        return 0
    pending: list[Migration] = []
    with conn.cursor() as cur:
        for mig in MIGRATIONS:
            if get_meta(conn, f"migration:{mig.mid}") is not None:
                log.info("migration_already_applied id=%s", mig.mid)
                continue
            if mig.present and mig.present(cur):
                log.info("migration_structure_exists id=%s action=mark_applied", mig.mid)
                _mark(conn, mig)
                conn.commit()
                continue
            pending.append(mig)

    if not pending:
        log.info("migrations_check_done pending_count=0")
        return 0

    # db_meta.meta_value 只有 VARCHAR(255)。ALTER/CREATE 是自动提交的，一旦先跑语句、
    # 再在写标记时撞 1406，库里就留下"结构改了、迁移没登记"的半截状态——动手之前先挡住。
    over = [m.mid for m in pending if len(m.desc) > 255]
    if over:
        for mid in over:
            log.error("migration_desc_too_long id=%s limit=255", mid)
        raise RuntimeError(f"迁移说明超长，拒绝执行: {', '.join(over)}")

    for mig in pending:
        if check_only:
            log.warning("migration_pending id=%s desc=%s", mig.mid, mig.desc)
            continue
        log.info("migration_applying id=%s desc=%s", mig.mid, mig.desc)
        with conn.cursor() as cur:
            for stmt in mig.stmts:
                cur.execute(stmt)
            if mig.migrate_data:
                mig.migrate_data(cur)
        _mark(conn, mig)
        conn.commit()
        log.info("migration_applied id=%s", mig.mid)
    return len(pending)


def main() -> int:
    check_only = "--check" in sys.argv
    log.info("migrate_run_start target=%s:%s/%s mode=%s",
             settings.db_host, settings.db_port, settings.db_name,
             "check-only" if check_only else "apply")
    conn = connect(with_db=True)
    try:
        n = run_migrations(conn, check_only=check_only)
        if check_only and n:
            return 6
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
