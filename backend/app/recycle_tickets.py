"""主动回收的申请、单人审批、撤回与人工复核。PVE 操作只在持久化队列执行。"""
from __future__ import annotations

import secrets
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from pymysql.err import IntegrityError

from . import service_tickets as tickets, vm_archive
from .config import settings
from .db import session
from .deps import current_user
from .instance_workflow import builtin
from .service_workflows import ConfigData

router = APIRouter(prefix="/recycle-tickets", tags=["回收工单"])
STEPS = {"submit":"提交申请", "approval":"审批确认", "target":"核对目标",
         "shutdown":"关闭虚拟机", "destroy":"销毁虚拟机", "verify":"核验销毁结果", "archive":"释放地址与归档"}
NOTICE = "回收操作会销毁虚拟机及其磁盘数据，操作不可逆。请在申请前备份重要数据。"


class Apply(BaseModel):
    vm_id: int = Field(gt=0)
    reason: str = Field(min_length=1, max_length=200)
    confirmed: Literal[True]
    workflow_revision: int = Field(ge=0)
    request_key: str = Field(min_length=16,max_length=64,pattern=r"^[a-zA-Z0-9-]+$")


class Action(BaseModel):
    revision: int = Field(gt=0)
    action: Literal["approve","return","reject","withdraw","resubmit","confirm"]
    reason: str = Field(default="",max_length=500)
    confirmed: bool = False


def _workflow(cur, revision=None):
    cur.execute("SELECT config_json,revision FROM service_workflow_config WHERE id=1 FOR SHARE")
    row = cur.fetchone()
    if not row or (revision is not None and row["revision"] != revision):
        raise HTTPException(409, "流程已调整，请刷新后重试")
    cfg = ConfigData.model_validate(tickets._json(row["config_json"]))
    flow = next((f for f in cfg.workflows if f.id=="recycle" and f.kind=="recycle"),None)
    if not flow or flow.status != "enabled":
        raise HTTPException(409,"虚拟机回收流程尚未启用")
    if flow.approval == "none":
        return flow, "none", 0, row["revision"]
    if flow.approval != "single" or not flow.approver_ref:
        raise HTTPException(409,"请配置单人审批对象或选择无需审批")
    kind, ident = flow.approver_ref.split(":")
    if kind=="team":
        cur.execute("SELECT 1 FROM teams g JOIN users u ON u.team_id=g.id AND u.status=1 "
                    "WHERE g.status=1 AND g.id=%s LIMIT 1", (int(ident),))
    else:
        cur.execute("SELECT 1 FROM users WHERE status=1 AND pinned=1 AND role='admin' AND username=%s AND id=%s",
                    (settings.admin_user,int(ident)))
    if not cur.fetchone():
        raise HTTPException(409,"回收审批对象不可用或团队没有启用成员")
    return flow,kind,int(ident),row["revision"]


@router.get("/targets")
def targets(user:dict=Depends(current_user)):
    with session() as conn, conn.cursor() as cur:
        admin = builtin(cur,user)
        cur.execute("SELECT v.id,v.name,v.node,v.vmid,v.ip,v.source_host_id,h.name AS source_name,"
                    "COALESCE(NULLIF(u.display_name,''),u.username) AS owner_name, v.asset_status,"
                    "v.cpu,v.memory_mb,v.disk_gb,v.expiry_date,t.ticket_no "
                    "FROM vms v JOIN pve_hosts h ON h.id=v.source_host_id AND h.status<>'disabled' "
                    "LEFT JOIN users u ON u.id=v.owner_user_id "
                    "LEFT JOIN service_recycle_runs r ON r.active_vm_id=v.id "
                    "LEFT JOIN service_tickets t ON t.id=r.ticket_id "
                    "WHERE v.record_source='sync' AND v.asset_status='stopped' AND v.superseded_at IS NULL "
                    "AND (%s OR v.owner_user_id=%s) ORDER BY v.name,v.id",(admin,user["id"]))
        return list(cur.fetchall())


