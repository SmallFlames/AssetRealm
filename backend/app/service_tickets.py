"""持久化虚拟机申请、资源评估和单人审批。"""
from __future__ import annotations

import ipaddress
import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from pymysql.err import IntegrityError

from . import nodes, pveclient, secrets_box, segments
from .db import session
from .deps import current_user
from .logger import get_logger
from .service_workflows import ConfigData

log = get_logger("service_tickets")

router = APIRouter(tags=["服务工单"])
GIB = 1024 ** 3
STEPS = [("submit", "提交申请"), ("assessment", "资源评估"), ("approval", "审批确认"),
         ("create", "创建虚拟机"), ("sync", "等待启动与同步台账"), ("verify", "SSH 验证与交付")]


class Owner(BaseModel):
    id: int | None = None
    name: str = Field(default="", max_length=64)
    username: str | None = None


class Application(BaseModel):
    name: str = Field(min_length=1, max_length=63, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9.\-]*$")
    os: str = Field(min_length=1, max_length=50)
    cpu: int = Field(ge=1, le=1024)
    ram: int = Field(ge=1, le=1048576)
    disk: int = Field(ge=1, le=2147483647)
    data: int = Field(ge=0, le=2147483647)
    purpose: str = Field(min_length=1, max_length=500)
    days: int = Field(ge=1, le=36500)
    env: Literal["生产", "测试", "开发", "演示"]
    level: Literal["一般", "重要", "核心"]
    ownerType: Literal["team", "personal", "project"]
    ownerObject: Owner

    @field_validator("purpose", "os")
    @classmethod
    def clean_text(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value


class CreateIn(BaseModel):
    request_key: str = Field(min_length=16, max_length=64, pattern=r"^[A-Za-z0-9-]+$")
    workflow_revision: int = Field(ge=0)
    spec: Application


class ReviewIn(BaseModel):
    revision: int
    action: Literal["approve", "return", "reject"]
    reason: str = Field(default="", max_length=500)
    candidate_id: int | None = None
    ip: str | None = None
    vmid: int | None = Field(default=None, ge=100, le=999999999)


class RetryIn(BaseModel):
    revision: int
    spec: Application


class RevisionIn(BaseModel):
    revision: int


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


def _dump(value):
    return json.dumps(value, ensure_ascii=False, default=str)


def _get(cur, number, lock=False):
    cur.execute("SELECT * FROM service_tickets WHERE ticket_no=%s" + (" FOR UPDATE" if lock else ""), (number,))
    ticket = cur.fetchone()
    if not ticket:
        raise HTTPException(404, "工单不存在")
    return ticket


def _is_approver(cur, ticket, user):
    if ticket["approver_kind"] == "none":
        return False
    if ticket["approver_kind"] == "user":
        return ticket["approver_id"] == user["id"]
    cur.execute("SELECT 1 FROM users u JOIN teams t ON t.id=u.team_id "
                "WHERE u.id=%s AND u.status=1 AND t.id=%s AND t.status=1",
                (user["id"], ticket["approver_id"]))
    return bool(cur.fetchone())


def _visible(cur, ticket, user):
    from .instance_workflow import builtin
    if ticket.get("kind") == "recycle" and _json(ticket["request_json"]).get("owner_id")==user["id"]:
        return True
    if ticket["status"] == "待处理" and builtin(cur,user):
        return True
    if ticket["applicant_id"] == user["id"] or _is_approver(cur, ticket, user):
        return True
    cur.execute("SELECT 1 FROM service_ticket_events WHERE ticket_id=%s AND actor_id=%s LIMIT 1",
                (ticket["id"], user["id"]))
    return bool(cur.fetchone())


def _event(cur, ticket, kind, user=None, detail=None, payload=None):
    cur.execute("INSERT INTO service_ticket_events (ticket_id,attempt,event_type,actor_id,actor_name,detail,payload) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (ticket["id"], ticket["attempt"], kind, user["id"] if user else None,
                 (user.get("display_name") or user["username"]) if user else "系统",
                 detail, _dump(payload) if payload is not None else None))


