"""审批与实例创建的事务边界、模板版本和人工接续。"""
from __future__ import annotations

import ipaddress
import secrets
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pymysql.err import IntegrityError

from . import instance_pve as pve, oplog, pveclient, secrets_box, service_tickets as tickets
from .config import settings
from .db import session
from .deps import current_user
from .notification_inbox import _is_system_group_member

router = APIRouter(tags=["实例创建"])
STAGES = (
    ("check", "创建前检查"), ("clone", "完整克隆"), ("compute", "配置 CPU 与内存"),
    ("resize", "扩容系统盘"), ("data", "创建数据盘"), ("cloud", "配置 Cloud-Init"),
    ("start", "启动虚拟机"), ("sync", "同步台账"), ("wait", "等待启动"),
    ("verify", "SSH 验证与交付"),
)
LABEL = dict(STAGES)
ORDER = list(LABEL)


class Template(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    system_disk: str = Field(pattern=r"^scsi([0-9]|[12][0-9]|30)$")
    data_disk: str = Field(pattern=r"^scsi([0-9]|[12][0-9]|30)$")
    disk_format: Literal["qcow2", "raw"]
    ssd: bool
    discard: bool
    iothread: bool
    dns: str
    confirm_minutes: int = Field(ge=1, le=1440)

    @field_validator("dns")
    @classmethod
    def valid_dns(cls, value):
        try:
            if "%" not in value:
                return str(ipaddress.ip_address(value.strip()))
        except ValueError:
            pass
        raise ValueError("DNS 必须是有效的 IP 地址")

    @model_validator(mode="after")
    def distinct(self):
        if self.system_disk == self.data_disk:
            raise ValueError("系统盘和数据盘不能使用相同接口")
        return self


def latest(cur):
    cur.execute("SELECT revision,system_disk,data_disk,disk_format,ssd,discard,iothread,dns,confirm_minutes "
                "FROM service_instance_templates ORDER BY revision DESC LIMIT 1")
    return Template.model_validate(cur.fetchone())


@router.get("/service-workflows/instance-template")
def get_template(user: dict = Depends(current_user)):
    with session() as conn, conn.cursor() as cur:
        return latest(cur)


@router.put("/service-workflows/instance-template")
def save_template(req: Template, user: dict = Depends(current_user)):
    with session() as conn, conn.cursor() as cur:
        old = latest(cur)
        if old.revision != req.revision:
            raise HTTPException(409, "已有新版本，请重新打开模板")
        if old == req:
            return old
        new = req.model_copy(update={"revision":old.revision + 1})
        try:
            cur.execute("INSERT INTO service_instance_templates "
                        "(revision,system_disk,data_disk,disk_format,ssd,discard,iothread,dns,confirm_minutes,created_by) "
                        "VALUES (%(revision)s,%(system_disk)s,%(data_disk)s,%(disk_format)s,%(ssd)s,%(discard)s,"
                        "%(iothread)s,%(dns)s,%(confirm_minutes)s,%(actor)s)",
                        {**new.model_dump(), "actor":user["username"]})
        except IntegrityError:
            raise HTTPException(409, "已有新版本，请重新打开模板") from None
        oplog.insert(cur, event_type="platform_op", object_type="setting", action="update",
                     field="实例创建模板", old=str(old.revision), new=str(new.revision), user=user)
        return new


def builtin(cur, user):
    if user["username"] != settings.admin_user:
        return False
    cur.execute("SELECT 1 FROM users WHERE id=%s AND pinned=1 AND status=1 AND role='admin' AND username=%s",
                (user["id"], settings.admin_user))
    return bool(cur.fetchone())


def network(segment, ip):
    try:
        net = ipaddress.ip_network(segment["cidr"])
        gateway = ipaddress.ip_address((segment["gateway"] or "").strip())
        if gateway not in net or ipaddress.ip_address(ip) not in net or str(gateway) == ip:
            raise ValueError
        if net.version == 4 and net.prefixlen < 31 and gateway in (net.network_address, net.broadcast_address):
            raise ValueError
    except ValueError:
        raise HTTPException(422, "请先为此 IP 所属网络配置有效网关") from None
    return {"network":str(net), "segment_id":segment["id"], "gateway":str(gateway)}


def insert_steps(cur, tid, generation, manual):
    cur.executemany("INSERT INTO service_instance_steps (ticket_id,generation,step_no,step_key,label,state) "
                    "VALUES (%s,%s,%s,%s,%s,%s)",
                    [(tid, generation, i, key, label, "pending")
                     for i,(key,label) in enumerate(STAGES, 1) if not manual or key in ("sync","wait","verify")])


def enqueue(cur, ticket, decision, host, user):
    rule = latest(cur)
    workflow = tickets._json(ticket["workflow_json"])
    automatic = workflow["workflow"]["automatic"]
    snapshot = {"template":rule.model_dump(), "decision":decision, "wait_minutes":workflow["timeout"],
                "api_addr":host["api_addr"], "port":host["port"], "automatic":automatic}
    cipher = secrets_box.encrypt_password(secrets.token_urlsafe(24))
    cur.execute("INSERT INTO service_instance_runs "
                "(ticket_id,template_revision,state,step_key,due_at,password_enc,approved_json) "
                "VALUES (%s,%s,%s,'check',IF(%s,NOW(6),NULL),%s,%s)",
                (ticket["id"],rule.revision,"active" if automatic else "manual",automatic,cipher,tickets._dump(snapshot)))
    insert_steps(cur, ticket["id"], 1, False)
    progress = tickets._step(cur, ticket, "approval", "done")
    tickets._step(cur, ticket, "create", "running" if automatic else "manual",
                  "等待执行创建前检查" if automatic else "流程配置为人工执行")
    cur.execute("UPDATE service_tickets SET status=%s,current_step='create',progress=%s,"
                "decision_json=%s,revision=revision+1 WHERE id=%s",
                ("执行中" if automatic else "待处理", progress, tickets._dump(decision),ticket["id"]))
    tickets._event(cur,ticket,"审批通过",user,
                   "已确认资源，等待后台创建" if automatic else "已确认资源，请人工创建虚拟机", decision)


def details(cur, ticket, user, approver):
    if not ticket["decision_json"]:
        return {}
    cur.execute("SELECT template_revision,generation,state,step_key,vm_id,verify_after,delivered_at "
                "FROM service_instance_runs WHERE ticket_id=%s", (ticket["id"],))
    run = cur.fetchone()
    if not run:
        return {}
    cur.execute("SELECT generation,step_key,label,state,upid,detail,started_at,finished_at "
                "FROM service_instance_steps WHERE ticket_id=%s ORDER BY generation,step_no", (ticket["id"],))
    run["steps"] = list(cur.fetchall())
    manual = run["state"] == "manual" and (approver or builtin(cur,user))
    reveal = run["state"] == "delivered" and run["vm_id"] is not None and (ticket["applicant_id"] == user["id"]
                                              or _is_system_group_member(cur,user["id"]))
    if manual:
        run["needs_password"] = run["generation"] == 1 and not any(
            s["step_key"] == "cloud" and s["state"] == "done" for s in run["steps"])
    return {"execution":run, "can_continue":manual, "can_reveal":reveal}


class Manual(BaseModel):
    revision: int
    source_host_id: int = Field(gt=0)
    node: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,63}$")
    storage: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}$")
    vmid: int = Field(ge=100,le=999999999)
    ip: str = Field(max_length=45)
    note: str = Field(default="",max_length=500)
    password: SecretStr | None = Field(default=None,min_length=1,max_length=256)