def _snapshot(cur,vm_id,user,reason):
    cur.execute("SELECT v.*,h.name AS source_name,h.api_addr,h.port,h.status AS host_status,"
                "COALESCE(NULLIF(u.display_name,''),u.username) AS owner_name,"
                "r.instance_uuid,r.state AS create_state FROM vms v "
                "LEFT JOIN pve_hosts h ON h.id=v.source_host_id LEFT JOIN users u ON u.id=v.owner_user_id "
                "LEFT JOIN service_instance_runs r ON r.vm_id=v.id WHERE v.id=%s FOR UPDATE",(vm_id,))
    vm = cur.fetchone()
    if not vm or (vm["owner_user_id"] != user["id"] and not builtin(cur,user)):
        raise HTTPException(403,"仅资产负责人或内置系统管理员可以申请回收")
    if vm["asset_status"]!="stopped" or vm["superseded_at"] or vm["create_state"] not in (None,"delivered"):
        raise HTTPException(409,"请选择已停用且未被替代的虚拟机")
    if vm["record_source"]!="sync" or not vm["source_host_id"] or vm["host_status"] in (None,"disabled"):
        raise HTTPException(409,"该资产没有可用的 PVE 数据源")
    cur.execute("SELECT 1 FROM recycle_items WHERE vm_id=%s AND dispose_state='pending' FOR UPDATE",(vm_id,))
    if cur.fetchone():
        raise HTTPException(409,"请先在回收清单处理或取消已有人工申请")
    snapshot = {k:vm[k] for k in ("name","ip","vmid","source_host_id","source_name","node","owner_name",
                                  "cpu","memory_mb","disk_gb","expiry_date","mac","created_at_pve","instance_uuid")}
    return dict(snapshot,vm_id=vm_id,owner_id=vm["owner_user_id"],reason=reason,
                endpoint=[vm["api_addr"],vm["port"]],notice=NOTICE)


def _start(cur,t,spec,flow):
    review = flow.approval=="single"
    key = "approval" if review else "target"
    for n,(step,label) in enumerate(STEPS.items(),1):
        if step=="approval" and not review:
            continue
        state = "done" if step=="submit" else "running" if step==key else "pending"
        cur.execute("INSERT INTO service_ticket_steps (ticket_id,attempt,step_key,step_order,label,status,"
                    "started_at,finished_at) VALUES (%s,%s,%s,%s,%s,%s,IF(%s='pending',NULL,NOW(6)),"
                    "IF(%s='done',NOW(6),NULL))",(t["id"],t["attempt"],step,n,label,state,state,state))
    params = ("review" if review else "active",key,review,spec["instance_uuid"])
    if t["attempt"]==1:
        cur.execute("INSERT INTO service_recycle_runs(ticket_id,vm_id,source_host_id,vmid,owner_user_id,state,step_key,due_at,instance_uuid) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,IF(%s,NULL,NOW(6)),%s)",
                    (t["id"],spec["vm_id"],spec["source_host_id"],spec["vmid"],spec["owner_id"],*params))
    else:
        cur.execute("UPDATE service_recycle_runs SET state=%s,step_key=%s,due_at=IF(%s,NULL,NOW(6)),instance_uuid=%s "
                    "WHERE ticket_id=%s AND state='returned'", (*params,t["id"]))
    if cur.rowcount!=1:
        raise HTTPException(409,"回收状态已变化")


def _public(spec):
    return {k:v for k,v in spec.items() if k not in ("endpoint","instance_uuid")}


