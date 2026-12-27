"""
基础数据接口：团队清单 + 项目清单 + 用户档案。

规则：
  - 读取：任意登录用户（所属团队下拉、责任人候选都需要）
  - 写入：仅系统管理员；密码仅以 bcrypt 摘要落库，任何接口不回传 password_hash
  - 例外：**团队成员维护**放开给该团队负责人（内置团队与停用团队除外），且只动 team_id；
    **项目成员维护**同样放开给项目负责人，动的是 project_members 关联表——一个人可以同时
    在几个项目里，所以那层关系不住在 users 表的某一栏上（第一百一十一轮）
  - 删除保护：不能删自己；必须始终保留至少一名启用状态的管理员
  - 内置（pinned）：初始化账号与内置团队常驻，不可停用/禁用/删除，账号也不可降权
  - 团队与项目负责人：引用 users.id 的外键，只能有一个；负责人账号被删除时自动置空
  - 项目负责人还必须是本项目在册成员；移出成员前须先更换负责人
"""
from __future__ import annotations

import re

import bcrypt
from fastapi import APIRouter, Depends, HTTPException
from pymysql.err import IntegrityError
from pydantic import BaseModel, Field, field_validator

from . import oplog
from .db import session
from .auth import ROLE_LABEL
from .deps import current_user, require_admin
from .logger import get_logger

log = get_logger("masterdata")

router = APIRouter(tags=["基础数据"])

ROLES = ("admin", "editor", "viewer")
_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _fmt(dt) -> str | None:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else None


# ---------------------------------------------------------------- 用户操作的留痕
#
# 团队与账号的每一次动笔都在审计时间线上留一行。「对谁」用的是 `object_ref`（那一行的主键）
# 加 `object_label`（**当时**的登录名或团队名）：账号可以改名、团队可以删除，`vm_id` 那种外键
# 会把历史改掉，而快照一留，三年后这一行仍然说得出动的是谁——与虚拟机那六栏快照同一套道理。
#
# 一次请求改几栏就写几行，共用 `user["batch"]` 那把批次号（`deps.current_user` 每请求造一个）：
# 页面上读成"某某在 14:02 改了这一个账号的显示名与角色"，而不是两件互不相干的事。

def _op(cur, actor: dict, object_type: str, action: str, field: str, ref, label: str,
        old=None, new=None, detail: dict | None = None) -> None:
    oplog.insert(cur, event_type="platform_op", object_type=object_type, action=action,
                 field=field, old=old, new=new, user=actor, ref=ref, label=label,
                 detail=detail)


# ---------------------------------------------------------------- 团队


class TeamIn(BaseModel):
    """负责人只能从用户档案中选（leader_user_id），不接受自由文本。"""
    name: str
    leader_user_id: int | None = None
    note: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("团队名称不能为空")
        if len(v) > 64:
            raise ValueError("团队名称过长（最多 64 字符）")
        return v


class TeamStatusIn(BaseModel):
    status: int = Field(ge=0, le=1)


class TeamOut(BaseModel):
    id: int
    name: str
    leader: str | None
    leader_user_id: int | None
    note: str | None
    status: int
    pinned: int
    members: int
    vm_count: int
    # 当前登录者能否维护该团队成员；判定只在后端做一次，前端据此决定要不要给入口
    can_manage: bool = False


# 内置团队的 VM 数量取全量台账：它是"平台侧"归属，不做按名匹配
# leader 列优先取负责人档案里的姓名，回填不上的历史文本才兜底显示
TEAM_SELECT = (
    "SELECT t.id, t.name, t.leader_user_id, "
    "  COALESCE(NULLIF(u.display_name, ''), NULLIF(t.leader, '')) AS leader, "
    "  t.note, t.status, t.pinned, "
    "  (SELECT COUNT(*) FROM users u2 WHERE u2.team_id = t.id) AS members, "
    # 已回收的机器不计入：它已经不存在，台账只留痕，不算团队名下的资产
    "  (CASE WHEN t.pinned = 1 THEN (SELECT COUNT(*) FROM vms WHERE asset_status <> 'recycled') ELSE "
    "        (SELECT COUNT(*) FROM vms v WHERE v.owner_type = 'team' AND v.owner_object = t.name "
    "         AND v.asset_status <> 'recycled') "
    "   END) AS vm_count "
    "FROM teams t LEFT JOIN users u ON u.id = t.leader_user_id "
)


