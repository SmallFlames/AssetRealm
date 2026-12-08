"""
数据源操作流接口：GET /api/pve-tasks —— 各数据源上「谁在 PVE 上动了手」的任务记录。

这一页和 `/api/audit/events` 是两条独立的证据链：那一页记的是**平台账号**改了台账哪个
栏位，落在 MySQL 里；这一页读的是 **PVE 账号**在管理口上跑过的任务，一条都不落库。
时间源不同、演员不同、对象也不同，所以取数与筛选各走各的，不共用 `audit._where`。

规则与物理机面板同一条：**现读、不存**。对 MySQL 只发 SELECT，对 PVE 只发 GET
（外加换票据那一次 POST）。用户点名不要任务明细入口，所以这里不发
`/nodes/{n}/tasks/{upid}/log` 那第二个请求；也不要集群 syslog——`Sys.Syslog` 没授权，
403 实测在案，读不到就整条不做，不催用户在真实环境上动权限。

认一台机器要靠 (数据源, 节点) 这一对：现场 4 个数据源里有 3 个的节点都叫 `example-node`，
只拿节点名当键会把三台并成一台——和台账按 VMID 聚合必须带 source_host_id 同一条纪律。

60 秒进程内缓存按时间窗分键：一次进页要发「数据源数 × (1 + 节点数)」个请求，两个人同时
打开这一页、或用户在页面上连点刷新，不该把他的管理口打爆。`?refresh=1` 绕开缓存重读。

「数据源未读到」是这一页的一等公民：某个数据源连不上、权限不够、或超时，就在 `sources`
里带原因列出来，页面顶部摊成一行——那一台一格都不许编，也绝不用 0 冒充「没有任务」。

第九十二轮起这一页补齐三件审计页对齐过来的能力：**PVE 用户 / 节点 / VMID 三栏各走各的筛选
参数**（原先只能靠关键字撞，撞的是一个拼出来的字符串，不是那一栏）、**候选项由接口下发**
（这一时间窗里真出现过的操作者与节点，页面不写第二份名单）、**独立导出**（`GET /pve-tasks/export`，
纯文本与 CSV 两条出口）。导出的筛选与列表走同一只 `_filters` + `_keep`，一次快照同一句判据，
两处不可能各说各话；仍然一页都不碰平台审计那张 `vm_change_logs`。
"""
from __future__ import annotations

import csv
import io
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from . import oplog, pveclient, secrets_box
from .audit import MAX_EXPORT, PAGE_MAX, _BOM, _split, _window
from .db import session
from .deps import current_user
from .logger import get_logger

log = get_logger("pvetasks")

router = APIRouter(tags=["数据源操作流"])

# PVE 的 starttime/endtime 是 unix 秒（UTC 计数），全平台展示的是不带时区的北京时间串，
# 换算只在这一处发生——页面不许再推第二遍
_TZ = timezone(timedelta(hours=8))
# 单节点单次取数上限：实测四台全历史合计 3336 条、单台最多 1195 条，5000 够覆盖任何合理
# 窗口；真顶到了就按截断报出去，不让"这一页"冒充"这段时间的全部"
_ROW_LIMIT = 5000
_TTL_SEC = 60
_STATE_KEYS = ("all", "ok", "failed", "running")

# 「说明」那一栏的人话名。只收现场实测出现过的 22 种（四台全历史扫出来的全集），
# 没见过的一律原样显示 PVE 的键——猜出来的中文比裸键更容易骗人。
_TYPE_LABELS = {
    "qmcreate": "创建虚拟机",
    "qmdestroy": "销毁虚拟机",
    "qmconfig": "修改虚拟机配置",
    "qmstart": "启动虚拟机",
    "qmstop": "停止虚拟机",
    "qmshutdown": "正常关闭虚拟机",
    "qmreboot": "重启虚拟机",
    "qmclone": "克隆虚拟机",
    "qmtemplate": "设为模板",
    "qmrestore": "恢复备份",
    "qmsnapshot": "创建快照",
    "qmdelsnapshot": "删除快照",
    "qmrollback": "回滚快照",
    "resize": "调整磁盘容量",
    "vzdump": "备份",
    "imgcopy": "复制镜像",
    "imgdel": "删除镜像",
    "vncproxy": "打开虚拟机控制台",
    "vncshell": "打开节点控制台",
    "startall": "启动全部虚拟机",
    "stopall": "停止全部虚拟机",
    "aptupdate": "更新软件包数据库",
}