@router.post("",status_code=201)
def apply(req:Apply,user:dict=Depends(current_user)):
    reason = req.reason.strip()
    if not reason:
        raise HTTPException(422,"请填写回收原因")
    with session() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM service_tickets WHERE applicant_username=%s AND request_key=%s",
                    (user["username"],req.request_key))
        old = cur.fetchone()
        if old:
            spec = tickets._json(old["request_json"])
            if old["applicant_id"]==user["id"] and old["kind"]=="recycle" and spec["vm_id"]==req.vm_id and spec["reason"]==reason:
                return {"id":old["ticket_no"]}
            raise HTTPException(409,"重复提交的申请内容不一致")
        flow,kind,approver,revision = _workflow(cur,req.workflow_revision)
        spec = _snapshot(cur,req.vm_id,user,reason)
        vm_archive.assert_idle(cur,req.vm_id)
        number = "RC-"+secrets.token_hex(12).upper()
        review = kind!="none"
        try:
            cur.execute("INSERT INTO service_tickets (kind,ticket_no,request_key,applicant_id,applicant_username,"
                        "applicant_name,status,request_json,workflow_json,approver_kind,approver_id,current_step,progress) "
                        "VALUES ('recycle',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (number,req.request_key,user["id"],user["username"],user.get("display_name") or user["username"],
                         "待审批" if review else "执行中",tickets._dump(spec),
                         tickets._dump(dict(workflow=flow.model_dump(),revision=revision)),kind,approver,
                         "approval" if review else "target",round(100/(len(STEPS) if review else len(STEPS)-1))))
            t = {"id":cur.lastrowid,"attempt":1}
            _start(cur,t,spec,flow)
        except IntegrityError:
            raise HTTPException(409,"该资产已有回收申请，请刷新工单列表") from None
        tickets._event(cur,t,"提交回收申请",user,"已确认不可逆销毁。"+reason,_public(spec))
        return {"id":number}


def serialize(cur,t,user,detail,approver,admin):
    spec = _public(tickets._json(t["request_json"]))
    flow = tickets._json(t["workflow_json"])["workflow"]
    mine = t["applicant_id"]==user["id"]
    manual = t["status"]=="待处理" and (approver or admin or builtin(cur,user))
    result = dict(kind="recycle",id=t["ticket_no"],status=t["status"],revision=t["revision"],mine=mine,
                  can_review=approver and t["status"]=="待审批",can_assess=False,can_continue=manual,
                  can_withdraw=mine and flow["approval"]=="single" and t["status"] in ("待审批","已退回"),
                  owner=t["applicant_name"],spec={"name":spec["name"]},recycle=spec,
                  approval=flow["approval"],approvers=flow["approvers"],shutdown_minutes=flow.get("shutdown_minutes",1),
                  progress=t["progress"],current_step=t["current_step"],decision=None,created_at=t["created_at"],
                  steps=[],events=[],candidates=[])
    if detail:
        cur.execute("SELECT label,step_key,status,detail FROM service_ticket_steps WHERE ticket_id=%s AND attempt=%s "
                    "ORDER BY step_order",(t["id"],t["attempt"]))
        result["steps"]=list(cur.fetchall())
        cur.execute("SELECT event_type,actor_name,detail,created_at FROM service_ticket_events WHERE ticket_id=%s ORDER BY id",
                    (t["id"],))
        result["events"]=list(cur.fetchall())
        cur.execute("SELECT actual_node,failure_step FROM service_recycle_runs WHERE ticket_id=%s",(t["id"],))
        result.update(cur.fetchone())
    return result


def change(cur,t,status,key):
    cur.execute("SELECT COUNT(*) AS n,SUM(status='done') AS completed FROM service_ticket_steps "
                "WHERE ticket_id=%s AND attempt=%s",(t["id"],t["attempt"]))
    counts = cur.fetchone()
    progress = round(100*int(counts["completed"])/counts["n"])
    cur.execute("UPDATE service_tickets SET status=%s,current_step=%s,progress=%s,revision=revision+1 WHERE id=%s",
                (status,key,progress,t["id"]))