def _steps(cur, ticket_id, attempt):
    values = []
    args = []
    for i, (key, label) in enumerate(STEPS, 1):
        status = {"submit": "done", "assessment": "running"}.get(key, "pending")
        start = "NULL" if status == "pending" else "NOW(6)"
        end = "NOW(6)" if status == "done" else "NULL"
        values.append(f"(%s,%s,%s,%s,%s,%s,{start},{end})")
        args.extend((ticket_id, attempt, key, i, label, status))
    cur.execute("INSERT INTO service_ticket_steps (ticket_id,attempt,step_key,step_order,label,status,started_at,finished_at) "
                "VALUES " + ",".join(values), args)


def _step(cur, ticket, key, status, detail=None):
    cur.execute("UPDATE service_ticket_steps SET status=%s,detail=%s,"
                "started_at=IF(%s='pending',NULL,COALESCE(started_at,NOW(6))),"
                "finished_at=IF(%s='done',NOW(6),NULL) "
                "WHERE ticket_id=%s AND attempt=%s AND step_key=%s",
                (status, detail, status, status, ticket["id"], ticket["attempt"], key))
    cur.execute("SELECT COUNT(*) AS n FROM service_ticket_steps WHERE ticket_id=%s AND attempt=%s AND status='done'",
                (ticket["id"], ticket["attempt"]))
    return round(100 * cur.fetchone()["n"] / len(STEPS))


def _validate_owner(cur, spec, user):
    if spec.ownerType == "personal":
        spec.ownerObject = Owner(id=user["id"], name=user["display_name"] or user["username"], username=user["username"])
        return
    table = "teams" if spec.ownerType == "team" else "projects"
    cur.execute(f"SELECT id,name FROM {table} WHERE id=%s AND status=1", (spec.ownerObject.id,))
    obj = cur.fetchone()
    if not obj:
        raise HTTPException(422, "归属对象不存在或已停用")
    spec.ownerObject = Owner(id=obj["id"], name=obj["name"])


def _workflow(cur, revision):
    cur.execute("SELECT config_json,revision FROM service_workflow_config WHERE id=1 FOR SHARE")
    row = cur.fetchone()
    if not row:
        raise HTTPException(503, "流程配置未初始化")
    if row["revision"] != revision:
        raise HTTPException(409, "流程配置已更新，请刷新后重试")
    cfg = ConfigData.model_validate(_json(row["config_json"]))
    flow = next(item for item in cfg.workflows if item.id == "create")
    if flow.status != "enabled":
        raise HTTPException(409, "虚拟机创建流程未启用")
    if flow.approval != "single":
        raise HTTPException(409, "目前仅支持单人审批的真实工单")
    if not flow.approver_ref:
        raise HTTPException(409, "流程审批人未绑定，请先重新保存流程配置")
    kind, identifier = flow.approver_ref.split(":")
    table = "users" if kind == "user" else "teams"
    cur.execute(f"SELECT id FROM {table} WHERE id=%s AND status=1", (int(identifier),))
    if not cur.fetchone():
        raise HTTPException(409, "流程审批对象不可用")
    return cfg, flow, kind, int(identifier)


def _candidates(spec, matching, snapshot, focus):
    """CPU 按即时剩余线程估算，内存和单池按剩余字节检查。"""
    by_host = {row["source_host_id"]: row for row in matching}
    result = []
    for node in snapshot:
        template = by_host.get(node.source_host_id)
        if not template or not _usable(node):
            continue
        free_cpu = node.cpu_threads * max(0, 1 - node.cpu_pct / 100)
        free_mem = node.mem_total - node.mem_used
        if free_cpu < spec["cpu"] or free_mem < spec["ram"] * GIB:
            continue
        names = focus.get(f"{node.source_host_id}/{node.node}")
        for pool in node.storages:
            if names is not None and pool.name not in names:
                continue
            if not pool.active or not pool.enabled or "images" not in [value.strip() for value in pool.content.split(",")] or pool.total_bytes <= 0:
                continue
            disk = (spec["disk"] + spec["data"]) * GIB
            if pool.avail_bytes < disk or pool.avail_bytes > pool.total_bytes:
                continue
            score = min((free_cpu-spec["cpu"])/node.cpu_threads,
                        (free_mem-spec["ram"]*GIB)/node.mem_total,
                        (pool.avail_bytes-disk)/pool.total_bytes)
            result.append((score, node, pool, template))
    return sorted(result, key=lambda x: (-x[0], x[1].source_host_id, x[1].node, x[2].name))