# 时间窗 → (到期时刻, 行, 各数据源读取结论, 是否截断, 采集时刻)
_cache: dict[tuple[int | None, int | None], tuple[float, list[dict], list[dict], bool, str]] = {}
_cache_lock = threading.Lock()


def _label(type_key: str | None) -> str | None:
    if not type_key:
        return None
    return _TYPE_LABELS.get(type_key) or type_key


def _fmt(epoch: int | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, _TZ).strftime("%Y-%m-%d %H:%M:%S")


def _host_rows() -> list[dict]:
    """要采的数据源，连带密文口令——明文只在内存里待一会儿，不进日志、不进响应。"""
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, name, api_addr, port, realm, account, password_enc "
                "FROM pve_hosts WHERE status <> 'disabled' ORDER BY id"
            )
            return list(cur.fetchall())


def _ledger_map() -> dict[tuple[int, int], dict]:
    """台账现值：(数据源, VMID) → 资产名。

    这是派生值不是栏位：任务流里的一条记录和台账里有没有这台机器，是两件各自会变的事实，
    配得上就显示资产名，配不上由页面写「台账未登记」，谁也不替谁做主。
    只取名不取 IP：页面这一列说的是「哪台机器」，主 IP 是今天这一秒的值，
    拿它给几个月前那条任务签名就是把现值当快照。
    """
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT vmid, source_host_id, name FROM vms "
                        "WHERE source_host_id IS NOT NULL")
            out: dict[tuple[int, int], dict] = {}
            for r in cur.fetchall():
                out.setdefault((r["source_host_id"], r["vmid"]), {"name": r["name"]})
            return out


def _conclusion(h: dict, node: str | None, ok: bool, error: str | None, count: int) -> dict:
    return {"source_host_id": h["id"], "source_host_name": h["name"],
            "node": node, "ok": ok, "error": error, "count": count}


def _collect(h: dict, since: int | None, until: int | None,
             ledger: dict[tuple[int, int], dict]) -> tuple[list[dict], list[dict], bool]:
    """一个数据源一条链路：行 + 每个节点的读取结论 + 是否被上限截断。

    整台读不通也仍给一条结论（`ok=False` 带原因），不让那一台在页面上悄悄消失。
    """
    pwd = secrets_box.decrypt_password(h.pop("password_enc"))
    try:
        page = pveclient.fetch_node_tasks(
            h["api_addr"], h["port"], h["realm"], h["account"], pwd,
            h["id"], h["name"], since, until, _ROW_LIMIT,
        )
    except pveclient.PveError as e:
        log.warning("task_stream_fetch_failed source=%s err=%s", h["name"], e)
        return [], [_conclusion(h, None, False, str(e), 0)], False
    except Exception as e:  # noqa: BLE001 - 一条链路异常不该拖垮整页
        log.exception("task_stream_fetch_error source=%s", h["name"])
        return [], [_conclusion(h, None, False, f"采集异常：{type(e).__name__}", 0)], False

    # 先按节点各立一条"读到了"的结论：0 条也得有名字，否则页面分不清"没有任务"和"没读到"
    conclusions = {node: _conclusion(h, node, True, None, 0) for node in page.nodes}
    rows: list[dict] = []
    for ev in page.events:
        if ev.error:
            conclusions[ev.node] = _conclusion(h, ev.node, False, ev.error, 0)
            continue
        conclusions[ev.node] = {**conclusions[ev.node], "count": conclusions[ev.node]["count"] + 1}
        hit = ledger.get((h["id"], ev.vmid)) if ev.vmid is not None else None
        rows.append({
            "source_host_id": h["id"], "source_host_name": h["name"],
            "node": ev.node, "upid": ev.upid,
            "type_key": ev.type_key, "type_label": _label(ev.type_key),
            "vmid": ev.vmid, "vm_name": hit["name"] if hit else None,
            "pve_user": ev.pve_user, "status": ev.status,
            # 三档：跑完成功 / 跑完失败（带原文）/ 还没结束（PVE 既不给 status 也不给 endtime）
            "state": ("ok" if ev.ok else
                      "running" if (not ev.status and ev.endtime is None) else "failed"),
            "ok": ev.ok,
            "started_at": _fmt(ev.starttime),
            "ended_at": _fmt(ev.endtime),
            "duration_sec": (ev.endtime - ev.starttime
                             if ev.endtime is not None and ev.starttime is not None else None),
        })
    return rows, list(conclusions.values()), page.truncated


