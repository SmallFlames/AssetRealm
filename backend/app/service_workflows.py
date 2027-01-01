"""流程配置持久化。工单在申请时冻结流程配置。"""
from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator

from . import oplog
from .config import settings
from .db import session
from .deps import current_user

router = APIRouter(tags=["流程配置"])

_PRESETS = (
    ("create", "虚拟机创建流程", "用户申请创建虚拟机，系统自动执行并完成资产登记", True),
    ("change", "虚拟机变更流程", "审核虚拟机规格变更，调整配置并更新资产台账", False),
    ("renew", "虚拟机续期流程", "审核虚拟机续期申请，更新资产到期日期", True),
    ("recycle", "虚拟机回收流程", "核实已停用的虚拟机，完成回收处置并记录结果", False),
    ("address", "IP 地址申请流程", "审核网络使用需求，分配可用 IP 地址并登记用途", True),
    ("support", "运维支持流程", "系统管理组受理运维需求，记录处理过程并反馈结果", False),
)
BUILTIN_IDS = tuple(item[0] for item in _PRESETS)
DEFAULT_CONFIG = {"workflows": [dict(id=k, kind=k, name=n, description=d, note="", automatic=a,
                                     status="enabled" if k == "create" else "draft",
                                     approval="single", approvers="系统管理员")
                                for k, n, d, a in _PRESETS],
                  "terms": [7, 30, 90, 180, 365], "timeout": 1}