def _enqueue(cur, ticket_id):
    # 与申请、步骤、事件在同一事务提交。排程进程能看到任务时，申请已完整落库。
    cur.execute("INSERT INTO service_ticket_assessments (ticket_id) VALUES (%s)", (ticket_id,))


def _claim():
    with session() as conn, conn.cursor() as cur:
        cur.execute("SELECT ticket_id,runs FROM service_ticket_assessments WHERE due_at<=NOW(6) "
                    "ORDER BY due_at,ticket_id LIMIT 20 FOR UPDATE SKIP LOCKED")
        jobs = {r["ticket_id"]: r["runs"] + 1 for r in cur.fetchall()}
        if not jobs:
            return []
        # 到期可重新领取。runs 与工单 revision 一起阻止迟到的结果覆盖新一轮。
        cur.execute("UPDATE service_ticket_assessments SET runs=runs+1,due_at=NOW(6)+INTERVAL 3 MINUTE "
                    "WHERE ticket_id IN %s", (tuple(jobs),))
        cur.execute("SELECT id,ticket_no,attempt,revision,request_json FROM service_tickets "
                    "WHERE id IN %s AND status='评估中' AND current_step='assessment'", (tuple(jobs),))
        return [dict(t, runs=jobs[t["id"]], spec=_json(t["request_json"])) for t in cur.fetchall()]