def _snapshot(since: int | None, until: int | None) -> tuple[list[dict], list[dict], bool, str]:
    """并行采所有可用数据源；行按开始时刻倒序，结论按 (数据源, 节点)。"""
    hosts = _host_rows()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    if not hosts:
        return [], [], False, stamp
    ledger = _ledger_map()
    if len(hosts) == 1:
        rows, sources, cut = _collect(hosts[0], since, until, ledger)
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(hosts))) as pool:
            parts = list(pool.map(lambda x: _collect(x, since, until, ledger), hosts))
        rows = [r for part in parts for r in part[0]]
        sources = [s for part in parts for s in part[1]]
        cut = any(part[2] for part in parts)
    rows.sort(key=lambda r: (r["started_at"] or "", r["source_host_id"], r["upid"]),
              reverse=True)
    return rows, sources, cut, stamp


def _cached(key: tuple[int | None, int | None], refresh: bool):
    """取这一时间窗的快照；命中缓存时 `from_cache=True`，`?refresh=1` 整条绕开。"""
    now = time.monotonic()
    if not refresh:
        with _cache_lock:
            hit = _cache.get(key)
            if hit and hit[0] > now:
                return hit[1], hit[2], hit[3], hit[4], True
    rows, sources, cut, stamp = _snapshot(key[0], key[1])
    with _cache_lock:
        _cache[key] = (now + _TTL_SEC, rows, sources, cut, stamp)
        # 时间窗是自由值，旧键只会攒：清掉已经到期的，只给最近 8 个窗口留位
        for stale in [k for k, v in _cache.items() if v[0] <= now][8:]:
            _cache.pop(stale, None)
    return rows, sources, cut, stamp, False