def _manual_run(cur, number, user, req):
    ticket = tickets._get(cur,number,lock=True)
    if not (builtin(cur,user) or tickets._is_approver(cur,ticket,user)):
        raise HTTPException(404,"工单不存在")
    cur.execute("SELECT * FROM service_instance_runs WHERE ticket_id=%s FOR UPDATE",(ticket["id"],))
    run = cur.fetchone()
    if not run or run["state"] != "manual" or ticket["status"] != "待处理" or ticket["revision"] != req.revision:
        raise HTTPException(409,"工单状态已更新，请刷新后重试")
    cur.execute("SELECT * FROM pve_hosts WHERE id=%s AND status<>'disabled' FOR SHARE",(req.source_host_id,))
    host = cur.fetchone()
    if not host:
        raise HTTPException(409,"数据源不可用")
    return ticket,run,host


def free_ip(cur, d, vm_id=None):
    cur.execute("SELECT id FROM vms WHERE ip=%s AND asset_status<>'recycled' AND id<>%s LIMIT 1",
                (d["ip"],vm_id or 0))
    if cur.fetchone():
        raise HTTPException(409,"IP 已在其他资产使用")
    cur.execute("SELECT v.id FROM vm_ips i JOIN vms v ON v.id=i.vm_id WHERE i.ip=%s "
                "AND v.asset_status<>'recycled' AND v.id<>%s LIMIT 1",(d["ip"],vm_id or 0))
    if cur.fetchone():
        raise HTTPException(409,"IP 已在其他资产使用")