def _collect(host):
    # 只读已匹配镜像的数据源，不触发物理机面板的全量刷新和 SSH 硬件探测。
    try:
        metrics = pveclient.fetch_node_metrics(
            host["api_addr"], host["port"], host["realm"], host["account"],
            secrets_box.decrypt_password(host["password_enc"]), host["id"], host["name"], placement_only=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        return [nodes._to_out(m, host["status"], stamp, False) for m in metrics]
    except pveclient.PveError as exc:
        log.warning("ticket_metrics_unavailable source=%s reason=%s", host["id"], exc)
    except Exception:
        log.exception("ticket_metrics_failed source=%s", host["id"])
    return []


def _usable(node):
    # 网卡、历史曲线等非调度指标缺失也可能写入 node.error。
    return bool(node.node and node.node_status == "online" and node.cpu_threads and node.cpu_threads > 0
                and node.cpu_pct is not None and 0 <= node.cpu_pct <= 100
                and node.mem_total and node.mem_total > 0 and node.mem_used is not None
                and 0 <= node.mem_used <= node.mem_total and node.storages)


def _incomplete(snapshot, matching, focus):
    online = set()
    for node in snapshot:
        if node.node_status == "offline":
            continue
        if not _usable(node):
            return True
        online.add(node.source_host_id)
        names = focus.get(f"{node.source_host_id}/{node.node}")
        if names and not set(names).issubset(pool.name for pool in node.storages):
            return True
        for pool in node.storages:
            if names is not None and pool.name not in names:
                continue
            if pool.enabled and "images" in (v.strip() for v in pool.content.split(",")) and (
                    not pool.active or pool.total_bytes <= 0 or not 0 <= pool.avail_bytes <= pool.total_bytes):
                return True
    return any(t["source_host_id"] not in online for t in matching)


def _finish(job, candidates, incomplete, has_template):
    with session() as conn, conn.cursor() as cur:
        ticket = _get(cur, job["ticket_no"], lock=True)
        if ticket["status"] != "评估中" or ticket["revision"] != job["revision"]:
            return
        cur.execute("SELECT runs FROM service_ticket_assessments WHERE ticket_id=%s FOR UPDATE", (ticket["id"],))
        claim = cur.fetchone()
        if not claim or claim["runs"] != job["runs"]:
            return
        # 某一源慢时先补采，避免错过更优的位置。持续不可达也不阻塞其他已核实的可行方案。
        if incomplete and (not candidates or job["runs"] < 3):
            delay = min(300, 5 * 2 ** min(job["runs"] - 1, 6))
            cur.execute("UPDATE service_ticket_assessments SET due_at=NOW(6)+INTERVAL %s SECOND "
                        "WHERE ticket_id=%s", (delay, ticket["id"]))
            log.info("ticket_assessment_deferred id=%s run=%s delay=%s", ticket["id"], job["runs"], delay)
            return
        if candidates:
            cur.executemany("INSERT INTO service_ticket_candidates "
                            "(ticket_id,attempt,source_host_id,source_name,node_name,storage_name,template_id,template_vmid,rank_no,collected_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            [(ticket["id"], ticket["attempt"], node.source_host_id, node.source_host_name, node.node,
                              pool.name, template["id"], template["vmid"], rank, node.collected_at)
                             for rank, (_, node, pool, template) in enumerate(candidates, 1)])
            progress = _step(cur, ticket, "assessment", "done")
            status, step, reason = "待审批", "approval", "已生成资源推荐" + ("，部分数据源采集不完整" if incomplete else "")
        else:
            reason = "没有可用的匹配模板" if not has_template else "没有同时满足计算资源和单存储池容量的候选"
            progress = _step(cur, ticket, "assessment", "done", reason)
            status, step = "已退回", "assessment"
        cur.execute("UPDATE service_tickets SET status=%s,current_step=%s,progress=%s,revision=revision+1 WHERE id=%s",
                    (status, step, progress, ticket["id"]))
        _event(cur, ticket, "资源评估", detail=reason, payload={"runs":job["runs"]})
        cur.execute("DELETE FROM service_ticket_assessments WHERE ticket_id=%s", (ticket["id"],))


def assess_due():
    jobs = _claim()
    if not jobs:
        return
    # 同一批申请共用一次采集，等待 PVE 时不占用数据库连接。
    with session() as conn, conn.cursor() as cur:
        hosts = {}
        for job in jobs:
            spec = job["spec"]
            cur.execute("SELECT t.id,t.source_host_id,t.vmid,h.id AS host_id,h.name,h.status,h.api_addr,"
                        "h.port,h.realm,h.account,h.password_enc FROM system_templates t "
                        "JOIN pve_hosts h ON h.id=t.source_host_id "
                        "WHERE t.enabled=1 AND h.status<>'disabled' AND t.os=%s AND t.size<=%s ORDER BY t.id",
                        (spec["os"], spec["disk"]))
            job["matching"] = list(cur.fetchall())
            for t in job["matching"]:
                hosts[t["host_id"]] = dict(t, id=t["host_id"])
        focus = nodes._focus_rows(cur)
    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="ticket") as pool:
        snapshots = dict(zip(hosts, pool.map(_collect, hosts.values())))
    for job in jobs:
        try:
            matching = job["matching"]
            snapshot = [n for key in {t["source_host_id"] for t in matching} for n in snapshots[key]]
            _finish(job, _candidates(job["spec"], matching, snapshot, focus),
                    _incomplete(snapshot, matching, focus), bool(matching))
        except Exception:
            log.exception("ticket_assessment_failed id=%s run=%s", job["id"], job["runs"])


