"""
菜单树：从 nav_menus 读取前端侧边栏结构。

约定：
  - 显示属性（label / icon / 排序 / 是否可见 / 可见角色 / 路由）全部 DB 可控
  - 组件映射（menu_key -> React 组件）在前端，前端遇到不认识的 key 会忽略该项
  - 分组下若无任何可见项，则分组本身也不下发（避免出现空标题）
"""
from __future__ import annotations

from pydantic import BaseModel

from .db import session
from .logger import get_logger

log = get_logger("menus")

_SELECT = (
    "SELECT id, parent_id, menu_key, label, icon, route_path, desc_text, sort_order, "
    "visible, roles FROM nav_menus ORDER BY sort_order, id"
)


class MenuItem(BaseModel):
    key: str
    label: str
    icon: str | None = None
    route_path: str | None = None
    desc: str | None = None


class MenuGroup(BaseModel):
    key: str
    label: str
    items: list[MenuItem]


def role_allowed(roles: str | None, role: str) -> bool:
    """roles 为空 = 全部角色可见；否则逗号分隔白名单。"""
    if not roles:
        return True
    allowed = {r.strip() for r in roles.split(",") if r.strip()}
    return not allowed or role in allowed


def build_tree(rows: list[dict], role: str) -> list[MenuGroup]:
    """两趟：先收分组（rows 已按 sort_order 排序），再挂子项。

    分组 visible=0 -> 整组不下发；菜单项 visible=0 或角色不匹配 -> 仅丢该项。
    """
    groups: dict[int, MenuGroup] = {}
    group_order: list[int] = []
    group_ids: set[int] = set()

    for row in rows:
        if row["parent_id"] is not None:
            continue
        group_ids.add(row["id"])
        if row["visible"]:
            groups[row["id"]] = MenuGroup(key=row["menu_key"], label=row["label"], items=[])
            group_order.append(row["id"])

    for row in rows:
        pid = row["parent_id"]
        if pid is None:
            continue
        if not row["visible"] or not role_allowed(row["roles"], role):
            continue
        group = groups.get(pid)
        if group is None:
            if pid not in group_ids:
                log.warning("menu_item_orphaned menu_key=%s parent_group_id=%s action=ignored", row["menu_key"], pid)
            continue
        group.items.append(
            MenuItem(
                key=row["menu_key"],
                label=row["label"],
                icon=row["icon"],
                route_path=row["route_path"],
                desc=row["desc_text"],
            )
        )

    return [groups[gid] for gid in group_order if groups[gid].items]


def load_menus(role: str) -> list[MenuGroup]:
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(_SELECT)
            rows = list(cur.fetchall())
    tree = build_tree(rows, role)
    log.info("menu_served role=%s group_count=%d item_count=%d", role, len(tree),
             sum(len(g.items) for g in tree))
    return tree


def known_pages() -> dict[str, tuple[str, str | None]]:
    """库里登记的每一页：`menu_key` -> (当时的中文页名, 路由)。

    第九十四轮给「页面访问」那一档留痕当白名单用。判据是「分组下面、带路由的那一行」，
    候选来自这张表的存量数据而不是代码里的一份常量表（与审计页那几个下拉同一口径）：
    前端加一页只要往 `nav_menus` 种一行，访问记录当场就认，不用后端跟着发版。

    不分角色：这里认的是"这一页存在"，某个人看不看得见这一页由 `load_menus` 那边管。
    """
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT menu_key, label, route_path FROM nav_menus "
                        "WHERE parent_id IS NOT NULL AND route_path IS NOT NULL")
            return {r["menu_key"]: (r["label"], r["route_path"]) for r in cur.fetchall()}