@router.get("/pve-tasks")
def list_pve_tasks(
    types: str | None = Query(default=None, description="逗号分隔的任务类型键，不给就是全部"),
    source: str | None = Query(default=None, description="逗号分隔的数据源 id，不给就是全部"),
    state: str = Query(default="all", description="all / ok / failed / running"),
    pve_user: str | None = Query(default=None, description="PVE 操作者，整名匹配（候选见 facets.pve_users）"),
    node: str | None = Query(default=None, description="逗号分隔的节点名，不给就是全部"),
    vmid: int | None = Query(default=None, ge=0, description="只看这一台；主机级任务本来就没有 VMID"),
    q: str | None = Query(default=None),
    date_from: str | None = Query(default=None, alias="from", description="起始时刻，不给 = 不限"),
    date_to: str | None = Query(default=None, alias="to", description="截止时刻（含这一秒），不给 = 不限"),
    limit: int = Query(default=40, ge=1, le=PAGE_MAX),
    offset: int = Query(default=0, ge=0),
    refresh: bool = False,
    user: dict = Depends(current_user),
):
    """数据源操作流：每个数据源的每个节点若干条任务，全部现读，对库零写入。

    只有时间窗交给 PVE 真筛（`since` / `until`，实测能把 PVE-6 从 1000 条压到 172 条）；
    类型、状态、数据源、操作者、节点、VMID、关键字这七维 PVE 一概不收（实测 400
    `property is not defined`），所以在本接口这一层筛——同一份行、同一句判据 `_keep`，
    计数、列表和导出不会各说各话。
    """
    # 参数闸门排在采集前面：一个拼错的档位不该换来一整轮管理口请求
    f = _filters(types, source, state, pve_user, node, vmid, q)
    since, until = _epoch_window(date_from, date_to)
    rows, sources, truncated, stamp, from_cache = _cached((since, until), refresh)
    kept = [r for r in rows if _keep(r, f)]
    log.info("task_stream_served window=%s~%s scanned=%d matched=%d user=%s from_cache=%s",
             date_from, date_to, len(rows), len(kept), user["username"], from_cache)
    return {
        "rows": kept[offset:offset + limit],
        "total": len(kept),
        "scanned": len(rows),
        "truncated": truncated,
        "collected_at": stamp,
        "from_cache": from_cache,
        "sources": sorted(sources, key=lambda s: (s["source_host_id"], s["node"] or "")),
        # 候选来自这一时间窗的存量，不来自常量表：和平台事件流那条纪律一样
        "facets": _facets(rows),
        "window": {"since": since, "until": until},
    }


def _epoch_window(date_from: str | None, date_to: str | None) -> tuple[int | None, int | None]:
    """北京时间串 → PVE 的 unix 秒。列表与导出共用这一句换算，右边界同一条 +1s 规则。"""
    lo, hi = _window(date_from, date_to)
    since = int(lo.replace(tzinfo=_TZ).timestamp()) if lo else None
    # 右边界放到下一秒，与平台事件流那条 `occurred_at < to + 1s` 同一个口径：
    # 用户选到 14:30:05，那一秒内开始的任务就该在结果里
    until = int(hi.replace(tzinfo=_TZ).timestamp()) + 1 if hi else None
    return since, until


def _filters(types, source, state, pve_user, node, vmid, q) -> dict:
    """七维筛选一次归一。空集合与空串一律表示「这一栏不限」。

    `pve_user` 与 `node` 是**整值匹配**：页面那两只下拉的候选由 `facets` 下发，用户点的是
    `root@pam` 这么一个完整名字，不是拿它当子串去撞别人（`root` 撞中 `root@pve` 是冤枉）。
    只有 `q` 那一格是自由文本，才走子串。
    """
    if state not in _STATE_KEYS:
        raise HTTPException(status_code=422, detail="状态只能是全部、成功、失败或进行中")
    return {
        "types": set(_split(types) or ()),
        "sources": {int(s) for s in (_split(source) or ())},
        "state": state,
        "users": {u.lower() for u in (_split(pve_user) or ())},
        "nodes": set(_split(node) or ()),
        "vmid": vmid,
        "q": (q or "").strip().lower(),
    }


def _keep(r: dict, f: dict) -> bool:
    if f["types"] and r["type_key"] not in f["types"]:
        return False
    if f["sources"] and r["source_host_id"] not in f["sources"]:
        return False
    if f["state"] != "all" and r["state"] != f["state"]:
        return False
    if f["users"] and (r["pve_user"] or "").lower() not in f["users"]:
        return False
    if f["nodes"] and (r["node"] or "") not in f["nodes"]:
        return False
    # `vmid` 给了就是只认这一台：主机级任务（aptupdate / vncshell 那类）本来就没有对象，
    # 它的 None 不该被当成"匹配任何 VMID"
    if f["vmid"] is not None and r["vmid"] != f["vmid"]:
        return False
    if f["q"]:
        hay = " ".join(str(x) for x in (
            r["type_label"], r["node"], r["source_host_name"], r["pve_user"],
            r["status"], r["vmid"] or "", r["vm_name"]) if x)
        if f["q"] not in hay.lower():
            return False
    return True