@router.post("/service-tickets/{number}/manual-complete")
def manual_complete(number:str, req:Manual, user:dict=Depends(current_user)):
    try:
        ip = str(ipaddress.ip_address(req.ip.strip()))
        if "%" in ip:
            raise ValueError
    except ValueError:
        raise HTTPException(422,"请输入有效 IP") from None
    with session() as conn, conn.cursor() as cur:
        ticket,run,host = _manual_run(cur,number,user,req)
        d = tickets._json(ticket["decision_json"])
        previous = d.copy()
        if (host["id"],req.node,req.vmid,ip) != (d["source_host_id"],d["node"],d["vmid"],d["ip"]):
            raise HTTPException(409,"人工接续仅适用于本工单已预留的实例和 IP")
        snapshot = tickets._json(run["approved_json"])
        if (host["api_addr"],host["port"]) != (snapshot["api_addr"],snapshot["port"]):
            raise HTTPException(409,"数据源连接地址已变化，请先核实")
        if not req.password:
            cur.execute("SELECT 1 FROM service_instance_steps WHERE ticket_id=%s AND step_key='cloud' AND state='done'",
                        (ticket["id"],))
            if not cur.fetchone() and run["generation"] == 1:
                raise HTTPException(422,"尚未确认 Cloud-Init 成功，请填写人工设置的 root 密码")
        d.update(source_host_id=host["id"],source_name=host["name"],node=req.node,storage=req.storage,vmid=req.vmid,ip=ip)
        if any(d[k]!=v for k,v in network(tickets._segment_for_ip(cur,ipaddress.ip_address(ip)),ip).items()):
            raise HTTPException(409,"网络规划与审批记录不符")
        rule = snapshot["template"]
        job = dict(run, ticket=ticket,host=host, decision=d, spec=tickets._json(ticket["request_json"]), rule=rule)
        cur.execute("SELECT upid FROM service_instance_steps WHERE ticket_id=%s AND generation=%s AND step_key=%s",
                    (ticket["id"],run["generation"],run["step_key"]))
        last = cur.fetchone()
    try:
        with pve.connect(job) as (client,_):
            if last and last["upid"] and run["unknown_since"]:
                try:
                    if not pve.poll(client,last["upid"]):
                        raise HTTPException(409,"原 PVE 任务仍在运行，请等待结束")
                except pve.Failed:
                    pass
            cfg = pve.config(client,job,manual=True)
            pve.running_vm(client,job,cfg)
    except (pve.Failed,pve.Uncertain) as e:
        raise HTTPException(409,str(e)) from None
    except pveclient.PveError:
        raise HTTPException(503,"暂时无法核实 PVE 上的实例或原任务") from None
    with session() as conn, conn.cursor() as cur:
        ticket,run,current = _manual_run(cur,number,user,req)
        if (current["api_addr"],current["port"]) != (host["api_addr"],host["port"]):
            raise HTTPException(409,"数据源配置已变化")
        if any(d[k]!=v for k,v in network(tickets._segment_for_ip(cur,ipaddress.ip_address(ip)),ip).items()):
            raise HTTPException(409,"网关已变化，请重试")
        cur.execute("SELECT * FROM vms WHERE source_host_id=%s AND active_vmid=%s FOR UPDATE",(host["id"],req.vmid))
        vm = cur.fetchone()
        if vm and (vm["node"] != req.node or (vm["id"] != run["vm_id"] and
                   (vm["owner_user_id"] or vm["asset_status"] != "pending" or vm["ip"]))):
            raise HTTPException(409,"目标已被其他资产登记")
        free_ip(cur,d,vm["id"] if vm else None)
        cur.execute("SELECT 1 FROM service_ticket_reservations WHERE ticket_id=%s AND source_host_id=%s "
                    "AND vmid=%s AND ip=%s FOR UPDATE",(ticket["id"],host["id"],req.vmid,ip))
        if not cur.fetchone():
            raise HTTPException(409,"本工单资源预留已失效")
        cipher = run["password_enc"]
        if req.password:
            if req.password.get_secret_value() in req.note:
                raise HTTPException(422,"处理说明中不能包含密码")
            cipher = secrets_box.encrypt_password(req.password.get_secret_value())
        generation = run["generation"]+1
        minutes = tickets._json(run["approved_json"])["wait_minutes"]
        cur.execute("UPDATE service_instance_runs SET generation=%s,state='active',step_key='sync',"
                    "due_at=NOW(6),unknown_since=NULL,started_vm_at=NOW(6),verify_after=NOW(6)+INTERVAL %s MINUTE,"
                    "instance_uuid=%s,password_enc=%s WHERE ticket_id=%s",
                    (generation,minutes,pve.identity(cfg),cipher,ticket["id"]))
        insert_steps(cur,ticket["id"],generation,True)
        cur.execute("UPDATE service_instance_steps SET state='manual',finished_at=NOW(6),detail='已由人工接管' "
                    "WHERE ticket_id=%s AND generation=%s AND state='pending'",(ticket["id"],run["generation"]))
        if ticket["current_step"] == "create":
            tickets._step(cur,ticket,"create","done","人工处理完成")
        tickets._step(cur,ticket,"verify","pending")
        progress = tickets._step(cur,ticket,"sync","running","等待同步台账")
        cur.execute("UPDATE service_tickets SET decision_json=%s,status='执行中',current_step='sync',"
                    "progress=%s,revision=revision+1 WHERE id=%s",(tickets._dump(d),progress,ticket["id"]))
        tickets._event(cur,ticket,"人工处理完成",user,req.note.strip() or "已确认实际资源，继续同步与验证",
                       {"step":run["step_key"],"previous":previous,"actual":d,"password_updated":bool(req.password)})
    return tickets.get_ticket(number,user)

@router.post("/service-tickets/{number}/credential")
def reveal(number:str, response:Response, user:dict=Depends(current_user)):
    from .credentials import _log_access
    with session() as conn, conn.cursor() as cur:
        ticket = tickets._get(cur,number)
        if ticket["applicant_id"] != user["id"] and not _is_system_group_member(cur,user["id"]):
            raise HTTPException(404,"工单不存在")
        cur.execute("SELECT v.*,c.password_enc,c.root_user FROM service_instance_runs r "
                    "JOIN vms v ON v.id=r.vm_id JOIN vm_credentials c ON c.vm_id=v.id "
                    "WHERE r.ticket_id=%s AND r.state='delivered' AND v.superseded_at IS NULL "
                    "AND v.asset_status<>'recycled'",(ticket["id"],))
        vm = cur.fetchone()
        if not vm or not vm["password_enc"]:
            raise HTTPException(409,"实例尚未交付或凭据已失效")
        _log_access(cur,vm,"已登记","已复制到剪贴板","copy",user)
        response.headers["Cache-Control"] = "no-store"
        return {"password":secrets_box.decrypt_password(vm["password_enc"])}
