"""Low-frequency PVE resource snapshots for the overview.

The scheduler is the only collector. API reads never contact PVE.
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query

from . import jobs, pveclient, secrets_box
from .db import session
from .deps import current_user
from .logger import get_logger

router = APIRouter(tags=["资源采样"])
log = get_logger("resource_metrics")
INTERVAL_SECONDS = 300
STORAGE_INTERVAL_SECONDS = 1800
RETENTION_DAYS = 7
THRESHOLD = 85


def _number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) and n >= 0 else None
    except (ValueError, TypeError):
        return None


def _payload(value):
    if isinstance(value, str):
        return json.loads(value)
    return value


def _get(client, base, path):
    response = client.get(path, timeout=pveclient._METRIC_TIMEOUT)
    if response.status_code != 200:
        pveclient._fail_status(response, base)
    return pveclient._data(response)


def _collect(host, want_storage):
    password = secrets_box.decrypt_password(host["password_enc"])
    with pveclient._authed(host["api_addr"], host["port"], host["realm"],
                           host["account"], password) as (client, base):
        raw = _get(client, base, "/api2/json/nodes")
        if not isinstance(raw, list):
            raise ValueError("节点清单格式无效")
        nodes, pools = [], []
        storage_errors, storage_attempted = 0, 0
        for item in raw:
            if not isinstance(item, dict) or not item.get("node"):
                continue
            node = str(item["node"])
            online = item.get("status") == "online"
            cpu = _number(item.get("cpu")) if online else None
            cpu = cpu * 100 if cpu is not None and cpu <= 1 else None
            threads = _number(item.get("maxcpu"))
            used, total = _number(item.get("mem")), _number(item.get("maxmem"))
            if not online or total is None or not total or used is None or used > total:
                used, total = None, None
            nodes.append({"node": node, "online": online, "cpu": cpu,
                          "threads": threads, "mem_used": used, "mem_total": total})
            if want_storage and online:
                storage_attempted += 1
                try:
                    values = _get(client, base, f"/api2/json/nodes/{quote(node, safe='')}/storage")
                    if not isinstance(values, list):
                        raise ValueError("存储信息格式无效")
                    for item in values:
                        if not isinstance(item, dict) or not item.get("storage"):
                            continue
                        used, total = _number(item.get("used")), _number(item.get("total"))
                        if item.get("active") and total and used is not None and used <= total:
                            pools.append({"node": node, "name": str(item["storage"]),
                                          "used": used, "total": total})
                except Exception as exc:
                    storage_errors += 1
                    log.warning("storage_sample_failed source_id=%s node=%s error=%s",
                                host["id"], node, type(exc).__name__)
        return nodes, {"pools": pools, "errors": storage_errors, "attempted": storage_attempted}


def collect_once():
    """Run at most one collector across processes, with sources processed serially."""
    try:
        guard = jobs.acquire_guard("resource_metrics")
    except jobs.Busy:
        return
    try:
        with session() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT NOW() AS now")
                now = cur.fetchone()["now"]
                cur.execute("SELECT id, name, api_addr, port, realm, account, password_enc "
                            "FROM pve_hosts WHERE status <> 'disabled' ORDER BY id")
                hosts = cur.fetchall()
                cur.execute("SELECT source_host_id, MAX(sampled_at) AS sampled_at FROM resource_samples "
                            "WHERE sample_kind='storage' GROUP BY source_host_id")
                last_storage = {r["source_host_id"]: r["sampled_at"] for r in cur.fetchall()}
                cur.execute("SELECT source_host_id, success, sampled_at FROM resource_samples "
                            "WHERE sample_kind='node' AND sampled_at >= DATE_SUB(NOW(), INTERVAL 2 HOUR) "
                            "ORDER BY id DESC")
                recent = defaultdict(list)
                for row in cur.fetchall():
                    if len(recent[row["source_host_id"]]) < 4:
                        recent[row["source_host_id"]].append(row)

        endpoints = set()
        for host in hosts:
            endpoint = (pveclient.normalize_addr(host["api_addr"]).lower(), host["port"])
            if endpoint in endpoints:
                _save(host["id"], "node", now, False, None, "数据源地址重复，本轮跳过")
                continue
            endpoints.add(endpoint)
            previous = recent[host["id"]]
            # Small tolerance for scheduler/database jitter avoids skipping an entire cycle.
            if previous and (now - previous[0]["sampled_at"]).total_seconds() < INTERVAL_SECONDS - 10:
                continue
            failures = 0
            for row in previous:
                if row["success"]:
                    break
                failures += 1
            wait = min(1800, INTERVAL_SECONDS * (2 ** max(0, failures - 1)))
            if failures and (now - previous[0]["sampled_at"]).total_seconds() < wait:
                continue
            storage_at = last_storage.get(host["id"])
            want_storage = storage_at is None or (now - storage_at).total_seconds() >= STORAGE_INTERVAL_SECONDS
            try:
                nodes, storage = _collect(host, want_storage)
                _save(host["id"], "node", now, True, nodes, None)
                if want_storage:
                    complete = storage["attempted"] > 0 and not storage["errors"]
                    _save(host["id"], "storage", now, complete, storage,
                          "存储采集不完整" if not complete else None)
            except Exception as exc:
                log.warning("resource_sample_failed source_id=%s error=%s", host["id"], type(exc).__name__)
                _save(host["id"], "node", now, False, None, "采集失败，请检查数据源连接与权限")
        with session() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM resource_samples WHERE sampled_at < DATE_SUB(NOW(), INTERVAL %s DAY)",
                            (RETENTION_DAYS,))
    finally:
        guard.release()


def _save(source_id, kind, at, success, payload, error):
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO resource_samples "
                        "(source_host_id, sample_kind, sampled_at, success, payload, error) "
                        "VALUES (%s,%s,%s,%s,%s,%s)",
                        (source_id, kind, at, success,
                         json.dumps(payload, ensure_ascii=False) if payload is not None else None, error))


def _aggregate(nodes):
    cpu_nodes = [n for n in nodes if n.get("cpu") is not None and n.get("threads")]
    memory = [n for n in nodes if n.get("mem_total") and n.get("mem_used") is not None]
    threads = sum(n["threads"] for n in cpu_nodes)
    total = sum(n["mem_total"] for n in memory)
    used = sum(n["mem_used"] for n in memory)
    return {"cpu": round(sum(n["cpu"] * n["threads"] for n in cpu_nodes) / threads, 1) if threads else None,
            "memory": round(100 * used / total, 1) if total else None,
            "mem_used": used, "mem_total": total,
            "cpu_count": len(cpu_nodes), "memory_count": len(memory),
            "cpu_high": sum(n["cpu"] >= THRESHOLD for n in cpu_nodes) if cpu_nodes else None,
            "memory_high": sum(n["mem_used"] / n["mem_total"] * 100 >= THRESHOLD for n in memory) if memory else None}


@router.get("/overview/resources/version")
def resource_version(user: dict = Depends(current_user)):
    """A cheap change check. Opening a dashboard never triggers collection."""
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COALESCE(MAX(id), 0) AS version FROM resource_samples")
            return {"version": cur.fetchone()["version"]}


@router.get("/overview/resources")
def resource_overview(range: str = Query("24h", pattern="^(1h|24h|7d)$"),
                      source_id: int | None = None, node: str | None = None,
                      user: dict = Depends(current_user)):
    hours = {"1h": 1, "24h": 24, "7d": 168}[range]
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT NOW() AS now")
            now = cur.fetchone()["now"]
            start = (now - timedelta(hours=hours)).replace(second=0, microsecond=0)
            start -= timedelta(minutes=start.minute % (60 if range == "7d" else 5))
            cur.execute("SELECT id, name FROM pve_hosts WHERE status <> 'disabled' ORDER BY id")
            sources = cur.fetchall()
            cur.execute("SELECT id, source_host_id, sample_kind, sampled_at, success, payload, error "
                        "FROM resource_samples WHERE sampled_at >= %s AND sampled_at <= %s "
                        "ORDER BY sampled_at, id", (start, now))
            samples = cur.fetchall()
            cur.execute("SELECT COALESCE(MAX(id), 0) AS version FROM resource_samples")
            version = cur.fetchone()["version"]
    all_sources = sources
    sources = [s for s in sources if source_id is None or s["id"] == source_id]
    source_names = {s["id"]: s["name"] for s in sources}
    samples = [s for s in samples if s["source_host_id"] in source_names]
    latest, storage, buckets = {}, {}, defaultdict(list)
    for row in samples:
        source = row["source_host_id"]
        if row["sample_kind"] == "storage":
            storage[source] = row
            continue
        latest[source] = row
        bucket = row["sampled_at"].replace(second=0, microsecond=0)
        bucket -= timedelta(minutes=bucket.minute % (60 if range == "7d" else 5))
        buckets[bucket].append(row)
    current_nodes = []
    unavailable = 0
    for source in sources:
        row = latest.get(source["id"])
        if not row or not row["success"] or now - row["sampled_at"] > timedelta(minutes=15):
            unavailable += 1
            continue
        for n in _payload(row["payload"]) or []:
            n["source_id"], n["source_name"] = source["id"], source["name"]
            current_nodes.append(n)
    stats = _aggregate(current_nodes)
    risks = []
    for n in current_nodes:
        memory = n["mem_used"] / n["mem_total"] * 100 if n.get("mem_total") and n.get("mem_used") is not None else None
        cpu = n.get("cpu") if n.get("threads") else None
        if (cpu is not None and cpu >= THRESHOLD) or (memory is not None and memory >= THRESHOLD):
            risks.append({"node": n["node"], "source_id": n["source_id"], "source_name": n["source_name"],
                          "cpu": cpu, "memory": round(memory, 1) if memory is not None else None,
                          "cpu_high": cpu is not None and cpu >= THRESHOLD,
                          "memory_high": memory is not None and memory >= THRESHOLD})
    risks.sort(key=lambda n: max(n["cpu"] or 0, n["memory"] or 0), reverse=True)
    trend = []
    for at, rows in sorted(buckets.items()):
        # In an hourly bucket, keep one most recent sample per source.
        by_source = {r["source_host_id"]: r for r in rows}
        nodes = [n for row in by_source.values() if row["success"] for n in (_payload(row["payload"]) or [])
                 if node is None or (row["source_host_id"] == source_id and n.get("node") == node)]
        values = _aggregate(nodes)
        actual_at = max(row["sampled_at"] for row in by_source.values())
        trend.append({"bucket": at, "time": actual_at.strftime("%Y-%m-%d %H:%M:%S"), **values,
                      "sources": len([r for r in by_source.values() if r["success"]])})
    # Insert missing intervals so a stopped scheduler or missing collection is visible as a gap.
    by_time = {item.pop("bucket"): item for item in trend}
    step = timedelta(minutes=60 if range == "7d" else 5)
    cursor = start
    trend = []
    while cursor <= now:
        label = cursor.strftime("%Y-%m-%d %H:%M")
        trend.append(by_time.get(cursor, {"time": label, "cpu": None, "memory": None,
                                        "cpu_high": None, "memory_high": None, "sources": 0}))
        cursor += step
    storage_pools, storage_missing = [], 0
    for source in sources:
        row = storage.get(source["id"])
        if not row or now - row["sampled_at"] > timedelta(minutes=90):
            storage_missing += 1
            continue
        payload = _payload(row["payload"]) or {}
        if not row["success"]:
            storage_missing += 1
        storage_pools.extend({**p, "source_name": source["name"]}
                             for p in payload.get("pools", []) if p["used"] / p["total"] * 100 >= THRESHOLD)
    storage_pools.sort(key=lambda p: p["used"] / p["total"], reverse=True)
    return {"version": version,
            "sampled_at": max((r["sampled_at"] for r in latest.values()), default=None),
            "sources": all_sources, "source_count": len(sources), "unavailable": unavailable,
            "nodes": len(current_nodes), "node_options": [
                {"source_id": n["source_id"], "node": n["node"], "source_name": n["source_name"]}
                for n in current_nodes], "stats": stats, "risks": risks,
            "storage_high": len(storage_pools), "storage_missing": storage_missing,
            "storage_risks": storage_pools[:5],
            "trend": trend, "threshold": THRESHOLD}