def _facets(rows: list[dict]) -> dict:
    """这一时间窗里真出现过的类型 / 操作者 / 节点，各带条数。

    节点那一栏按名字合并计数：现场三个数据源的节点同名 `example-node`，光看这一栏分不出是哪一台
    ——这不是漏了，是 PVE 那边本来就叫这一个名。要收窄到某一台，配合 `source` 那一栏取交集
    （列表与导出都是 AND，两栏一起给就是那一台）。
    """
    return {
        "types": [{"key": k, "label": _label(k), "count": n}
                  for k, n in _tally(rows, "type_key")],
        "pve_users": [{"key": k, "count": n} for k, n in _tally(rows, "pve_user")],
        "nodes": [{"key": k, "count": n} for k, n in _tally(rows, "node")],
    }


def _tally(rows: list[dict], field: str) -> list[tuple[str, int]]:
    """某一栏的条数，按条数从多到少；空值不进候选（画一条空选项没人点得中）。"""
    out: dict[str, int] = {}
    for r in rows:
        value = r.get(field)
        if value:
            out[value] = out.get(value, 0) + 1
    return sorted(out.items(), key=lambda kv: (-kv[1], str(kv[0])))


@router.get("/pve-tasks/export")
def export_pve_tasks(
    date_from: str = Query(alias="from", description="起始时刻，YYYY-MM-DD HH:MM:SS"),
    date_to: str = Query(alias="to", description="截止时刻（含这一秒），YYYY-MM-DD HH:MM:SS"),
    types: str | None = Query(default=None),
    source: str | None = Query(default=None),
    state: str = Query(default="all"),
    pve_user: str | None = Query(default=None),
    node: str | None = Query(default=None),
    vmid: int | None = Query(default=None, ge=0),
    q: str | None = Query(default=None),
    format: str = Query(default="csv", description="csv = 十三栏表格；log = 与平台审计同款的纯文本"),
    refresh: bool = False,
    user: dict = Depends(current_user),
):
    """PVE 操作记录导出：与列表同一只 `_filters` + `_keep`，读同一份 60 秒快照。

    这条出口**只出 PVE 的行**，一行 `vm_change_logs` 都不掺（设计说明 §11.2）；平台审计那
    一份走 `/api/audit/export`，两边各导各的。PVE 的数据不落库，所以这一页导出的内容
    就是「刚才从管理口读到的那一批」，抬头把采集时刻与没读到的数据源都写清楚——
    §13.8 那条：读不到要显形，不许冒充「那段时间没有操作」。
    """
    if format not in ("csv", "log"):
        raise HTTPException(status_code=422, detail="导出格式只有 CSV 和纯文本两种")
    f = _filters(types, source, state, pve_user, node, vmid, q)
    since, until = _epoch_window(date_from, date_to)
    lo, hi = _window(date_from, date_to)
    rows, sources, truncated, stamp, _ = _cached((since, until), refresh)
    kept = [r for r in rows if _keep(r, f)]
    if len(kept) > MAX_EXPORT:
        raise HTTPException(
            status_code=422,
            detail=f"这一段有 {len(kept)} 条，超过单次 {MAX_EXPORT} 条的上限，"
                   "请缩小时间范围或只选部分类型")
    failed = [s for s in sources if not s["ok"]]
    log.info("pve_task_export window=%s~%s format=%s row_count=%d unread_sources=%d by=%s",
             date_from, date_to, format, len(kept), len(failed), user["username"])

    src_label = "全部" if not f["sources"] else " / ".join(
        str(s) for s in sorted(f["sources"]))
    # 与平台审计那份出口同一条规矩：导出是一次「用户操作」，记结论不记内容。
    # PVE 那批行不落库，所以这一行也就是「谁在什么时候把刚才读到的那一批带出了平台」。
    with session() as conn:
        with conn.cursor() as cur:
            oplog.log_export(cur, user=user, what="PVE 操作记录", rows=len(kept),
                             detail={"时间范围": f"{date_from} ~ {date_to}",
                                     "数据源": src_label,
                                     "格式": "CSV" if format == "csv" else "纯文本"})
    if format == "csv":
        buf = io.StringIO()
        # 行分隔只由 csv 写那一份 CRLF，不再整串替换（替换会把 \n 顶成 \r\r\n，Excel 多空行）
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(CSV_HEADER)
        for r in kept:
            writer.writerow(_csv_row(r))
        body = _BOM + buf.getvalue()
        fname, media = f"assetrealm_PVE操作记录_{lo:%Y%m%dT%H%M%S}-{hi:%Y%m%dT%H%M%S}.csv", \
            "text/csv; charset=utf-8"
    else:
        # 两处"这一批不是全部"都得在正文前面说清楚，否则读的人会把缺的那一段当成没有
        notes = ([f"注意：以下数据源本次没读到，那一部分不在上面的清单里，不代表没有操作记录："]
                 + [f"  - {s['source_host_name']} / {s['node'] or '（整台）'}：{s['error']}"
                    for s in failed]) if failed else []
        if truncated:
            notes.append("注意：单节点读取有条数上限，这一批可能被截断。")
        body = _BOM + "\r\n".join([
            "资界 AssetRealm PVE 操作记录（外部数据源，即时拉取，平台不保存）",
            f"导出时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())}",
            f"时间范围：{date_from} ~ {date_to}",
            f"数据源：{src_label}",
            f"采集于：{stamp}",
            f"共 {len(kept)} 条",
            *notes,
            "-" * 72,
            *[_line(r) for r in kept],
        ]) + "\r\n"
        fname, media = f"assetrealm_PVE操作记录_{lo:%Y%m%dT%H%M%S}-{hi:%Y%m%dT%H%M%S}.log", \
            "text/plain; charset=utf-8"
    return Response(
        content=body,
        media_type=media,
        headers={"Content-Disposition":
                 f"attachment; filename=\"pve-tasks.{format}\";"
                 f" filename*=UTF-8''{quote(fname)}"},
    )