@router.get("/teams", response_model=list[TeamOut])
def list_teams(user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(TEAM_SELECT + "ORDER BY t.pinned DESC, t.id")
            return [_team_out(r, user) for r in cur.fetchall()]


def _team_or_404(cur, team_id: int) -> dict:
    cur.execute(TEAM_SELECT + "WHERE t.id = %s", (team_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="团队不存在")
    return row


def _team_name_taken(cur, name: str, exclude_id: int | None = None) -> None:
    """先查一次重名：避免明知失败的 INSERT 往返。唯一索引仍在，并发场景靠 IntegrityError 兜底。"""
    if exclude_id is None:
        cur.execute("SELECT 1 FROM teams WHERE name = %s", (name,))
    else:
        cur.execute("SELECT 1 FROM teams WHERE name = %s AND id <> %s", (name, exclude_id))
    if cur.fetchone():
        raise HTTPException(status_code=409, detail=f"团队名称已存在：{name}")


def _check_leader(cur, user_id: int | None) -> str | None:
    """挡掉不存在的负责人，并带回那个人**当时**叫什么。

    带回姓名不是为了省事：留痕要写"负责人换成了谁"，而 `leader_user_id` 这个数本身不是
    人能读的值，人事后改名也不该把历史那行一起改掉。
    """
    if user_id is None:
        return None
    cur.execute("SELECT display_name FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=422, detail="所选负责人不存在，请重新选择")
    return row["display_name"] or None


def _can_manage_members(team: dict, user: dict) -> bool:
    """内置与停用的团队/项目只有管理员能维护成员；其余由在任负责人自助。

    团队与项目共用这一句判据（第一百一十一轮）：`get("pinned")` 是因为 projects 表没有那一栏——
    现场没有必须常驻的内置项目，摆一栏没人写就是第二份真值。
    """
    if user["role"] == "admin":
        return True
    return bool(team["status"]) and not team.get("pinned") and team["leader_user_id"] == user["id"]


def _team_out(team: dict, user: dict) -> TeamOut:
    return TeamOut(**team, can_manage=_can_manage_members(team, user))


def _member_editor(team_id: int, user: dict = Depends(current_user)) -> dict:
    """成员维护的门禁：管理员，或该团队在任负责人。"""
    with session() as conn:
        with conn.cursor() as cur:
            team = _team_or_404(cur, team_id)
    if not _can_manage_members(team, user):
        raise HTTPException(status_code=403, detail="只有该团队负责人可维护成员")
    return team


class MemberIn(BaseModel):
    user_id: int


@router.post("/teams/{team_id}/members", response_model=TeamOut)
def add_member(req: MemberIn, team: dict = Depends(_member_editor), actor: dict = Depends(current_user)):
    """负责人只能收编未归属的人；已在别的团队的人要由管理员调整，避免团队之间互相挖人。"""
    with session() as conn:
        with conn.cursor() as cur:
            target = _user_or_404(cur, req.user_id)
            if target["pinned"]:
                raise HTTPException(status_code=409, detail=f"内置账号「{target['username']}」不参与团队归属调整")
            if not target["status"]:
                raise HTTPException(status_code=409, detail=f"账号「{target['username']}」已禁用，请先启用再加入团队")
            if actor["role"] != "admin" and target["team_name"]:
                raise HTTPException(
                    status_code=403,
                    detail=f"「{target['username']}」当前属于「{target['team_name']}」，"
                           "跨团队调整请由系统管理员办理",
                )
            cur.execute("UPDATE users SET team_id=%s WHERE id=%s", (team["id"], req.user_id))
            _op(cur, actor, "user", "add_member", "所属团队", req.user_id, target["username"],
                target["team_name"] or "未归属", team["name"])
            row = _team_or_404(cur, team["id"])
        log.info("team_member_added team=%s(%s) user=%s(%s) by=%s(%s)",
                 row["name"], team["id"], target["username"], req.user_id, actor["username"], actor["id"])
        return _team_out(row, actor)


@router.delete("/teams/{team_id}/members/{user_id}", response_model=TeamOut)
def remove_member(user_id: int, team: dict = Depends(_member_editor), actor: dict = Depends(current_user)):
    """移出即回到"未归属"，不删档案：历史台账里的录入人/责任人仍指向该账号。"""
    with session() as conn:
        with conn.cursor() as cur:
            target = _user_or_404(cur, user_id)
            if target["pinned"]:
                raise HTTPException(status_code=409, detail=f"内置账号「{target['username']}」不参与团队归属调整")
            if target["team_id"] != team["id"]:
                raise HTTPException(status_code=409, detail=f"「{target['username']}」不属于「{team['name']}」")
            cur.execute("UPDATE users SET team_id = NULL WHERE id = %s", (user_id,))
            _op(cur, actor, "user", "remove_member", "所属团队", user_id, target["username"],
                team["name"], "未归属")
            row = _team_or_404(cur, team["id"])
        log.info("team_member_removed team=%s(%s) user=%s(%s) by=%s(%s)",
                 row["name"], team["id"], target["username"], user_id, actor["username"], actor["id"])
        return _team_out(row, actor)


@router.post("/teams", response_model=TeamOut)
def create_team(req: TeamIn, admin: dict = Depends(require_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            _team_name_taken(cur, req.name)
            leader = _check_leader(cur, req.leader_user_id)
            try:
                cur.execute(
                    "INSERT INTO teams (name, leader_user_id, note) VALUES (%s, %s, %s)",
                    (req.name, req.leader_user_id, req.note or None),
                )
            except IntegrityError:
                raise HTTPException(status_code=409, detail=f"团队名称已存在：{req.name}") from None
            cur.execute("SELECT LAST_INSERT_ID() AS id")
            team_id = cur.fetchone()["id"]
            _op(cur, admin, "team", "create", "团队记录", team_id, req.name,
                None, "已创建", detail={"负责人": leader} if leader else None)
            row = _team_or_404(cur, team_id)
        log.info("team_created id=%s name=%s leader=%s by=%s",
                 team_id, req.name, req.leader_user_id, admin["username"])
        return _team_out(row, admin)


@router.put("/teams/{team_id}", response_model=TeamOut)
def update_team(team_id: int, req: TeamIn, admin: dict = Depends(require_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            existing = _team_or_404(cur, team_id)
            if existing["pinned"] and existing["name"] != req.name:
                raise HTTPException(status_code=409, detail=f"内置团队「{existing['name']}」不可改名")
            if existing["pinned"] and req.leader_user_id is None:
                raise HTTPException(status_code=409, detail=f"内置团队「{existing['name']}」必须保留一名负责人")
            _team_name_taken(cur, req.name, team_id)
            leader = _check_leader(cur, req.leader_user_id)
            try:
                cur.execute(
                    "UPDATE teams SET name=%s, leader_user_id=%s, note=%s WHERE id=%s",
                    (req.name, req.leader_user_id, req.note or None, team_id),
                )
            except IntegrityError:
                raise HTTPException(status_code=409, detail=f"团队名称已存在：{req.name}") from None
            # 逐栏比对，没动的不记：一次 PUT 带三栏，全存一遍会让"改了个备注"看起来像改了团队
            for label, old, new in (("团队名称", existing["name"], req.name),
                                    ("负责人", existing["leader"], leader),
                                    ("备注", existing["note"], req.note or None)):
                if old != new:
                    _op(cur, admin, "team", "update", label, team_id, req.name,
                        oplog.value_text(old), oplog.value_text(new))
            row = _team_or_404(cur, team_id)
        log.info("team_updated id=%s name=%s leader=%s by=%s",
                 team_id, req.name, req.leader_user_id, admin["username"])
        return _team_out(row, admin)


@router.patch("/teams/{team_id}", response_model=TeamOut)
def set_team_status(team_id: int, req: TeamStatusIn, admin: dict = Depends(require_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            row = _team_or_404(cur, team_id)
            if row["pinned"] and req.status == 0:
                raise HTTPException(status_code=409, detail=f"内置团队「{row['name']}」不可停用")
            cur.execute("UPDATE teams SET status=%s WHERE id=%s", (req.status, team_id))
            if row["status"] != req.status:
                _op(cur, admin, "team", "enable" if req.status else "disable", "状态",
                    team_id, row["name"], oplog.STATUS_TEXT.get(row["status"]),
                    oplog.STATUS_TEXT.get(req.status))
            row = _team_or_404(cur, team_id)
        log.info("team_status_changed id=%s status=%s by=%s", team_id, req.status, admin["username"])
        return _team_out(row, admin)


@router.delete("/teams/{team_id}")
def delete_team(team_id: int, admin: dict = Depends(require_admin)):
    """成员自动脱离归属（外键 SET NULL），历史台账按团队名保留。"""
    with session() as conn:
        with conn.cursor() as cur:
            row = _team_or_404(cur, team_id)
            if row["pinned"]:
                raise HTTPException(status_code=409, detail=f"内置团队「{row['name']}」不可删除")
            _op(cur, admin, "team", "delete", "团队记录", team_id, row["name"],
                oplog.STATUS_TEXT.get(row["status"]), "已删除",
                detail={"脱离成员": row["members"]} if row["members"] else None)
            cur.execute("DELETE FROM teams WHERE id = %s", (team_id,))
        log.warning("team_deleted id=%s name=%s affected_members=%s by=%s",
                    team_id, row["name"], row["members"], admin["username"])
        return {"ok": True, "detached_members": row["members"]}


# ---------------------------------------------------------------- 项目
#
# 与团队同构的一套（名称唯一 + 负责人外键单选 + 备注 + 启停 + 留痕），差别只在他点名的那一条：
# **一个用户可以加入多个项目**。所以成员不住在 users 表的某一栏，而是 projects × users 的关联表，
# 于是三处必须跟着变：
#   1. 成员的「多」是常态——接口把 member_ids 一起下发，页面据此筛人，不再按 users.team_id 过滤；
#   2. 团队那条「负责人只能收编未归属的人，跨团队调整归管理员」的规矩在这里**不成立**：
#      加入一个项目不会让人离开另一个项目，没有挖人这回事，所以收编范围只卡账号本身（启用、非内置）；
#   3. 留痕的新旧值不能写成"一个项目名"——那是单值的说法。这里摊开成"当时所在的全部项目"，
#      与页面上把多值全摊开的口径一致。
# 台账那档「资产类型=项目」存的是**项目名**（第一百一十二轮他改的口径，110 轮那句"复用团队"作废），
# 所以这一路可以照团队那一栏数出机器数——按名字匹配，没有外键，见 PROJECT_SELECT。



class ProjectIn(BaseModel):
    name: str
    leader_user_id: int | None = None
    note: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("项目名称不能为空")
        if len(v) > 64:
            raise ValueError("项目名称过长（最多 64 字符）")
        return v


class ProjectStatusIn(BaseModel):
    status: int = Field(ge=0, le=1)


class ProjectOut(BaseModel):
    id: int
    name: str
    leader: str | None
    leader_user_id: int | None
    note: str | None
    status: int
    members: int
    # 归属该项目的机器数：判据与团队那一栏同构（owner_type 对上 + owner_object 等于这个名字），
    # 第一百一十三轮补上——112 轮之后项目档存的就是项目名，这一格才数得出来
    vm_count: int
    # 成员是谁：页面要一次摊出成员表、还要从同一份档案里挑候选人，只给一个数它拼不出名单
    member_ids: list[int] = []
    can_manage: bool = False


PROJECT_SELECT = (
    "SELECT p.id, p.name, p.leader_user_id, "
    "  NULLIF(u.display_name, '') AS leader, "
    "  p.note, p.status, "
    "  (SELECT COUNT(*) FROM project_members pm WHERE pm.project_id = p.id) AS members, "
    "  (SELECT COUNT(*) FROM vms v WHERE v.owner_type = 'project' AND v.owner_object = p.name "
    "   AND v.asset_status <> 'recycled') AS vm_count "
    "FROM projects p LEFT JOIN users u ON u.id = p.leader_user_id "
)


def _project_member_ids(cur, project_id: int) -> list[int]:
    cur.execute("SELECT user_id FROM project_members WHERE project_id = %s ORDER BY user_id",
                (project_id,))
    return [r["user_id"] for r in cur.fetchall()]


def _check_project_leader(cur, project_id: int | None, user_id: int | None) -> str | None:
    leader = _check_leader(cur, user_id)
    if user_id is None:
        return None
    if project_id is None:
        raise HTTPException(status_code=409, detail="请先创建项目并添加成员，再设置负责人")
    cur.execute("SELECT 1 FROM project_members WHERE project_id = %s AND user_id = %s",
                (project_id, user_id))
    if not cur.fetchone():
        raise HTTPException(status_code=409, detail="负责人只能从本项目成员中选取")
    return leader


def _project_names_of(cur, user_id: int) -> str:
    """这个人当下所在的全部项目（留痕的新旧值）：多值就全摊开，一个都没有才是「未加入项目」。"""
    cur.execute(
        "SELECT p.name FROM project_members pm JOIN projects p ON p.id = pm.project_id "
        "WHERE pm.user_id = %s ORDER BY p.id",
        (user_id,),
    )
    names = [r["name"] for r in cur.fetchall()]
    return "、".join(names) if names else "未加入项目"


def _project_out(cur, row: dict, user: dict) -> ProjectOut:
    return ProjectOut(**row, member_ids=_project_member_ids(cur, row["id"]),
                      can_manage=_can_manage_members(row, user))


@router.get("/projects", response_model=list[ProjectOut])
def list_projects(user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(PROJECT_SELECT + "ORDER BY p.id")
            rows = cur.fetchall()
            # 成员 id 一次查全部再分组：一人一行地查会把接口变成「项目数 × 往返」，
            # 而 GROUP_CONCAT 有长度上限，人多时会静默截断，不如多取一次全量行
            cur.execute("SELECT project_id, user_id FROM project_members ORDER BY project_id, user_id")
            grouped: dict[int, list[int]] = {}
            for r in cur.fetchall():
                grouped.setdefault(r["project_id"], []).append(r["user_id"])
            return [
                ProjectOut(**row, member_ids=grouped.get(row["id"], []),
                           can_manage=_can_manage_members(row, user))
                for row in rows
            ]


def _project_or_404(cur, project_id: int) -> dict:
    cur.execute(PROJECT_SELECT + "WHERE p.id = %s", (project_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="项目不存在")
    return row


def _project_name_taken(cur, name: str, exclude_id: int | None = None) -> None:
    if exclude_id is None:
        cur.execute("SELECT 1 FROM projects WHERE name = %s", (name,))
    else:
        cur.execute("SELECT 1 FROM projects WHERE name = %s AND id <> %s", (name, exclude_id))
    if cur.fetchone():
        raise HTTPException(status_code=409, detail=f"项目名称已存在：{name}")


def _project_editor(project_id: int, user: dict = Depends(current_user)) -> dict:
    """成员维护的门禁：管理员，或该项目在任负责人（停用的项目只剩管理员）。"""
    with session() as conn:
        with conn.cursor() as cur:
            project = _project_or_404(cur, project_id)
    if not _can_manage_members(project, user):
        # 停用的项目里负责人那层关系还在，只是这一档只对管理员开放维护。
        # 不加这一句就会对着已经在任的负责人说"只有该项目负责人可维护成员"，等于否认他的身份。
        if project["leader_user_id"] == user["id"]:
            raise HTTPException(status_code=403,
                                detail=f"项目「{project['name']}」已停用，成员维护只对系统管理员开放")
        raise HTTPException(status_code=403, detail="只有该项目负责人可维护成员")
    return project


@router.post("/projects", response_model=ProjectOut)
def create_project(req: ProjectIn, admin: dict = Depends(require_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            _project_name_taken(cur, req.name)
            leader = _check_project_leader(cur, None, req.leader_user_id)
            try:
                cur.execute(
                    "INSERT INTO projects (name, leader_user_id, note) VALUES (%s, %s, %s)",
                    (req.name, req.leader_user_id, req.note or None),
                )
            except IntegrityError:
                raise HTTPException(status_code=409, detail=f"项目名称已存在：{req.name}") from None
            cur.execute("SELECT LAST_INSERT_ID() AS id")
            project_id = cur.fetchone()["id"]
            _op(cur, admin, "project", "create", "项目记录", project_id, req.name,
                None, "已创建", detail={"负责人": leader} if leader else None)
            row = _project_or_404(cur, project_id)
            # 出参要在游标还开着的时候拼好：member_ids 是第二次查询，游标一出 with 就关了
            out = _project_out(cur, row, admin)
        log.info("project_created id=%s name=%s leader=%s by=%s",
                 project_id, req.name, req.leader_user_id, admin["username"])
        return out


@router.put("/projects/{project_id}", response_model=ProjectOut)
def update_project(project_id: int, req: ProjectIn, admin: dict = Depends(require_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            # 与移出成员共用项目行锁，避免一边换负责人、一边把该成员移出后留下非成员负责人。
            cur.execute("SELECT id FROM projects WHERE id = %s FOR UPDATE", (project_id,))
            existing = _project_or_404(cur, project_id)
            _project_name_taken(cur, req.name, project_id)
            leader = _check_project_leader(cur, project_id, req.leader_user_id)
            try:
                cur.execute(
                    "UPDATE projects SET name=%s, leader_user_id=%s, note=%s WHERE id=%s",
                    (req.name, req.leader_user_id, req.note or None, project_id),
                )
            except IntegrityError:
                raise HTTPException(status_code=409, detail=f"项目名称已存在：{req.name}") from None
            for label, old, new in (("项目名称", existing["name"], req.name),
                                    ("负责人", existing["leader"], leader),
                                    ("备注", existing["note"], req.note or None)):
                if old != new:
                    _op(cur, admin, "project", "update", label, project_id, req.name,
                        oplog.value_text(old), oplog.value_text(new))
            row = _project_or_404(cur, project_id)
            out = _project_out(cur, row, admin)
        log.info("project_updated id=%s name=%s leader=%s by=%s",
                 project_id, req.name, req.leader_user_id, admin["username"])
        return out


@router.patch("/projects/{project_id}", response_model=ProjectOut)
def set_project_status(project_id: int, req: ProjectStatusIn, admin: dict = Depends(require_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            row = _project_or_404(cur, project_id)
            cur.execute("UPDATE projects SET status=%s WHERE id=%s", (req.status, project_id))
            if row["status"] != req.status:
                _op(cur, admin, "project", "enable" if req.status else "disable", "状态",
                    project_id, row["name"], oplog.STATUS_TEXT.get(row["status"]),
                    oplog.STATUS_TEXT.get(req.status))
            row = _project_or_404(cur, project_id)
            out = _project_out(cur, row, admin)
        log.info("project_status_changed id=%s status=%s by=%s", project_id, req.status, admin["username"])
        return out


@router.delete("/projects/{project_id}")
def delete_project(project_id: int, admin: dict = Depends(require_admin)):
    """成员关系随项目一起删（外键级联）：账号本身与它的台账归属都不受牵连。"""
    with session() as conn:
        with conn.cursor() as cur:
            row = _project_or_404(cur, project_id)
            _op(cur, admin, "project", "delete", "项目记录", project_id, row["name"],
                oplog.STATUS_TEXT.get(row["status"]), "已删除",
                detail={"脱离成员": row["members"]} if row["members"] else None)
            cur.execute("DELETE FROM projects WHERE id = %s", (project_id,))
        log.warning("project_deleted id=%s name=%s affected_members=%s by=%s",
                    project_id, row["name"], row["members"], admin["username"])
        return {"ok": True, "detached_members": row["members"]}


@router.post("/projects/{project_id}/members", response_model=ProjectOut)
def add_project_member(req: MemberIn, project: dict = Depends(_project_editor),
                       actor: dict = Depends(current_user)):
    """收编只卡账号本身：启用、非内置、且还没在这个项目里。已经在别的项目里不是障碍。"""
    with session() as conn:
        with conn.cursor() as cur:
            target = _user_or_404(cur, req.user_id)
            if target["pinned"]:
                raise HTTPException(status_code=409, detail=f"内置账号「{target['username']}」不参与项目成员调整")
            if not target["status"]:
                raise HTTPException(status_code=409, detail=f"账号「{target['username']}」已禁用，请先启用再加入项目")
            cur.execute("SELECT 1 FROM project_members WHERE project_id = %s AND user_id = %s",
                        (project["id"], req.user_id))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail=f"「{target['username']}」已在「{project['name']}」中")
            before = _project_names_of(cur, req.user_id)
            cur.execute("INSERT INTO project_members (project_id, user_id) VALUES (%s, %s)",
                        (project["id"], req.user_id))
            _op(cur, actor, "user", "add_member", "所属项目", req.user_id, target["username"],
                before, _project_names_of(cur, req.user_id))
            row = _project_or_404(cur, project["id"])
            out = _project_out(cur, row, actor)
        log.info("project_member_added project=%s(%s) user=%s(%s) by=%s(%s)",
                 row["name"], project["id"], target["username"], req.user_id,
                 actor["username"], actor["id"])
        return out


@router.delete("/projects/{project_id}/members/{user_id}", response_model=ProjectOut)
def remove_project_member(user_id: int, project: dict = Depends(_project_editor),
                          actor: dict = Depends(current_user)):
    """移出只断这一层关系：这个人的档案、团队归属与历史台账都不动。"""
    with session() as conn:
        with conn.cursor() as cur:
            target = _user_or_404(cur, user_id)
            cur.execute("SELECT 1 FROM project_members WHERE project_id = %s AND user_id = %s",
                        (project["id"], user_id))
            if not cur.fetchone():
                raise HTTPException(status_code=409, detail=f"「{target['username']}」不属于「{project['name']}」")
            cur.execute("SELECT id FROM projects WHERE id = %s FOR UPDATE", (project["id"],))
            current = _project_or_404(cur, project["id"])
            if current["leader_user_id"] == user_id:
                raise HTTPException(status_code=409, detail="请先更换项目负责人，再移出该成员")
            before = _project_names_of(cur, user_id)
            cur.execute("DELETE FROM project_members WHERE project_id = %s AND user_id = %s",
                        (project["id"], user_id))
            _op(cur, actor, "user", "remove_member", "所属项目", user_id, target["username"],
                before, _project_names_of(cur, user_id))
            row = _project_or_404(cur, project["id"])
            out = _project_out(cur, row, actor)
        log.info("project_member_removed project=%s(%s) user=%s(%s) by=%s(%s)",
                 row["name"], project["id"], target["username"], user_id,
                 actor["username"], actor["id"])
        return out


# ---------------------------------------------------------------- 用户


class UserFields(BaseModel):
    """用户档案里由人敲的四项判据。批量导入逐行复用同一只模型，避免两页各说各话。"""
    username: str
    display_name: str
    email: str
    role: str = "editor"

    @field_validator("username")
    @classmethod
    def _username(cls, v: str) -> str:
        v = v.strip()
        if not _ACCOUNT_RE.match(v):
            raise ValueError("登录名仅允许字母、数字与 . _ -，长度 2-64")
        return v

    @field_validator("display_name", "email")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        return v.strip()

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        if not _EMAIL_RE.match(v):
            raise ValueError("邮箱格式不正确")
        return v

    @field_validator("role")
    @classmethod
    def _role(cls, v: str) -> str:
        if v not in ROLES:
            raise ValueError("角色不合法")
        return v


class UserIn(UserFields):
    password: str
    team_id: int | None = None

    @field_validator("password")
    @classmethod
    def _pwd_strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("password")
    @classmethod
    def _pwd_len(cls, v: str) -> str:
        if len(v) < 6:
            raise ValueError("初始密码至少 6 位")
        return v


class UserEdit(BaseModel):
    """登录名与密码不在此处修改：登录名是身份标识，密码走独立接口。"""
    display_name: str
    email: str
    role: str
    team_id: int | None = None
    status: int | None = Field(default=None, ge=0, le=1)

    @field_validator("display_name", "email")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        return v.strip()

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        if not _EMAIL_RE.match(v):
            raise ValueError("邮箱格式不正确")
        return v

    @field_validator("role")
    @classmethod
    def _role(cls, v: str) -> str:
        if v not in ROLES:
            raise ValueError("角色不合法")
        return v


class PasswordIn(BaseModel):
    password: str

    @field_validator("password")
    @classmethod
    def _len(cls, v: str) -> str:
        if len(v) < 6:
            raise ValueError("密码至少 6 位")
        return v


class UserStatusIn(BaseModel):
    status: int = Field(ge=0, le=1)


class UserOut(BaseModel):
    id: int
    username: str
    display_name: str
    email: str | None
    role: str
    role_label: str
    team_id: int | None
    team_name: str | None
    status: int
    pinned: int
    last_login_at: str | None
    last_login_ip: str | None


USER_SELECT = (
    "SELECT u.id, u.username, u.display_name, u.email, u.role, u.team_id, u.status, u.pinned, "
    "  u.last_login_at, u.last_login_ip, t.name AS team_name "
    "FROM users u LEFT JOIN teams t ON t.id = u.team_id "
)


def _to_out(row: dict) -> UserOut:
    return UserOut(
        id=row["id"],
        username=row["username"],
        display_name=row["display_name"],
        email=row["email"],
        role=row["role"],
        role_label=ROLE_LABEL.get(row["role"], row["role"]),
        team_id=row["team_id"],
        team_name=row["team_name"],
        status=row["status"],
        pinned=row["pinned"],
        last_login_at=_fmt(row["last_login_at"]),
        last_login_ip=row["last_login_ip"],
    )


def _user_or_404(cur, user_id: int) -> dict:
    """按主键取那本档案，取不到就 404。

    读的是 `USER_SELECT` 的整行而不是四栏：留痕要比对新旧值，它必须和人员页面上看到的是
    同一份字段，否则会出现"页面改成了 A、审计里写着 B"。多出来的一次 LEFT JOIN 换这个确定性。
    """
    cur.execute(USER_SELECT + "WHERE u.id = %s", (user_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="用户不存在")
    return row


def _check_team(cur, team_id: int | None) -> str | None:
    """挡掉不存在的团队，并带回它**当时**叫什么（留痕要写名字，外键不是给人读的值）。"""
    if team_id is None:
        return None
    cur.execute("SELECT name FROM teams WHERE id = %s", (team_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=422, detail="所选团队不存在")
    return row["name"]


def _username_taken(cur, username: str) -> None:
    """重名先挡住：省一次 INSERT 往返，更省一次无谓的 bcrypt（约 0.5 秒）。"""
    cur.execute("SELECT 1 FROM users WHERE username = %s", (username,))
    if cur.fetchone():
        raise HTTPException(status_code=409, detail=f"登录名已存在：{username}")


def _loses_last_admin(cur, user_id: int, next_role: str, next_status: int) -> bool:
    """改动前是一名启用的管理员、改动后不是，且再无其他启用的管理员时为 True。"""
    cur.execute("SELECT role, status FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    if not (row["role"] == "admin" and row["status"] == 1):
        return False
    if next_role == "admin" and next_status == 1:
        return False
    cur.execute(
        "SELECT COUNT(*) AS c FROM users WHERE role='admin' AND status=1 AND id <> %s",
        (user_id,),
    )
    return cur.fetchone()["c"] < 1


@router.get("/users", response_model=list[UserOut])
def list_users(_: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(USER_SELECT + "ORDER BY u.pinned DESC, u.id")
            return [_to_out(r) for r in cur.fetchall()]


@router.get("/users/{user_id}", response_model=UserOut)
def get_user(user_id: int, _: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(USER_SELECT + "WHERE u.id = %s", (user_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="用户不存在")
            return _to_out(row)


@router.post("/users", response_model=UserOut)
def create_user(req: UserIn, admin: dict = Depends(require_admin)):
    """登录名与邮箱必填，初始密码由管理员下发（bcrypt 落库）。"""
    with session() as conn:
        with conn.cursor() as cur:
            team_name = _check_team(cur, req.team_id)
            _username_taken(cur, req.username)
            pwd_hash = bcrypt.hashpw(req.password.encode(), bcrypt.gensalt()).decode()
            try:
                cur.execute(
                    "INSERT INTO users (username, display_name, email, password_hash, role, team_id, status) "
                    "VALUES (%s, %s, %s, %s, %s, %s, 1)",
                    (req.username, req.display_name, req.email, pwd_hash, req.role, req.team_id),
                )
            except IntegrityError:
                raise HTTPException(status_code=409, detail=f"登录名已存在：{req.username}") from None
            cur.execute("SELECT LAST_INSERT_ID() AS id")
            new_id = cur.fetchone()["id"]
            # 建档只留一行（初始口令不在此列——它只以 bcrypt 摘要落库，谁也读不回来）。
            # 一个账号建起来摆在那儿，日后哪一栏改过由 `update_user` 逐栏留痕，不必把初始值再抄一遍。
            _op(cur, admin, "user", "create", "账号记录", new_id, req.username, None, "已创建",
                detail={"姓名": req.display_name,
                        "角色": ROLE_LABEL.get(req.role, req.role),
                        "团队": team_name or "未归属"})
            cur.execute(USER_SELECT + "WHERE u.id = %s", (new_id,))
            row = cur.fetchone()
        log.info("user_created id=%s account=%s role=%s by=%s",
                 new_id, req.username, req.role, admin["username"])
        return _to_out(row)


@router.put("/users/{user_id}", response_model=UserOut)
def update_user(user_id: int, req: UserEdit, admin: dict = Depends(require_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            target = _user_or_404(cur, user_id)
            if target["pinned"]:
                if req.role != "admin":
                    raise HTTPException(status_code=409, detail=f"内置账号「{target['username']}」不可变更角色")
                if req.status == 0:
                    raise HTTPException(status_code=409, detail=f"内置账号「{target['username']}」不可禁用")
            team_name = _check_team(cur, req.team_id)
            status = target["status"] if req.status is None else req.status
            if _loses_last_admin(cur, user_id, req.role, status):
                raise HTTPException(status_code=409, detail="必须保留一名启用的系统管理员")
            cur.execute(
                "UPDATE users SET display_name=%s, email=%s, role=%s, team_id=%s, status=%s WHERE id=%s",
                (req.display_name, req.email, req.role, req.team_id, status, user_id),
            )
            # 一次 PUT 五栏全送，留痕只写真的换了的那几栏（同一只批次号串成一次操作）
            for label, old, new in (("姓名", target["display_name"], req.display_name),
                                    ("邮箱", target["email"], req.email),
                                    ("角色", ROLE_LABEL.get(target["role"], target["role"]),
                                     ROLE_LABEL.get(req.role, req.role)),
                                    ("所属团队", target["team_name"] or "未归属",
                                     team_name or "未归属")):
                if old != new:
                    _op(cur, admin, "user", "update", label, user_id, target["username"],
                        oplog.value_text(old), oplog.value_text(new))
            if status != target["status"]:
                _op(cur, admin, "user", "enable" if status else "disable", "状态", user_id,
                    target["username"], oplog.STATUS_TEXT.get(target["status"]),
                    oplog.STATUS_TEXT.get(status))
            cur.execute(USER_SELECT + "WHERE u.id = %s", (user_id,))
            row = cur.fetchone()
        log.info("user_updated id=%s account=%s role=%s by=%s",
                 user_id, target["username"], req.role, admin["username"])
        return _to_out(row)


@router.patch("/users/{user_id}", response_model=UserOut)
def set_user_status(user_id: int, req: UserStatusIn, admin: dict = Depends(require_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            target = _user_or_404(cur, user_id)
            if target["pinned"] and req.status == 0:
                raise HTTPException(status_code=409, detail=f"内置账号「{target['username']}」不可禁用")
            if _loses_last_admin(cur, user_id, target["role"], req.status):
                raise HTTPException(status_code=409, detail="必须保留一名启用的系统管理员")
            cur.execute("UPDATE users SET status=%s WHERE id=%s", (req.status, user_id))
            if req.status != target["status"]:
                _op(cur, admin, "user", "enable" if req.status else "disable", "状态", user_id,
                    target["username"], oplog.STATUS_TEXT.get(target["status"]),
                    oplog.STATUS_TEXT.get(req.status))
            cur.execute(USER_SELECT + "WHERE u.id = %s", (user_id,))
            row = cur.fetchone()
        log.info("user_status_changed id=%s status=%s by=%s", user_id, req.status, admin["username"])
        return _to_out(row)


@router.put("/users/{user_id}/password")
def reset_password(user_id: int, req: PasswordIn, admin: dict = Depends(require_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            target = _user_or_404(cur, user_id)
            cur.execute(
                "UPDATE users SET password_hash=%s WHERE id=%s",
                (bcrypt.hashpw(req.password.encode(), bcrypt.gensalt()).decode(), user_id),
            )
            # 口令本身（明文与摘要）都不进审计：时间线要说的是"谁在什么时候把谁的口令换了"
            _op(cur, admin, "user", "reset_password", "登录密码", user_id, target["username"],
                None, "已重置")
        log.warning("user_password_reset id=%s account=%s by=%s", user_id, target["username"], admin["username"])
        return {"ok": True}


@router.delete("/users/{user_id}")
def delete_user(user_id: int, admin: dict = Depends(require_admin)):
    """删除后该用户的通知与界面偏好一并清除（外键级联），台账中的归属/录入人置空保留。"""
    if user_id == admin["id"]:
        raise HTTPException(status_code=409, detail="不能删除当前登录账号")
    with session() as conn:
        with conn.cursor() as cur:
            target = _user_or_404(cur, user_id)
            if target["pinned"]:
                raise HTTPException(status_code=409, detail=f"内置账号「{target['username']}」不可删除")
            if _loses_last_admin(cur, user_id, target["role"], 0):
                raise HTTPException(status_code=409, detail="必须保留一名系统管理员")
            _op(cur, admin, "user", "delete", "账号记录", user_id, target["username"],
                oplog.STATUS_TEXT.get(target["status"]), "已删除")
            cur.execute("DELETE FROM users WHERE id = %s", (user_id,))
        log.warning("user_deleted id=%s account=%s by=%s", user_id, target["username"], admin["username"])
        return {"ok": True}