def _serialize(cur, ticket, user, detail=True, approver=None, admin=False):
    from . import instance_workflow as instances
    if approver is None:
        approver = _is_approver(cur, ticket, user)
    if ticket.get("kind") == "recycle":
        from .recycle_tickets import serialize
        return serialize(cur,ticket,user,detail,approver,admin)
    base = {"kind":"create","id":ticket["ticket_no"], "status":ticket["status"], "revision":ticket["revision"],
            "mine":ticket["applicant_id"] == user["id"], "can_review":ticket["status"] == "待审批" and approver,
            "can_assess":approver, "can_continue":ticket["status"] == "待处理" and (admin or approver), "owner":ticket["applicant_name"], "spec":_json(ticket["request_json"]),
            "progress":ticket["progress"], "current_step":ticket["current_step"],
            "decision":_json(ticket["decision_json"]), "created_at":ticket["created_at"]}
    if not detail:
        return {**base, "steps":[], "events":[], "candidates":[]}
    cur.execute("SELECT label,step_key,status,detail FROM service_ticket_steps WHERE ticket_id=%s AND attempt=%s ORDER BY step_order",
                (ticket["id"], ticket["attempt"]))
    steps = list(cur.fetchall())
    cur.execute("SELECT event_type,actor_name,detail,created_at,payload FROM service_ticket_events WHERE ticket_id=%s ORDER BY id",
                (ticket["id"],))
    events = list(cur.fetchall())
    cur.execute("SELECT id,source_name,node_name,storage_name,template_vmid,rank_no,collected_at FROM service_ticket_candidates "
                "WHERE ticket_id=%s AND attempt=%s ORDER BY rank_no", (ticket["id"], ticket["attempt"]))
    candidates = list(cur.fetchall())
    return {**base, **instances.details(cur,ticket,user,approver), "steps":steps, "events":events, "candidates":candidates}


@router.post("/service-tickets", status_code=201)
def create(req: CreateIn, user:dict = Depends(current_user), receipt:bool = False):
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM service_tickets WHERE applicant_username=%s AND request_key=%s",
                        (user["username"], req.request_key))
            existing = cur.fetchone()
            if existing:
                if existing["applicant_id"] != user["id"]:
                    raise HTTPException(409, "申请标识不可用")
                _validate_owner(cur, req.spec, user)
                if _json(existing["request_json"]) != req.spec.model_dump():
                    raise HTTPException(409, "重复提交的申请内容不一致")
                return {"id": existing["ticket_no"]} if receipt else _serialize(cur, existing, user)
            cfg, flow, kind, approver = _workflow(cur, req.workflow_revision)
            if req.spec.days not in cfg.terms:
                raise HTTPException(422, "使用期限不在可选范围")
            _validate_owner(cur, req.spec, user)
            number = "VM-" + secrets.token_hex(12).upper()
            try:
                cur.execute("INSERT INTO service_tickets (ticket_no,request_key,applicant_id,applicant_username,applicant_name,"
                            "status,request_json,workflow_json,approver_kind,approver_id,current_step,progress) "
                            "VALUES (%s,%s,%s,%s,%s,'评估中',%s,%s,%s,%s,'assessment',%s)",
                            (number, req.request_key, user["id"], user["username"], user["display_name"] or user["username"],
                             _dump(req.spec.model_dump()), _dump({"workflow":flow.model_dump(),"timeout":cfg.timeout,
                                                                "revision":req.workflow_revision}), kind, approver, round(100 / len(STEPS))))
            except IntegrityError:
                raise HTTPException(409, "申请已提交，请刷新工单列表") from None
            ticket = {"id": cur.lastrowid, "attempt": 1}
            _steps(cur,ticket["id"],1)
            _event(cur,ticket,"提交申请",user,payload=req.spec.model_dump())
            _enqueue(cur,ticket["id"])
            return {"id": number} if receipt else _serialize(cur,_get(cur,number),user)


