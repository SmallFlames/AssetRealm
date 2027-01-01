"""持久化回收执行器。外部写入前提交意图，断线后只读核对，不重放销毁。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from urllib.parse import quote

from . import instance_pve as pve, ledger, pveclient, recycle_tickets as flow, service_tickets as tickets, vm_archive
from .db import session
from .logger import get_logger

log = get_logger("recycle_worker")


class LostClaim(Exception):
    pass


def claim():
    with session() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM service_recycle_runs WHERE state='active' AND due_at<=NOW(6) "
                    "ORDER BY due_at,ticket_id LIMIT 1 FOR UPDATE SKIP LOCKED")
        j = cur.fetchone()
        if not j:
            return None
        tid = j["ticket_id"]
        j["claim_seq"] += 1
        cur.execute("UPDATE service_recycle_runs SET claim_seq=%s,due_at=NOW(6)+INTERVAL 3 MINUTE WHERE ticket_id=%s",
                    (j["claim_seq"],tid))
        cur.execute("SELECT * FROM service_tickets WHERE id=%s AND kind='recycle'",(tid,))
        t = j["ticket"] = cur.fetchone()
        j["spec"] = tickets._json(t["request_json"])
        j["rule"] = tickets._json(t["workflow_json"])["workflow"]
        cur.execute("SELECT * FROM pve_hosts WHERE id=%s AND status<>'disabled'",(j["source_host_id"],))
        j["host"] = cur.fetchone()
        return j


@contextmanager
def owned(j):
    tid = j["ticket_id"]
    with session() as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM service_tickets WHERE id=%s AND status='执行中' FOR UPDATE",(tid,))
        if not cur.fetchone():
            raise LostClaim
        cur.execute("SELECT ticket_id FROM service_recycle_runs WHERE ticket_id=%s AND state='active' "
                    "AND claim_seq=%s AND step_key=%s FOR UPDATE",(tid,j["claim_seq"],j["step_key"]))
        if not cur.fetchone():
            raise LostClaim
        yield cur


def pause(j,reason,temporary=False):
    tid,t,key = j["ticket_id"],j["ticket"],j["step_key"]
    with owned(j) as cur:
        if temporary:
            cur.execute("SELECT TIMESTAMPDIFF(SECOND,unknown_since,NOW(6)) AS elapsed "
                        "FROM service_recycle_runs WHERE ticket_id=%s",(tid,))
            if (cur.fetchone()["elapsed"] or 0)<300:
                cur.execute("UPDATE service_recycle_runs SET unknown_since=COALESCE(unknown_since,NOW(6)),"
                            "due_at=NOW(6)+INTERVAL 15 SECOND WHERE ticket_id=%s",(tid,))
                tickets._step(cur,t,key,"running",reason+"，系统将自动复核")
                return
        cur.execute("UPDATE service_recycle_runs SET state='manual',due_at=NULL,failure_step=%s WHERE ticket_id=%s",
                    (key,tid))
        tickets._step(cur,t,key,"failed",reason)
        tickets._event(cur,t,"转人工处理",detail=flow.STEPS[key]+" · "+reason)
        flow.change(cur,t,"待处理",key)


def locate(client,j):
    rows = pve.read(client,"/cluster/resources",type="vm")
    if not isinstance(rows,list) or any(not isinstance(r,dict) or not r.get("vmid") for r in rows):
        raise pve.Uncertain("集群虚拟机清单不完整")
    found = [r for r in rows if str(r["vmid"])==str(j["vmid"])]
    if not found:
        return None
    row = found[0]
    if len(found)!=1 or row.get("type")!="qemu" or row.get("template") or not row.get("node"):
        raise pve.Failed("目标编号对应模板、容器或多个对象，已停止操作")
    return row["node"]


def verify_absent(client,j):
    if locate(client,j) is not None:
        if j["failure_step"]:
            raise pve.Failed("集群中仍有相同 VMID，请核实后再确认")
        raise pve.Uncertain("正在等待集群更新销毁结果")
    # /cluster/resources 会按当前账户权限过滤，另用集群范围的 VMID 可用性确认。
    response = client.get("/api2/json/cluster/nextid",params={"vmid":j["vmid"]},timeout=pveclient._METRIC_TIMEOUT)
    if response.status_code!=200 or str(pveclient._data(response))!=str(j["vmid"]):
        raise pve.Uncertain("暂时无法确认集群已释放该 VMID")


def inspect(client,j):
    spec = j["spec"]
    node = locate(client,j)
    if not node:
        raise pve.Failed("执行前未找到原虚拟机，请核实是否已在平台外处置")
    base = f"/nodes/{quote(node,safe='')}/qemu/{j['vmid']}"
    cfg = pve.read(client,base+"/config")
    if cfg.get("template") or cfg.get("protection"):
        raise pve.Failed("目标为模板或已启用保护，禁止自动销毁")
    if cfg.get("lock"):
        raise pve.Uncertain("目标正在执行其他 PVE 操作")
    identity = pve.identity(cfg)
    mac = pveclient._primary_mac(cfg)
    created = pveclient._creation_time(cfg)
    if (not identity or cfg.get("name")!=spec["name"]
            or (j["instance_uuid"] and identity!=j["instance_uuid"])
            or (spec["mac"] and mac!=spec["mac"].upper())
            or (spec["created_at_pve"] and str(created)!=spec["created_at_pve"])
            or not (j["instance_uuid"] or spec["mac"] or spec["created_at_pve"])):
        raise pve.Failed("实例身份与申请不符或证据不足，已停止操作")
    status = pve.read(client,base+"/status/current").get("status")
    if status not in ("stopped","running"):
        raise pve.Uncertain("虚拟机电源状态尚未确定")
    return node,base,identity,status


def _locked_target(cur,j):
    spec = j["spec"]
    cur.execute("SELECT * FROM vms WHERE id=%s FOR UPDATE",(j["vm_id"],))
    vm = cur.fetchone()
    if (not vm or vm["asset_status"]!="stopped" or vm["superseded_at"]
            or vm["owner_user_id"]!=spec["owner_id"] or vm["source_host_id"]!=j["source_host_id"]
            or vm["vmid"]!=j["vmid"] or vm["name"]!=spec["name"] or vm["ip"]!=spec["ip"]
            or (spec["mac"] and vm["mac"]!=spec["mac"])):
        raise pve.Failed("台账资产身份、状态或归属已变化，需人工核实")
    return vm


def advance(j,next_key,detail,node=None,identity=None):
    t,key = j["ticket"],j["step_key"]
    with owned(j) as cur:
        if key=="target":
            _locked_target(cur,j)
        cur.execute("UPDATE service_recycle_runs SET step_key=%s,phase='ready',upid=NULL,unknown_since=NULL,"
                    "due_at=NOW(6),actual_node=COALESCE(%s,actual_node),instance_uuid=COALESCE(%s,instance_uuid) "
                    "WHERE ticket_id=%s",(next_key,node,identity,j["ticket_id"]))
        tickets._step(cur,t,key,"done",detail)
        tickets._event(cur,t,flow.STEPS[key],detail=detail)
        tickets._step(cur,t,next_key,"running")
        flow.change(cur,t,"执行中",next_key)


def submit(client,j,node,base):
    tid,key,t = j["ticket_id"],j["step_key"],j["ticket"]
    shutdown = key=="shutdown"
    seconds = j["rule"]["shutdown_minutes"]*60
    with owned(j) as cur:
        _locked_target(cur,j)
        cur.execute("UPDATE service_recycle_runs SET phase='submitting',actual_node=%s,"
                    "shutdown_deadline=IF(%s,NOW(6)+INTERVAL %s SECOND,shutdown_deadline) WHERE ticket_id=%s",
                    (node,shutdown,seconds,tid))
        message = f"{node} · VMID {j['vmid']} · " + (f"正常关机，{seconds} 秒后强制关机" if shutdown else "销毁并清理关联配置")
        tickets._event(cur,t,"发起"+flow.STEPS[key],detail=message)
        tickets._step(cur,t,key,"running",message)
    # 由 PVE 在同一关机任务中等待并强制停止，不发起第二个可能命中复用 VMID 的 stop。
    if shutdown:
        response = client.post("/api2/json"+base+"/status/shutdown",
                               data={"timeout":seconds,"forceStop":1},timeout=60)
    else:
        response = client.delete("/api2/json"+base,params={"purge":1},timeout=60)
    if 400<=response.status_code<500 and response.status_code not in (408,429):
        raise pve.Failed(f"PVE 拒绝请求（HTTP {response.status_code}），请检查权限与保护状态")
    upid = pveclient._data(response) if response.status_code==200 else None
    if not isinstance(upid,str) or not upid.startswith("UPID:") or len(upid)>256:
        raise pve.Uncertain("未获得 PVE 任务编号")
    with owned(j) as cur:
        cur.execute("UPDATE service_recycle_runs SET phase='polling',upid=%s,due_at=NOW(6)+INTERVAL 3 SECOND,"
                    "unknown_since=NULL WHERE ticket_id=%s",(upid,tid))
        tickets._event(cur,t,"PVE 已受理",detail=flow.STEPS[key],payload={"upid":upid,"node":node})


def finish(j):
    t,tid,spec = j["ticket"],j["ticket_id"],j["spec"]
    with owned(j) as cur:
        vm = _locked_target(cur,j)
        cur.execute("SELECT id FROM recycle_items WHERE vm_id=%s AND dispose_state<>'cancelled' LIMIT 1 FOR UPDATE",
                    (vm["id"],))
        if cur.fetchone():
            raise pve.Failed("该资产另有处置记录，请人工核对")
        cur.execute("INSERT INTO recycle_items (vm_id,vm_snapshot_name,vm_snapshot_node,vm_snapshot_vmid,reason,"
                    "application_reason,marked_by,marked_at,dispose_state,disposed_by,disposed_at,dispose_note) "
                    "VALUES(%s,%s,%s,%s,IF(%s<CURDATE(),'expired','manual'),%s,%s,%s,'disposed',%s,NOW(),%s)",
                    (vm["id"],vm["name"],j["actual_node"] or vm["node"],vm["vmid"],vm["expiry_date"],spec["reason"],
                     t["applicant_id"],t["created_at"],None,"PVE 已核验 · 工单 "+t["ticket_no"]))
        user = {"username":"系统"}
        ledger._log_manual(cur,vm,"回收处置",None,"已闭环 · "+t["ticket_no"],user)
        ledger._log_manual(cur,vm,"资产状态","停用","已回收",user)
        cur.execute("UPDATE vms SET asset_status='recycled',node=%s WHERE id=%s",
                    (j["actual_node"] or vm["node"],vm["id"]))
        vm_archive.archive(cur,vm["id"],"ticket",tid)
        cur.execute("UPDATE service_recycle_runs SET state='completed',due_at=NULL WHERE ticket_id=%s",(tid,))
        if j["failure_step"]:
            cur.execute("UPDATE service_ticket_steps SET status='done',detail='人工处理后核验完成',"
                        "finished_at=NOW(6) WHERE ticket_id=%s AND attempt=%s AND status<>'done' "
                        "AND step_key IN ('target','shutdown','destroy')",(tid,t["attempt"]))
        tickets._step(cur,t,"archive","done","已释放地址并归档台账，凭据已清除")
        tickets._event(cur,t,"回收完成",detail="资产已归档，回收清单已闭环")
        flow.change(cur,t,"已完成","archive")


def execute(j):
    key,phase = j["step_key"],j["phase"]
    host = j["host"]
    if not host or [host["api_addr"],host["port"]]!=j["spec"]["endpoint"]:
        raise pve.Failed("数据源不可用或连接目标已变化")
    with pve.connect(j,writable=key in ("shutdown","destroy") and phase=="ready") as (client,_):
        if key in ("archive","verify"):
            # 归档可能因调度器重启而延后，提交归档前再次确认编号未被复用。
            verify_absent(client,j)
            if key=="archive":
                finish(j)
                return
            advance(j,"archive","集群内已无该 VMID，编号已释放")
            return
        if phase=="polling":
            if not pve.poll(client,j["upid"]):
                with owned(j) as cur:
                    if key=="shutdown":
                        cur.execute("SELECT shutdown_deadline < NOW(6)-INTERVAL 5 MINUTE AS late "
                                    "FROM service_recycle_runs WHERE ticket_id=%s",(j["ticket_id"],))
                        if cur.fetchone()["late"]:
                            raise pve.Failed("超过关机等待时间 5 分钟仍未收到完成回执，请核实 PVE 任务")
                    cur.execute("UPDATE service_recycle_runs SET due_at=NOW(6)+INTERVAL 5 SECOND,unknown_since=NULL "
                                "WHERE ticket_id=%s",(j["ticket_id"],))
                return
            if key=="destroy":
                advance(j,"verify","PVE 销毁任务已成功")
                return
        if key=="destroy" and phase=="submitting":
            # 写入回执丢失后不能把一次未找到视为销毁成功，需人工确认再复核。
            raise pve.Failed("销毁请求回执不明，请核对 PVE 任务记录后确认处理，系统不会重复销毁")
        node,base,identity,status = inspect(client,j)
        if key=="target":
            advance(j,"shutdown",f"已确认 {node} · VMID {j['vmid']} 的实例身份",node,identity)
        elif key=="shutdown" and status=="stopped":
            advance(j,"destroy","已关机，跳过关机请求" if phase=="ready" else "已确认关机",node)
        elif phase!="ready":
            raise pve.Uncertain("正在确认关机结果")
        elif key=="destroy" and status!="stopped":
            raise pve.Failed("销毁前虚拟机重新启动，已停止操作")
        elif key in ("shutdown","destroy"):
            submit(client,j,node,base)
        else:
            raise pve.Failed("未知回收步骤")


def process(j):
    try:
        execute(j)
    except LostClaim:
        return
    except pve.Failed as e:
        pause(j,str(e))
    except pve.Uncertain as e:
        pause(j,str(e),True)
    except pveclient.PveError as e:
        pause(j,"访问 PVE 失败，请检查连接及权限",e.status_code not in (401,403))
    except Exception as e:
        log.error("recycle_failed ticket=%s step=%s error=%s",j["ticket_id"],j["step_key"],type(e).__name__)
        pause(j,"处理异常，请核对执行记录")


def run_due():
    jobs = []
    for _ in range(4):
        job = claim()
        if not job:
            break
        jobs.append(job)
    if jobs:
        with ThreadPoolExecutor(max_workers=len(jobs),thread_name_prefix="recycle") as pool:
            list(pool.map(process,jobs))
