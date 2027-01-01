"""工单执行器。每次领取只推进一个步骤，外部调用期间不占用数据库事务。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ipaddress

from fastapi import HTTPException
from pymysql.err import IntegrityError

from . import (instance_pve as pve, instance_workflow as flow, jobs, ledger, liveness,
               nodes, oplog, probe, pveclient, secrets_box, service_tickets as tickets)
from .db import session
from .logger import get_logger

log = get_logger("instance_worker")


class LostClaim(Exception):
    pass


def claim():
    with session() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM service_instance_runs WHERE state='active' AND due_at<=NOW(6) "
                    "ORDER BY due_at,ticket_id LIMIT 1 FOR UPDATE SKIP LOCKED")
        j = cur.fetchone()
        if not j:
            return
        tid = j["ticket_id"]
        j["claim_seq"] += 1
        cur.execute("UPDATE service_instance_runs SET claim_seq=%s,due_at=NOW(6)+INTERVAL 3 MINUTE "
                    "WHERE ticket_id=%s", (j["claim_seq"], tid))
        j["key"] = (tid, j["generation"], j["step_key"])
        cur.execute("SELECT state,upid FROM service_instance_steps WHERE ticket_id=%s AND generation=%s "
                    "AND step_key=%s FOR UPDATE", j["key"])
        step = cur.fetchone()
        j["phase"], j["upid"] = step["state"], step["upid"]
        if j["phase"] == "pending":
            _step(cur, j, "checking")
        cur.execute("SELECT * FROM service_tickets WHERE id=%s", (tid,))
        t = j["ticket"] = cur.fetchone()
        j["spec"] = tickets._json(t["request_json"])
        j["decision"] = tickets._json(t["decision_json"])
        j["snapshot"] = tickets._json(j["approved_json"])
        j["rule"] = j["snapshot"]["template"]
        cur.execute("SELECT * FROM pve_hosts WHERE id=%s AND status<>'disabled'",
                    (j["decision"]["source_host_id"],))
        j["host"] = cur.fetchone()
        return j


@contextmanager
def owned(j):
    with session() as conn, conn.cursor() as cur:
        cur.execute("SELECT ticket_id FROM service_instance_runs WHERE ticket_id=%s AND generation=%s "
                    "AND step_key=%s AND state='active' AND claim_seq=%s FOR UPDATE", (*j["key"], j["claim_seq"]))
        if not cur.fetchone():
            raise LostClaim
        yield cur


def _step(cur, j, phase, detail=None, upid=None):
    cur.execute("UPDATE service_instance_steps SET state=%s,detail=%s,upid=COALESCE(%s,upid),"
                "started_at=COALESCE(started_at,NOW(6)),finished_at=IF(%s IN ('done','skipped','failed'),NOW(6),NULL) "
                "WHERE ticket_id=%s AND generation=%s AND step_key=%s", (phase,detail,upid,phase,*j["key"]))


def _parent(key):
    return "verify" if key == "verify" else "sync" if key in ("wait", "sync") else "create"


def pause(j, reason, *, uncertain=False, limit_seconds=None):
    tid = j["ticket_id"]
    with owned(j) as cur:
        if uncertain:
            cur.execute("SELECT TIMESTAMPDIFF(SECOND,unknown_since,NOW(6)) elapsed "
                        "FROM service_instance_runs WHERE ticket_id=%s", (tid,))
            elapsed = cur.fetchone()["elapsed"] or 0
            if elapsed < (limit_seconds or j["rule"]["confirm_minutes"] * 60):
                cur.execute("UPDATE service_instance_runs SET unknown_since=COALESCE(unknown_since,NOW(6)),"
                            "due_at=NOW(6)+INTERVAL 15 SECOND WHERE ticket_id=%s", (tid,))
                cur.execute("UPDATE service_instance_steps SET detail=%s WHERE ticket_id=%s AND generation=%s "
                            "AND step_key=%s", (reason+"，稍后自动核实",*j["key"]))
                return
            reason = "连续无法确认结果，请先核实 PVE 实际状态。" + reason
        _step(cur,j,"failed",reason)
        cur.execute("UPDATE service_instance_runs SET state='manual',due_at=NULL WHERE ticket_id=%s", (tid,))
        cur.execute("UPDATE service_tickets SET status='待处理',revision=revision+1 WHERE id=%s", (tid,))
        message = flow.LABEL[j["step_key"]] + " · " + reason
        tickets._step(cur,j["ticket"],_parent(j["step_key"]),"failed",message)
        tickets._event(cur,j["ticket"],"转人工处理",detail=message+"。已保留现有资源和预留。")


def precheck(j):
    d, spec = j["decision"], j["spec"]
    with session() as conn, conn.cursor() as cur:
        cur.execute("SELECT id,source_host_id,vmid FROM system_templates WHERE id=%s AND enabled=1 "
                    "AND source_host_id=%s AND vmid=%s AND os=%s AND size<=%s",
                    (d["template_id"],d["source_host_id"],d["template_vmid"],spec["os"],spec["disk"]))
        template = cur.fetchone()
        if not template:
            raise pve.Failed("系统模板绑定已变更或已停用")
        segment = tickets._segment_for_ip(cur,ipaddress.ip_address(d["ip"]))
        if any(d[k] != v for k,v in flow.network(segment,d["ip"]).items()):
            raise pve.Failed("网络规划已变更")
        cur.execute("SELECT 1 FROM service_ticket_reservations WHERE ticket_id=%s AND source_host_id=%s "
                    "AND vmid=%s AND ip=%s",(j["ticket_id"],d["source_host_id"],d["vmid"],d["ip"]))
        if not cur.fetchone():
            raise pve.Failed("资源预留失效")
        cur.execute("SELECT 1 FROM vms WHERE source_host_id=%s AND active_vmid=%s",
                    (d["source_host_id"],d["vmid"]))
        if cur.fetchone():
            raise pve.Failed("VMID 已在台账使用")
        flow.free_ip(cur,d)
        focus = nodes._focus_rows(cur)
    snapshot = tickets._collect(j["host"])
    if not any(n.node == d["node"] and tickets._usable(n) for n in snapshot):
        raise pve.Uncertain("等待节点指标")
    if not any(n.node == d["node"] and pool.name == d["storage"]
               for _,n,pool,_ in tickets._candidates(spec,[template],snapshot,focus)):
        raise pve.Failed("所选节点或单个存储池不再满足申请")
    with pve.connect(j) as (client,_):
        return pve.precheck(client,j)


def _poll_later(j, upid):
    with owned(j) as cur:
        _step(cur,j,"running","PVE 正在执行",upid)
        cur.execute("UPDATE service_instance_runs SET unknown_since=NULL,due_at=NOW(6)+INTERVAL 6 SECOND "
                    "WHERE ticket_id=%s",(j["ticket_id"],))


def change(j):
    """只有尚未提交的行允许写。提交到保存回执之间中断时只能读回确认。"""
    fresh = j["phase"] in ("pending","checking")
    with pve.connect(j,writable=fresh) as (client,_):
        acknowledged = j["phase"] == "confirming"
        if fresh:
            cfg = None if j["step_key"] == "clone" else pve.config(client,j)
            op = pve.build_operation(j,cfg)
            if not op:
                return advance(j,skip=True)
            with owned(j) as cur:
                _step(cur,j,"submitting","已提交变更，等待响应")
            upid = pve.submit(client,j,op)
            if upid:
                return _poll_later(j,upid)
            acknowledged = True
        elif j["phase"] == "running":
            if not pve.poll(client,j["upid"]):
                return _poll_later(j,j["upid"])
            acknowledged = True
        if acknowledged and j["phase"] != "confirming":
            with owned(j) as cur:
                _step(cur,j,"confirming","正在核实实际配置")
                cur.execute("UPDATE service_instance_runs SET unknown_since=NULL WHERE ticket_id=%s",(j["ticket_id"],))
        uuid = pve.confirm(client,j,acknowledged)
    advance(j,uuid=uuid)


def sync_vm(cur,j,vm):
    t, d, spec = j["ticket"], j["decision"], j["spec"]
    cur.execute("SELECT * FROM vms WHERE source_host_id=%s AND node=%s AND active_vmid=%s FOR UPDATE",
                (d["source_host_id"], d["node"], d["vmid"]))
    row = cur.fetchone()
    if not t["applicant_id"]:
        raise pve.Failed("申请人已不存在")
    if j["vm_id"] and (not row or row["id"] != j["vm_id"]):
        raise pve.Failed("原台账记录已变更")
    if row:
        if (ledger._identity_conflicts(row,vm) or row["asset_status"]!="pending"
                or row["owner_user_id"] not in (None,t["applicant_id"])
                or (not j["vm_id"] and (row["ip"] or row["owner_type"] or row["purpose"] or
                                        row["record_source"] != "sync" or not row["mac"]))):
            raise pve.Failed("该 VMID 对应的资产已有登记信息或与实际实例不符")
        cur.execute("SELECT 1 FROM vm_credentials WHERE vm_id=%s FOR UPDATE",(row["id"],))
        if cur.fetchone():
            raise pve.Failed("目标已登记凭据，未覆盖")
    flow.free_ip(cur,d,row and row["id"])
    batch = oplog.new_batch()
    if row:
        vm_id = row["id"]
        ledger._update_vm(cur,j["host"],row,vm,batch)
    else:
        vm_id = ledger._insert_vm(cur,j["host"],vm,batch)
    env = next(k for k,v in ledger.ENVS.items() if v == spec["env"])
    level = next(k for k,v in ledger.IMPORTANCES.items() if v == spec["level"])
    cur.execute("UPDATE vms SET owner_user_id=%s,owner_type=%s,owner_object=%s,ip=%s,ip_source='pve_config',"
                "env=%s,importance=%s,purpose=%s,plan_duration=%s WHERE id=%s",
                (t["applicant_id"],spec["ownerType"],spec["ownerObject"]["name"],d["ip"],
                 env,level,spec["purpose"],str(spec["days"])+"天",vm_id))
    cur.execute("UPDATE service_instance_runs SET vm_id=%s WHERE ticket_id=%s",(vm_id,t["id"]))


def checked_vm(cur,j,vm):
    d = j["decision"]
    cur.execute("SELECT * FROM vms WHERE id=%s AND source_host_id=%s AND node=%s AND active_vmid=%s "
                "AND ip=%s AND owner_user_id=%s AND asset_status='pending' AND missing_since IS NULL FOR UPDATE",
                (j["vm_id"],d["source_host_id"],d["node"],d["vmid"],d["ip"],j["ticket"]["applicant_id"]))
    row = cur.fetchone()
    if not row or ledger._identity_conflicts(row,vm):
        raise pve.Failed("台账中的资产、归属或 IP 已变化")
    flow.free_ip(cur,d,row["id"])
    cur.execute("SELECT 1 FROM vm_credentials WHERE vm_id=%s FOR UPDATE",(row["id"],))
    if cur.fetchone():
        raise pve.Failed("台账已有其他凭据，未覆盖")
    return row


def deliver(cur,j,vm,outcome):
    row = checked_vm(cur,j,vm)
    cur.execute("INSERT INTO vm_credentials (vm_id,root_user,password_enc) VALUES (%s,'root',%s)",
                (row["id"],j["password_enc"]))
    liveness._record(cur,dict(row,pwd_check="unchecked"),outcome,skipped=None)
    cur.execute("UPDATE vms SET asset_status='in_use',expiry_date=CURDATE()+INTERVAL %s DAY WHERE id=%s",
                (j["spec"]["days"],row["id"]))
    cur.execute("UPDATE service_instance_runs SET state='delivered',delivered_at=NOW(6),due_at=NULL,"
                "unknown_since=NULL,password_enc=NULL WHERE ticket_id=%s",(j["ticket_id"],))
    cur.execute("DELETE FROM service_ticket_reservations WHERE ticket_id=%s",(j["ticket_id"],))


def advance(j, *, source=None, uuid=None, skip=False, vm=None, outcome=None):
    key, t, tid = j["step_key"],j["ticket"],j["ticket_id"]
    i = flow.ORDER.index(key)
    final = key == "verify"
    nxt = key if final else flow.ORDER[i+1]
    with owned(j) as cur:
        if key == "check":
            cur.execute("UPDATE service_instance_runs SET source_node=%s WHERE ticket_id=%s",(source,tid))
        elif key == "clone":
            cur.execute("UPDATE service_instance_runs SET instance_uuid=%s WHERE ticket_id=%s",(uuid,tid))
        elif key == "start":
            cur.execute("UPDATE service_instance_runs SET started_vm_at=NOW(6),"
                        "verify_after=NOW(6)+INTERVAL %s MINUTE WHERE ticket_id=%s",(j["snapshot"]["wait_minutes"],tid))
        elif key == "sync":
            sync_vm(cur,j,vm)
        elif final:
            deliver(cur,j,vm,outcome)
        if not final:
            cur.execute("UPDATE service_instance_runs SET step_key=%s,unknown_since=NULL,"
                        "due_at=IF(%s='wait',GREATEST(NOW(6),verify_after),NOW(6)) WHERE ticket_id=%s",(nxt,nxt,tid))
        note = ("容量已满足，无需扩容" if key=="resize" else "未申请数据盘") if skip else None
        _step(cur,j,"skipped" if skip else "done",note)
        parent = _parent(nxt)
        if final or _parent(key)!=parent:
            progress = tickets._step(cur,t,_parent(key),"done")
        else:
            # 前三个工单阶段占 50%，创建阶段的 1/6 按七个子步骤均分。
            progress = round(50+(i+1)*100/(len(tickets.STEPS)*flow.ORDER.index("sync"))) if parent=="create" else 75
        if not final:
            tickets._step(cur,t,parent,"running",flow.LABEL[nxt])
        cur.execute("UPDATE service_tickets SET status=%s,current_step=%s,progress=%s,revision=revision+1 WHERE id=%s",
                    ("已交付" if final else "执行中",parent,progress,tid))
        tickets._event(cur,t,flow.LABEL[key]+("已跳过" if skip else "完成"),detail=note)
        if key == "start" and tickets._json(t["workflow_json"])["workflow"].get("asset_registration") is False:
            cur.execute("UPDATE service_instance_runs SET state='manual',due_at=NULL WHERE ticket_id=%s",(tid,))
            cur.execute("UPDATE service_tickets SET status='待处理' WHERE id=%s",(tid,))
            tickets._step(cur,t,"sync","manual","自动登记已关闭，等待人工确认")
            tickets._event(cur,t,"等待人工确认",detail="自动登记已关闭，确认后同步台账并验证 SSH")


def execute(j):
    key, h, snapshot = j["step_key"],j["host"],j["snapshot"]
    if not h or (h["api_addr"],h["port"]) != (snapshot["api_addr"],snapshot["port"]):
        raise pve.Failed("数据源已停用或连接地址已变更")
    if key == "check":
        return advance(j,source=precheck(j))
    if key in pve.WRITES:
        return change(j)
    if key == "wait":
        return advance(j)
    with pve.connect(j) as (client,_):
        vm = pve.running_vm(client,j,pve.config(client,j))
    if key == "sync":
        return advance(j,vm=vm)
    if key != "verify":
        raise pve.Failed("无法识别的执行步骤")
    with owned(j) as cur:
        checked_vm(cur,j,vm)
        timeout = jobs.probe_timeout_sec(cur)
    outcome = probe.probe_one(j["decision"]["ip"],"root",secrets_box.decrypt_password(j["password_enc"]),
                              timeout=timeout)
    verify_outcome(j,vm,outcome)


def verify_outcome(j,vm,outcome):
    if outcome.reason == probe.R_CONNECT_FAILED and not outcome.host_key_fp:
        # 首次开机网络或 sshd 可能稍晚就绪，只在未进入认证时短暂重查。
        return pause(j,"SSH 服务尚未就绪",uncertain=True,limit_seconds=min(120,j["rule"]["confirm_minutes"]*60))
    if outcome.status != probe.OK:
        raise pve.Failed("SSH 身份验证失败" if outcome.status == probe.WRONG else "SSH 连接未通过，请检查网络和启动状态")
    advance(j,vm=vm,outcome=outcome)


def process(j):
    try:
        try:
            execute(j)
        except (pve.Failed,HTTPException) as e:
            pause(j,e.detail if isinstance(e,HTTPException) else str(e))
        except pve.Uncertain as e:
            pause(j,str(e),uncertain=True)
        except pveclient.PveError:
            pause(j,"暂时无法访问 PVE",uncertain=True)
        except IntegrityError:
            pause(j,"台账记录冲突，未覆盖现有数据")
        except LostClaim:
            raise
        except Exception as exc:
            log.error("instance_error ticket=%s step=%s type=%s",j["ticket_id"],j["step_key"],type(exc).__name__)
            pause(j,"执行结果暂未确认",uncertain=True)
    except LostClaim:
        return


def run_due():
    first = claim()
    if first:
        with ThreadPoolExecutor(max_workers=3) as pool:
            tasks = [pool.submit(process,first)]
            for _ in range(2):
                job = claim()
                if not job:
                    break
                tasks.append(pool.submit(process,job))
            for task in tasks:
                task.result()