@router.post("/{number}/actions")
def act(number:str,req:Action,user:dict=Depends(current_user)):
    action,note = req.action,req.reason.strip()
    with session() as conn, conn.cursor() as cur:
        t = tickets._get(cur,number,lock=True)
        if t["kind"]!="recycle" or not tickets._visible(cur,t,user):
            raise HTTPException(404,"工单不存在")
        if req.revision!=t["revision"]:
            raise HTTPException(409,"工单状态已变化，请刷新后重试")
        cur.execute("SELECT * FROM service_recycle_runs WHERE ticket_id=%s FOR UPDATE",(t["id"],))
        run = cur.fetchone()
        if action in ("return","reject","confirm","resubmit") and not note:
            raise HTTPException(422,"请填写原因或处理说明")
        if action=="confirm":
            if t["status"]!="待处理" or run["state"]!="manual" or not (builtin(cur,user) or tickets._is_approver(cur,t,user)):
                raise HTTPException(403,"当前不能确认处理")
            # 人工处理后仅做只读复核，禁止重新关机、销毁。
            cur.execute("UPDATE service_recycle_runs SET state='active',step_key='verify',phase='ready',upid=NULL,"
                        "due_at=NOW(6),unknown_since=NULL WHERE ticket_id=%s",(t["id"],))
            tickets._step(cur,t,"archive","pending")
            tickets._step(cur,t,"verify","running","人工已处理，正在复核 PVE")
            tickets._event(cur,t,"人工处理完成",user,note,{"failure_step":run["failure_step"]})
            change(cur,t,"执行中","verify")
        elif action in ("withdraw","resubmit"):
            if t["applicant_id"]!=user["id"] or t["approver_kind"]=="none" or run["state"] not in ("review","returned"):
                raise HTTPException(409,"该工单已无法撤回或修改")
            if action=="withdraw":
                cur.execute("UPDATE service_recycle_runs SET state='cancelled' WHERE ticket_id=%s",(t["id"],))
                tickets._step(cur,t,"approval","failed","申请人已撤回")
                tickets._event(cur,t,"撤回申请",user,note)
                change(cur,t,"已撤回","approval")
            else:
                if run["state"]!="returned" or not req.confirmed or len(note)>200:
                    raise HTTPException(422,"仅退回的工单可以修改，请确认销毁并填写 200 字以内的原因")
                flow,kind,approver,revision = _workflow(cur)
                if kind=="none":
                    raise HTTPException(409,"审批方式已改为无需审批，请撤回后重新申请")
                spec = _snapshot(cur,run["vm_id"],user,note)
                old = tickets._json(t["request_json"])
                if any(spec[k]!=old[k] for k in ("source_host_id","vmid","endpoint","instance_uuid","mac","owner_id")):
                    raise HTTPException(409,"目标身份已变化，请撤回后重新核实")
                t["attempt"]+=1
                cur.execute("UPDATE service_tickets SET attempt=%s,request_json=%s,approver_kind=%s,approver_id=%s,"
                            "workflow_json=%s WHERE id=%s",(t["attempt"],tickets._dump(spec),kind,approver,
                            tickets._dump({"workflow":flow.model_dump(),"revision":revision}),t["id"]))
                _start(cur,t,spec,flow)
                tickets._event(cur,t,"修改后重新提交",user,note,_public(spec))
                change(cur,t,"待审批","approval")
        else:
            if run["state"]!="review" or t["status"]!="待审批" or not tickets._is_approver(cur,t,user):
                raise HTTPException(403,"当前不能审批此工单")
            if action=="approve":
                if not req.confirmed:
                    raise HTTPException(422,"请确认销毁目标")
                cur.execute("UPDATE service_recycle_runs SET state='active',reviewer_id=%s,step_key='target',"
                            "due_at=NOW(6) WHERE ticket_id=%s",(user["id"],t["id"]))
                tickets._step(cur,t,"approval","done",note or "审批通过")
                tickets._step(cur,t,"target","running")
                tickets._event(cur,t,"审批通过",user,note)
                change(cur,t,"执行中","target")
            else:
                returned = action=="return"
                cur.execute("UPDATE service_recycle_runs SET state=%s WHERE ticket_id=%s",
                            ("returned" if returned else "cancelled",t["id"]))
                tickets._step(cur,t,"approval","failed",note)
                tickets._event(cur,t,"退回修改" if returned else "驳回申请",user,note)
                change(cur,t,"已退回" if returned else "已驳回","approval")
        return serialize(cur,tickets._get(cur,number),user,True,tickets._is_approver(cur,t,user),False)