# 十三栏都是 PVE 自己给的那几样，不套平台审计的分类体系（§10.3「不要为了匹配平台审计表格
# 而丢弃 PVE 原始信息」）：`状态原文` 就是 PVE 的 status 那一串，成功恒为 `OK`，
# 失败则是整句原文——截成"失败"两个字就把追查用的东西丢了。
CSV_HEADER = ["开始时间", "结束时间", "耗时(秒)", "数据源", "节点", "操作类型", "操作说明",
              "VMID", "台账名称", "PVE 操作者", "结果", "状态原文", "UPID"]

_STATE_TEXT = {"ok": "成功", "failed": "失败", "running": "进行中"}


def _csv_row(r: dict) -> list[str]:
    return [r["started_at"] or "-", r["ended_at"] or "-",
            "-" if r["duration_sec"] is None else str(r["duration_sec"]),
            r["source_host_name"], r["node"], r["type_key"] or "-",
            r["type_label"] or "-", "-" if r["vmid"] is None else str(r["vmid"]),
            r["vm_name"] or "台账未登记", r["pve_user"] or "未知",
            _STATE_TEXT.get(r["state"], r["state"]), r["status"] or "-", r["upid"]]


def _line(r: dict) -> str:
    """一行一条：开始 | 结束 | 数据源/节点 | 说明(键) | VMID 台账名 | 操作者 | 结果 | 状态原文。"""
    obj = ("-" if r["vmid"] is None else f"#{r['vmid']} {r['vm_name'] or '台账未登记'}")
    kind = f"{r['type_label']}" + (f"（{r['type_key']}）" if r['type_key'] else "")
    return " | ".join([
        r["started_at"] or "-", r["ended_at"] or "-",
        f"{r['source_host_name']} / {r['node']}", kind, obj,
        r["pve_user"] or "未知", _STATE_TEXT.get(r["state"], r["state"]),
        r["status"] or "-",
    ])

