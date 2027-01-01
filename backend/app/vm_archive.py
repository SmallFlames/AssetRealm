"""归档、凭据销毁及回收记录使用调用方的同一个事务。"""
import json
from fastapi import HTTPException

from . import ledger
from .recycle_schema import LINKS


def assert_idle(cur, vm_id):
    cur.execute("SELECT ticket_id FROM service_recycle_runs WHERE active_vm_id=%s FOR UPDATE", (vm_id,))
    if cur.fetchone():
        raise HTTPException(409, "该资产已有回收工单，请在工单中心继续处理")


def _history(cur, table, vm_id):
    cur.execute(f"SELECT * FROM {table} WHERE vm_id=%s", (vm_id,))
    return json.dumps(list(cur.fetchall()), ensure_ascii=False, default=str)


def _release(cur, vm_id, ips, mac):
    for ip in set(filter(None, ips)):
        cur.execute("SELECT id FROM vms WHERE ip=%s AND id<>%s AND asset_status<>'recycled' LIMIT 1",(ip,vm_id))
        if cur.fetchone():
            continue
        cur.execute("SELECT i.vm_id FROM vm_ips i JOIN vms v ON v.id=i.vm_id "
                    "WHERE i.ip=%s AND i.vm_id<>%s AND v.asset_status<>'recycled' LIMIT 1",(ip,vm_id))
        if cur.fetchone():
            continue
        # 只释放本机的旧探测占用。不同 MAC 的在线设备或冲突记录仍需地址探测确认。
        cur.execute("UPDATE ip_scan_results SET state='free',mac=NULL,hostname=NULL "
                    "WHERE ip=%s AND state IN ('occupied','zombie') AND (mac IS NULL OR mac='' OR mac=%s)",
                    (ip, mac))


def archive(cur, vm_id, origin, ticket_id=None):
    from .notification_inbox import _action
    cur.execute("SELECT id FROM vms WHERE id=%s AND asset_status='recycled' FOR UPDATE", (vm_id,))
    if not cur.fetchone():
        raise HTTPException(409, "台账状态已变化，无法归档")
    row = ledger._vm_or_404(cur, vm_id)
    row["asset_status"] = "recycled"
    snapshot = ledger._vm_out(row, ledger.plan_rows(cur)).model_dump()
    # 保留登记事实和账号，不迁移任何可用于登录的密文。
    snapshot["had_credential"] = snapshot["has_credential"]
    snapshot["has_credential"] = False
    cur.execute("SELECT ip,label FROM vm_ips WHERE vm_id=%s ORDER BY id", (vm_id,))
    snapshot["extra_ips"] = [dict(ip=r["ip"],label=r["label"] or "") for r in cur.fetchall()]
    cur.execute("INSERT INTO vm_archive (id,source_host_id,node,vmid,name,ip,owner_user_id,ticket_id,origin,"
                "recycled_at,snapshot) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,"
                "COALESCE((SELECT MAX(disposed_at) FROM recycle_items WHERE vm_id=%s AND dispose_state='disposed'),%s),%s)",
                (vm_id,row["source_host_id"],row["node"],row["vmid"],row["name"],row["ip"],row["owner_user_id"],
                 ticket_id,origin,vm_id,row["updated_at"],json.dumps(snapshot,ensure_ascii=False,default=str)))
    cur.execute("INSERT INTO vm_archive_history (vm_id,checks_json,reminder_reads_json) VALUES (%s,%s,%s)",
                (vm_id,_history(cur,"liveness_checks",vm_id),_history(cur,"reminder_reads",vm_id)))
    cur.execute("SELECT id FROM notification_events WHERE vm_id=%s AND kind IN ('alert','due','recycle') "
                "AND state IN ('open','claimed') FOR UPDATE", (vm_id,))
    for event in cur.fetchall():
        note = "资产已回收，停止监测和到期催办"
        cur.execute("UPDATE notification_events SET state='resolved',resolved_at=NOW(),open_key=NULL,"
                    "resolution_note=%s,next_remind_at=NULL WHERE id=%s",(note,event["id"]))
        cur.execute("UPDATE notification_deliveries SET status='blocked',error=%s WHERE event_id=%s "
                    "AND status='queued'",(note,event["id"]))
        _action(cur,event["id"],"resolved",note=note)
    for table in LINKS:
        cur.execute(f"UPDATE {table} SET archive_vm_id=%s WHERE vm_id=%s", (vm_id,vm_id))
    if origin != "legacy":
        _release(cur,vm_id,[row["ip"],*(i["ip"] for i in snapshot["extra_ips"])],row["mac"])
    # ON DELETE 删除当前地址、凭据、探测和已读行，历史表的 archive_vm_id 永久保留。
    cur.execute("DELETE FROM vms WHERE id=%s AND asset_status='recycled'", (vm_id,))
    if cur.rowcount != 1:
        raise HTTPException(409, "归档未完成")


def archived_rows(cur, vm_id=None):
    cur.execute("SELECT a.snapshot,a.recycled_at,a.origin,t.ticket_no FROM vm_archive a "
                "LEFT JOIN service_tickets t ON t.id=a.ticket_id " +
                ("WHERE a.id=%s" if vm_id is not None else "ORDER BY a.recycled_at DESC,a.id DESC"),
                (vm_id,) if vm_id is not None else ())
    return [ledger.VmOut(**{**json.loads(r["snapshot"]), "recycled_at": ledger._fmt(r["recycled_at"]),
                            "recycle_ticket":r["ticket_no"],"archive_origin":r["origin"]})
            for r in cur.fetchall()]