@router.get("/service-tickets")
def list_tickets(user:dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            from .config import settings
            cur.execute("SELECT IF(g.status=1,u.team_id,NULL) AS team_id, "
                        "(u.username=%s AND u.pinned=1 AND u.role='admin') AS is_builtin "
                        "FROM users u LEFT JOIN teams g ON g.id=u.team_id "
                        "WHERE u.id=%s AND u.status=1", (settings.admin_user,user["id"]))
            membership = cur.fetchone()
            team_id = membership["team_id"] or 0 if membership else 0
            admin = bool(membership and membership["is_builtin"])
            cur.execute("SELECT t.* FROM service_tickets t WHERE (%s AND t.status='待处理') OR t.applicant_id=%s OR "
                        "EXISTS (SELECT 1 FROM service_recycle_runs r WHERE r.ticket_id=t.id AND r.owner_user_id=%s) OR "
                        "EXISTS (SELECT 1 FROM service_ticket_events e WHERE e.ticket_id=t.id AND e.actor_id=%s) OR "
                        "(t.approver_kind='user' AND t.approver_id=%s) OR "
                        "(t.approver_kind='team' AND t.approver_id=%s) "
                        "ORDER BY t.created_at DESC,t.id DESC LIMIT 500",
                        (admin,user["id"],user["id"],user["id"],user["id"],team_id))
            tickets = list(cur.fetchall())
            return [_serialize(cur,t,user,detail=False,admin=admin,approver=(
                t["approver_kind"] == "user" and t["approver_id"] == user["id"] or
                t["approver_kind"] == "team" and t["approver_id"] == team_id)) for t in tickets]


@router.get("/service-tickets/{number}")
def get_ticket(number:str, user:dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            ticket = _get(cur,number)
            if not _visible(cur,ticket,user):
                raise HTTPException(404,"工单不存在")
            return _serialize(cur,ticket,user)


@router.put("/service-tickets/{number}/application")
def resubmit(number:str, req:RetryIn, user:dict = Depends(current_user), receipt:bool = False):
    with session() as conn:
        with conn.cursor() as cur:
            ticket = _get(cur,number,lock=True)
            if ticket.get("kind") == "recycle":
                raise HTTPException(409, "请使用虚拟机回收工单操作")
            if ticket["applicant_id"] != user["id"]:
                raise HTTPException(404,"工单不存在")
            if ticket["revision"] != req.revision or ticket["status"] != "已退回":
                raise HTTPException(409,"工单状态已变化，请刷新后重试")
            cfg = ConfigData.model_validate(_json_config(cur))
            if not any(w.id == "create" and w.status == "enabled" for w in cfg.workflows):
                raise HTTPException(409, "虚拟机创建流程未启用")
            if req.spec.days not in cfg.terms:
                raise HTTPException(422,"使用期限不在可选范围")
            _validate_owner(cur,req.spec,user)
            attempt = ticket["attempt"] + 1
            cur.execute("UPDATE service_tickets SET status='评估中',attempt=%s,request_json=%s,"
                        "current_step='assessment',revision=revision+1,decision_json=NULL,progress=%s WHERE id=%s",
                        (attempt,_dump(req.spec.model_dump()),round(100 / len(STEPS)),ticket["id"]))
            ticket["attempt"] = attempt
            _steps(cur,ticket["id"],attempt)
            _event(cur,ticket,"修改后重新提交",user,payload=req.spec.model_dump())
            _enqueue(cur,ticket["id"])
            return {"id": number} if receipt else _serialize(cur,_get(cur,number),user)


@router.post("/service-tickets/{number}/assessment")
def reassess(number:str, req:RevisionIn, user:dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            ticket = _get(cur,number,lock=True)
            if ticket.get("kind") == "recycle":
                raise HTTPException(409, "请使用虚拟机回收工单操作")
            if not _is_approver(cur,ticket,user):
                raise HTTPException(404,"工单不存在")
            if ticket["revision"] != req.revision or ticket["status"] != "待审批" or ticket["current_step"] != "approval":
                raise HTTPException(409,"工单状态已变化，请刷新后重试")
            cur.execute("DELETE FROM service_ticket_candidates WHERE ticket_id=%s AND attempt=%s",(ticket["id"],ticket["attempt"]))
            progress = _step(cur, ticket, "assessment", "running")
            cur.execute("UPDATE service_tickets SET status='评估中',current_step='assessment',progress=%s,"
                        "revision=revision+1 WHERE id=%s", (progress,ticket["id"]))
            _event(cur,ticket,"重新评估",user)
            _enqueue(cur,ticket["id"])
            return _serialize(cur,_get(cur,number),user)


def _json_config(cur):
    cur.execute("SELECT config_json FROM service_workflow_config WHERE id=1")
    row = cur.fetchone()
    if not row:
        raise HTTPException(503,"流程配置未初始化")
    return _json(row["config_json"])


def _check_pve_vmid(host, vmid):
    password = secrets_box.decrypt_password(host["password_enc"])
    with pveclient._authed(host["api_addr"],host["port"],host["realm"],host["account"],password) as (client,base):
        response = client.get("/api2/json/cluster/resources",params={"type":"vm"},timeout=pveclient._METRIC_TIMEOUT)
        if response.status_code != 200:
            pveclient._fail_status(response,base)
        rows = pveclient._data(response)
        if not isinstance(rows,list):
            raise pveclient.PveError("无法读取集群虚拟机清单")
        if any(str(item.get("vmid")) == str(vmid) for item in rows):
            raise HTTPException(409,"VMID 已在 PVE 集群中使用")


def _segment_for_ip(cur, addr, lock=True):
    # 同一 CIDR 可切成多个池。与台账一样判断可分配区间和特殊 IP 增删。
    rows = segments.plan_rows(cur)
    matches = [r for r in rows if r["status"] and ipaddress.ip_network(r["cidr"]).version == addr.version
               and segments.pool_of(r).holds(int(addr))]
    if not matches:
        raise HTTPException(422, "IP 不在已启用网络的可分配范围内")
    if len(matches) != 1:
        raise HTTPException(409, "IP 命中多条网络规划，请核实地址配置")
    if not lock:
        return matches[0]
    cur.execute("SELECT * FROM network_segments WHERE id=%s AND status=1 FOR UPDATE", (matches[0]["id"],))
    segment = cur.fetchone()
    if not segment or not segments.pool_of(segment, segments.overrides_of(cur)).holds(int(addr)):
        raise HTTPException(409, "网络规划已变更，请重新核实 IP")
    return segment


@router.post("/service-tickets/{number}/review")
def review(number:str, req:ReviewIn, user:dict = Depends(current_user)):
    reason = req.reason.strip()
    if req.action != "approve" and not reason:
        raise HTTPException(422,"请填写退回或驳回原因")
    if req.action == "approve":
        if not all((req.candidate_id,req.ip,req.vmid)):
            raise HTTPException(422,"请选择调度位置并填写 IP 和 VMID")
        try:
            if "%" in req.ip:
                raise ValueError
            ip = str(ipaddress.ip_address(req.ip.strip()))
        except ValueError:
            raise HTTPException(422,"IP 地址格式无效") from None
        with session() as conn:
            with conn.cursor() as cur:
                ticket = _get(cur,number)
                if ticket.get("kind") == "recycle":
                    raise HTTPException(409, "请使用虚拟机回收工单操作")
                if not _is_approver(cur,ticket,user):
                    raise HTTPException(404,"工单不存在")
                if ticket["status"] != "待审批" or ticket["revision"] != req.revision:
                    raise HTTPException(409,"工单状态已变化，请刷新后重试")
                cur.execute("SELECT * FROM service_ticket_candidates WHERE id=%s AND ticket_id=%s AND attempt=%s",
                            (req.candidate_id,ticket["id"],ticket["attempt"]))
                candidate = cur.fetchone()
                if not candidate:
                    raise HTTPException(422,"资源候选不存在")
                _segment_for_ip(cur, ipaddress.ip_address(ip), lock=False)
                cur.execute("SELECT * FROM pve_hosts WHERE id=%s AND status<>'disabled'",(candidate["source_host_id"],))
                host = cur.fetchone()
                if not host:
                    raise HTTPException(409,"数据源不可用")
        try:
            _check_pve_vmid(host,req.vmid)
            snapshot = _collect(host)
            if not any(n.node == candidate["node_name"] and _usable(n) for n in snapshot):
                raise HTTPException(503,"节点指标暂不可用，请稍后再审批")
        except pveclient.PveError:
            raise HTTPException(503,"无法核实 PVE 资源，请稍后重试") from None
        with session() as conn:
            with conn.cursor() as cur:
                focus = nodes._focus_rows(cur)
                spec = _json(ticket["request_json"])
                cur.execute("SELECT t.id,t.source_host_id,t.vmid,t.size,h.name FROM system_templates t "
                            "JOIN pve_hosts h ON h.id=t.source_host_id WHERE t.id=%s AND t.enabled=1 AND t.os=%s AND t.size<=%s",
                            (candidate["template_id"],spec["os"],spec["disk"]))
                matching = list(cur.fetchall())
                fresh = _candidates(spec,matching,snapshot,focus)
                if not any(n.source_host_id == candidate["source_host_id"] and n.node == candidate["node_name"]
                           and p.name == candidate["storage_name"] and t["vmid"] == candidate["template_vmid"]
                           for _,n,p,t in fresh):
                    raise HTTPException(409,"所选资源已不满足申请条件，请重新评估")
    with session() as conn:
        with conn.cursor() as cur:
            ticket = _get(cur,number,lock=True)
            if ticket.get("kind") == "recycle":
                raise HTTPException(409, "请使用虚拟机回收工单操作")
            if not _is_approver(cur,ticket,user):
                raise HTTPException(404,"工单不存在")
            if ticket["status"] != "待审批" or ticket["revision"] != req.revision:
                raise HTTPException(409,"工单状态已变化，请刷新后重试")
            if req.action == "approve":
                addr = ipaddress.ip_address(ip)
                segment = _segment_for_ip(cur, addr)
                if int(addr) == segments._gateway_of(segment) or int(addr) in segments._ledger_ips(cur):
                    raise HTTPException(409,"IP 已登记或为网关地址")
                cur.execute("SELECT state FROM ip_scan_results WHERE segment_id=%s AND ip=%s "
                            "AND state IN ('occupied','conflict','zombie') LIMIT 1",(segment["id"],ip))
                if cur.fetchone():
                    raise HTTPException(409,"地址探测记录显示 IP 可能被占用，请先核实")
                cur.execute("SELECT 1 FROM system_templates WHERE source_host_id=%s AND vmid=%s",
                            (candidate["source_host_id"],req.vmid))
                if cur.fetchone():
                    raise HTTPException(409,"VMID 与系统模板冲突")
                cur.execute("SELECT 1 FROM vms WHERE source_host_id=%s AND active_vmid=%s",
                            (candidate["source_host_id"],req.vmid))
                if cur.fetchone():
                    raise HTTPException(409,"VMID 已在台账使用")
                try:
                    cur.execute("INSERT INTO service_ticket_reservations (ticket_id,source_host_id,vmid,ip) VALUES (%s,%s,%s,%s)",
                                (ticket["id"],candidate["source_host_id"],req.vmid,ip))
                except IntegrityError:
                    raise HTTPException(409,"IP 或 VMID 已被其他工单预留") from None
                decision = {"source_host_id":candidate["source_host_id"],"source_name":candidate["source_name"],
                            "node":candidate["node_name"],"storage":candidate["storage_name"],
                            "template_id":candidate["template_id"],"template_vmid":candidate["template_vmid"],
                            "segment_id":segment["id"],"network":segment["cidr"],"ip":ip,"vmid":req.vmid}
                from . import instance_workflow as instances
                decision.update(instances.network(segment,ip))
                instances.enqueue(cur,ticket,decision,host,user)
            else:
                status = "已退回" if req.action == "return" else "已驳回"
                _step(cur,ticket,"approval","failed",reason)
                cur.execute("UPDATE service_tickets SET status=%s,revision=revision+1 WHERE id=%s",(status,ticket["id"]))
                _event(cur,ticket,"退回修改" if req.action == "return" else "驳回申请",user,reason)
    return get_ticket(number,user)