class Workflow(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    kind: Literal["create", "change", "renew", "recycle", "address", "support", "custom"]
    category: Literal["资源申请","资源变更","资源回收","运维服务","其他服务"] | None = None
    name: str = Field(min_length=1, max_length=30)
    description: str = Field(default="", max_length=100)
    note: str = Field(default="", max_length=200)
    automatic: bool
    status: Literal["draft", "enabled", "disabled"]
    approval: Literal["none", "single", "multi"] = "single"
    approvers: str = Field(default="系统管理员", max_length=500)
    approver_ref: str | None = Field(default=None, max_length=32, pattern=r"^(team|user):[1-9][0-9]*$")
    action: str = Field(default="", max_length=100)
    team: str = Field(default="系统管理组", max_length=100)
    asset_registration: bool = True
    notify: bool = True
    os: str | None = Field(default=None, max_length=50)
    days: int | None = Field(default=None, ge=1, le=36500)
    shutdown_minutes: int = Field(default=1, ge=1, le=60)

    @model_validator(mode="after")
    def default_action(self):
        if self.id not in BUILTIN_IDS:
            # 旧的自建记录保留原设置，但不参与内置服务路由，也不补入内置执行动作。
            self.category = self.category or "其他服务"
            return self
        if self.category is not None:
            raise ValueError("内置服务分类不可更改")
        if self.id == "recycle":
            self.automatic = True
            self.asset_registration = True
            self.action = "关机并销毁虚拟机"
        if not self.action:
            self.action = {"create": "创建虚拟机", "change": "变更虚拟机配置", "renew": "延长虚拟机使用期限",
                           "recycle": "回收虚拟机",
                           "address": "分配 IP 地址", "support": "处理运维需求"}[self.kind]
        return self


class ConfigData(BaseModel):
    workflows: list[Workflow] = Field(min_length=len(BUILTIN_IDS), max_length=len(BUILTIN_IDS)+15)
    terms: list[int] = Field(min_length=1, max_length=100)
    timeout: int = Field(ge=1, le=36500)

    @model_validator(mode="after")
    def validate_config(self):
        ids = [x.id for x in self.workflows]
        names = [x.name.strip().casefold() for x in self.workflows]
        if len(ids) != len(set(ids)) or len(names) != len(set(names)) or "" in names:
            raise ValueError("流程名称或编号重复，或者名称为空")
        by_id = {f.id: f for f in self.workflows}
        if any(key not in by_id or by_id[key].kind != key for key in BUILTIN_IDS):
            raise ValueError("内置流程不可删除或更改服务绑定")
        self.workflows = [by_id[key] for key in BUILTIN_IDS] + [
            f for f in self.workflows if f.id not in BUILTIN_IDS
        ]
        if any(not 1 <= n <= 36500 for n in self.terms) or len(set(self.terms)) != len(self.terms):
            raise ValueError("使用时长必须是不重复的 1 至 36500 的整数")
        return self


class ConfigOut(ConfigData):
    revision: int = Field(ge=0)


class ConfigView(ConfigOut):
    can_manage_recycle: bool


def _decode(row):
    value = row["config_json"]
    return json.loads(value) if isinstance(value, str) else value


def _validate_changes(before: dict, after: dict) -> None:
    for key, old in before.items():
        new = after.get(key)
        if new is None:
            if key in BUILTIN_IDS or old["status"] == "enabled":
                raise HTTPException(422, "预置流程和启用中的流程不可删除")
            continue
        if any(old[field] != new[field] for field in ("kind", "name", "description")):
            raise HTTPException(422, "流程类型、名称和说明创建后不可修改")
        if old["status"] != new["status"]:
            target = "disabled" if old["status"] == "enabled" else "enabled"
            if new["status"] != target:
                raise HTTPException(422, "不支持该流程状态变更")
    for key in after.keys() - before.keys():
        if after[key]["kind"] != "custom":
            raise HTTPException(422, "新建流程必须独立配置，不能绑定内置服务")
        if after[key]["status"] != "draft":
            raise HTTPException(422, "新增流程须先保存为草稿")


@router.get("/service-workflows/approvers")
def approver_options(user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, username, display_name FROM users WHERE username=%s "
                        "AND role='admin' AND pinned=1 AND status=1", (settings.admin_user,))
            admin = cur.fetchone()
            cur.execute("SELECT id, name FROM teams WHERE status=1 ORDER BY pinned DESC, id")
            teams = cur.fetchall()
    result = []
    if admin:
        name = f"{admin['display_name']}（{admin['username']}）"
        result.append({"value": f"user:{admin['id']}", "label": f"用户 · {name}", "name": name})
    result.extend({"value": f"team:{team['id']}", "label": f"团队 · {team['name']}", "name": team['name']} for team in teams)
    return result


@router.get("/service-workflows", response_model=ConfigView)
def get_config(user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT config_json, revision FROM service_workflow_config WHERE id=1")
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=503, detail="流程配置未初始化，请执行数据库迁移")
            from .instance_workflow import builtin
            return {**_decode(row), "revision": row["revision"], "can_manage_recycle": builtin(cur,user)}


@router.put("/service-workflows", response_model=ConfigView)
def put_config(req: ConfigOut, user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT config_json, revision FROM service_workflow_config WHERE id=1 FOR UPDATE")
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=503, detail="流程配置未初始化，请执行数据库迁移")
            if row["revision"] != req.revision:
                raise HTTPException(status_code=409, detail="流程配置已被其他用户修改，请刷新后重试")
            previous = ConfigData.model_validate(_decode(row)).model_dump()
            data = req.model_dump(exclude={"revision"})
            before_flows = {item["id"]: item for item in previous["workflows"]}
            after_flows = {item["id"]: item for item in data["workflows"]}
            _validate_changes(before_flows, after_flows)
            from .instance_workflow import builtin
            can_manage = builtin(cur,user)
            recycle = after_flows.get("recycle")
            if recycle and before_flows.get("recycle") != recycle:
                if recycle["kind"] != "recycle" or recycle["approval"] == "multi":
                    raise HTTPException(422, "虚拟机回收仅支持无需审批或单人审批")
                if not can_manage:
                    raise HTTPException(403, "仅内置系统管理员可以修改回收审批与销毁规则")
            for flow in data["workflows"]:
                old = before_flows.get(flow["id"])
                activating = (old and flow["status"] == "enabled" and flow["approval"] != "none"
                              and (old["status"] != "enabled" or (flow["id"]=="recycle" and (old["approval"]=="none" or not flow["approver_ref"]))))
                if old and not activating and (old["approver_ref"], old["approvers"]) == (flow["approver_ref"], flow["approvers"]):
                    continue
                ref = flow["approver_ref"]
                if activating and ref is None and flow["approvers"] != "系统管理员":
                    # 旧流程只保存了团队名，首次发布时绑定当前启用的团队。
                    cur.execute("SELECT id FROM teams WHERE name=%s AND status=1", (flow["approvers"],))
                    team = cur.fetchone()
                    if not team:
                        raise HTTPException(422, "原审批团队不可用，请重新选择审批人")
                    ref = flow["approver_ref"] = f"team:{team['id']}"
                if ref is None:
                    if flow["approvers"] != "系统管理员":
                        raise HTTPException(status_code=422, detail="审批人只能选择内置系统管理员或启用的团队")
                    cur.execute("SELECT id, username, display_name FROM users WHERE username=%s "
                                "AND role='admin' AND pinned=1 AND status=1", (settings.admin_user,))
                    found = cur.fetchone()
                    if not found:
                        raise HTTPException(status_code=422, detail="内置系统管理员不可用")
                    flow["approver_ref"] = f"user:{found['id']}"
                    flow["approvers"] = f"{found['display_name']}（{found['username']}）"
                    continue
                kind, identifier = ref.split(":", 1)
                if kind == "user":
                    cur.execute("SELECT username, display_name FROM users WHERE id=%s AND username=%s "
                                "AND role='admin' AND pinned=1 AND status=1", (int(identifier), settings.admin_user))
                    found = cur.fetchone()
                    if not found:
                        raise HTTPException(status_code=422, detail="审批用户只能选择内置系统管理员")
                    flow["approvers"] = f"{found['display_name']}（{found['username']}）"
                else:
                    cur.execute("SELECT name FROM teams WHERE id=%s AND status=1", (int(identifier),))
                    found = cur.fetchone()
                    if not found:
                        raise HTTPException(status_code=422, detail="审批团队不存在或已停用")
                    flow["approvers"] = found["name"]
            if previous == data:
                return {**data, "revision": row["revision"], "can_manage_recycle":can_manage}
            revision = row["revision"] + 1
            cur.execute("UPDATE service_workflow_config SET config_json=%s, revision=%s, updated_by=%s WHERE id=1",
                        (json.dumps(data, ensure_ascii=False), revision, user["username"]))
            for flow_id in before_flows.keys() | after_flows.keys():
                old, new = before_flows.get(flow_id), after_flows.get(flow_id)
                if old == new:
                    continue
                action = "create" if old is None else "delete" if new is None else "update"
                oplog.insert(cur, event_type="platform_op", object_type="platform", action=action, field="流程配置",
                             ref=flow_id, label=(new or old)["name"], user=user,
                             old=json.dumps(old, ensure_ascii=False) if old else None,
                             new=json.dumps(new, ensure_ascii=False) if new else None)
            for key, label in (("terms", "可选使用时长"), ("timeout", "启动后验证时限")):
                if previous[key] != data[key]:
                    oplog.insert(cur, event_type="platform_op", object_type="platform", action="update", field=label,
                                 ref="service_workflow_config", label="服务流程规则", user=user,
                                 old=json.dumps(previous[key], ensure_ascii=False), new=json.dumps(data[key], ensure_ascii=False))
            return {**data, "revision": revision, "can_manage_recycle":can_manage}
