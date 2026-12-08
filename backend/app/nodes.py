"""
物理机面板接口：GET /api/nodes —— 现读各数据源的节点指标。

规则一：**指标一律现读、不存**。对 MySQL 只发 SELECT，对 PVE 只发 GET（外加
`pveclient` 换票据的那一次 POST——第一百一十四轮起票据在内存里复用，一轮面板通常
一个 POST 都不发），既不回写 `pve_hosts` 的连接状态，也不建历史表。
用户的口径是"物理机面板不许对真实环境执行任何写操作"，所以面板上每一个百分比都是
此刻从管理口读回来的，不是上一轮存在库里的结论。这条纪律只有一个例外，写在最后。

规则二：读不到就说是读不到。取数层给 None 的字段，界面一律标"数据源未读到"，
不补 0、不拿相近字段顶替（SMBIOS 整机型号与网卡速率 PVE 的只读 API 也没有，
这两栏改由 SSH 读 sysfs 补，见下面的例外；RAID 与内存类型 DDR 几代/ECC 两栏
本来要 root 读 dmidecode，用户直接把栏位砍了，所以界面里再也没有这两栏）。

规则三：一台机器要靠 (数据源, 节点) 两个值认。现场两个数据源的节点同名（都叫
example-node），只拿节点名当键会撞在一起——这和台账按 VMID 聚合必须带 source_host_id
是同一条纪律。

调用链（每个在线节点 6 个 GET；耗时看管理口当时的负载，两个数据源并行现读实测 1.6s~5.2s
都有过，命中缓存 0.1s 量级——所以这一页的等待是"真读"的代价，不是接口卡住）：
  /api2/json/nodes                     节点清单，顺带给 cpu/mem/disk/uptime
  /api2/json/nodes/{n}/status          CPU 型号核数、内存、swap、系统盘、负载、版本
  /api2/json/nodes/{n}/storage         逐存储池容量（面板按池列，不相加）
  /api2/json/nodes/{n}/rrddata?timeframe=hour   近 1 分钟均值：收发速率
  /api2/json/nodes/{n}/rrddata?timeframe=day    24h CPU 曲线，30 分钟一档
  /api2/json/nodes/{n}/network         网口名与 up/down
  —— 以上给不出的两栏另走一条 SSH：`hwprobe.py` 读 sysfs，见「例外」

60 秒进程内缓存：一次进页要发「数据源数 × 6」个请求，两个人同时打开、或者用户在
页面上连点刷新，不该把他的管理口打爆。缓存只在内存里，重启即空；`?refresh=1`
绕开缓存重读，返回的 `from_cache` 说明这一次到底是现读的还是缓存里那份快照。

第一百一十四轮按实测耗时（一轮 9.6~14.6 秒）加了三件事，一条 GET 都没多发明：
  · 数据源并行度改成按实际台数走，不再压到 4——第 5 台原先要空等 3~6 秒才起跑，
    而整页等的正是它；
  · **单飞**：同一时刻只跑一轮采集。撞进来的请求拿三分钟内的旧快照直接回答，没有旧快照
    就等这一轮的结果——11-24 日志里两个冷请求各发一整轮（10 秒差）的情形不再出现；
  · PVE 票据复用，见 `pveclient.py`，省掉每轮一次带口令的换票 POST（平时 0.3~1.0 秒，
    管理口忙时到过 5.8 秒）。
`from_cache` 照旧随每行下发，卡片上的采样时刻就是那一行自己的时刻，界面不为缓存另加提示。

已停用的数据源不采（库里 status='disabled' 直接过滤）；未验证的照采——采集本身
是只读的，读到什么就是什么，读不通就把原因写在那一张卡上。

例外一条，是第三十八轮加进来的：整机型号与网卡速率不在 PVE 的只读 API 里，只能登录
主机读 sysfs（`app/hwprobe.py`）。所以这一条接口现在会做两件事之外的动作——发起一次
SSH（只跑白名单里的三条 `cat`，不提权、不执行任何写命令），并为此落一条
`hw_probe_logs` 留痕。除此之外对 MySQL 依然只有 SELECT，对 PVE 依然只有 GET。

例外还有一条，是第一百零五轮加进来的：**「关注存储」那份清单落 `node_storage_focus`**。
它先前住在浏览器 localStorage 里，换个浏览器或清一次缓存就得重设（用户的原话）。
注意这张表存的不是指标——CPU、内存、存储池的容量与状态照旧一个字节都不落库，
每一轮仍是现读；落库的只有"这个人希望拿哪几个池子做对比"这一份展示选择，
而且按用户点的「不用区分用户」做成全站共用一份。读写走
`GET|PUT /api/nodes/storage-focus`，与 `/nodes` 那两条互不相干：打开面板不必等它，
它也不触发任何一次 SSH。
"""
from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from . import hwprobe, oplog, pveclient, secrets_box
from .config import settings
from .db import session
from .deps import current_user
from .logger import get_logger

log = get_logger("nodes")

router = APIRouter(tags=["物理机"])

# 快照缓存在内存里：{新鲜到期时刻, 采集完成时刻, 结论}，锁保护是因为线程池里也可能同时来取
_TTL_SEC = 60
# 第一百一十四轮：撞上一轮采集正在跑时，允许多旧的快照出来兜一下。三分钟是掐着
# 「一轮实测 9~15 秒、人离开页面再回来通常在这之内」定的——再旧就不拿来当本轮结论了，
# 让人等这一轮跑完，也不能骗他。
_STALE_MAX_SEC = 180.0
# 等别人那一轮的天花板：比最坏一轮（现场实测 14.6 秒）留足余量，等不到就自己采
_WAIT_SEC = 30.0
_cache_lock = threading.Lock()
_cache: tuple[float, float, list["NodeOut"]] | None = None
# 单飞：同一时刻只让一轮采集在跑。抢不到锁的请求要么拿旧快照走人，要么等这一轮的结果
# ——两个冷请求各发一轮（5 次带口令 SSH + 35 个 GET）在 11-24 的日志里抓到过实锤。
# 这一枚非 None 就表示"有人在采"，跑完 set 再置回 None；赋值全在 _cache_lock 里。
_flight_done: threading.Event | None = None


class StoragePoolOut(BaseModel):
    name: str
    stype: str
    content: str
    total_bytes: int
    used_bytes: int
    avail_bytes: int
    active: bool
    enabled: bool


class NicOut(BaseModel):
    iface: str
    ntype: str
    active: bool


class HwNicOut(BaseModel):
    """一个物理口的链路结论。speed_mbps 为 None = 这个口读不出速率（现场多为没插线）。"""
    iface: str
    up: bool
    speed_mbps: int | None


class NodeOut(BaseModel):
    # 数据源侧的身份：节点名会跨集群重复，展示与 React key 都要靠这一对
    source_host_id: int
    source_host_name: str
    api_addr: str
    host_status: str        # pve_hosts.status 四态，采不到时也照样给得出
    from_cache: bool
    collected_at: str       # 本次快照的读取时刻（北京时间，秒）
    node: str | None
    node_status: str
    pve_version: str | None
    kernel: str | None
    cpu_model: str | None
    cpu_sockets: int | None
    cpu_cores: int | None
    cpu_threads: int | None
    cpu_mhz: str | None
    cpu_pct: float | None
    loadavg: list[float] | None
    mem_used: int | None
    mem_total: int | None
    swap_used: int | None
    swap_total: int | None
    rootfs_used: int | None
    rootfs_total: int | None
    uptime_sec: int | None
    netin_bps: float | None     # 近 1 分钟均值，单位 Mbps
    netout_bps: float | None
    cpu_history: list[float]
    storages: list[StoragePoolOut]
    nics: list[NicOut]
    rrd_time: int | None
    error: str | None
    # 以下三项来自 SSH 读 sysfs，不走 PVE 接口，因此失败原因单独一条，
    # 绝不写进上面的 error——那条会让这一台被顶部聚合整台剔除
    hw_model: str | None = None
    hw_links: list[HwNicOut] = []
    hw_error: str | None = None


def _to_out(m: pveclient.NodeMetrics, host_status: str, collected_at: str,
            from_cache: bool, facts: hwprobe.HwFacts | None = None,
            hw_error: str | None = None) -> NodeOut:
    out = NodeOut(**asdict(m), host_status=host_status, collected_at=collected_at,
                  from_cache=from_cache, hw_error=hw_error)
    if facts is not None:
        out.hw_model = facts.model
        # 物理口只认 PVE /network 里的物理网卡：现场 8.4.0 给的是 `type=eth`（旧版叫 nic），
        # `vmbr0` 这类 bridge 一律排除——/sys/class/net 会把 tap*/fw*/vmbr0/lo 一并列出，而
        # PVE 给这些虚拟设备一律画成 speed=10000，那不是线速
        physical = {n.iface for n in m.nics if n.ntype in ("eth", "nic")}
        out.hw_links = [
            HwNicOut(iface=l.iface, up=l.operstate == "up", speed_mbps=l.speed_mbps)
            for l in facts.links if l.iface in physical
        ]
    return out


def _failed_host_out(h: dict, error: str, collected_at: str) -> NodeOut:
    """整台数据源读不通：仍出一条卡片，节点栏空着，原因写清楚。

    这里的 node 是 None 而不是假名字——把"读不到节点清单"画成一台叫 `-` 的在线节点，
    比画成一张明确的失败卡片更容易骗过人。
    """
    return NodeOut(
        source_host_id=h["id"], source_host_name=h["name"], api_addr=h["api_addr"],
        host_status=h["status"], from_cache=False, collected_at=collected_at,
        node=None, node_status="unknown", pve_version=h["pve_version"], kernel=None,
        cpu_model=None, cpu_sockets=None, cpu_cores=None, cpu_threads=None, cpu_mhz=None,
        cpu_pct=None, loadavg=None, mem_used=None, mem_total=None, swap_used=None,
        swap_total=None, rootfs_used=None, rootfs_total=None, uptime_sec=None,
        netin_bps=None, netout_bps=None, cpu_history=[], storages=[], nics=[],
        rrd_time=None, error=error,
    )


def _host_rows() -> list[dict]:
    """取要采集的数据源，连带解出明文密码——只在这一条链路的内存里待一会儿。"""
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, name, api_addr, port, realm, account, ssh_host_key_fp, status, "
                "pve_version, password_enc FROM pve_hosts WHERE status <> 'disabled' ORDER BY id"
            )
            return list(cur.fetchall())


def invalidate_snapshot() -> None:
    """让下一次 `/nodes` 必须现读（第一百零九轮）。

    主机密钥指纹刚建档或刚换过时用：那份 60 秒快照说的"未采集""密钥不符"在那一刻已经
    不成立了，留着它就是把一句过期结论再展示一分钟。不主动重采——`/nodes` 一跑就是一轮
    SSH，重采由打开页面那一下自己去付。
    单飞那一轮（第一百一十四轮）也一起清掉：清的是"结论"，不是"有人在跑"这件事，
    正在跑的那一轮跑完照样会把它的结果写回来。
    """
    global _cache
    with _cache_lock:
        _cache = None


def _hw_facts_for_host(h: dict, addr: str, pwd: str,
                       operator: str) -> tuple[hwprobe.HwFacts | None, str | None]:
    """SSH 读整机型号与网口链路，并为此落一条 hw_probe_logs。

    只对库里登记了指纹的数据源才连（`pve_hosts.ssh_host_key_fp`，迁移 0052）：这条链路上要发
    口令，对端身份没验过就不发。指纹在接入数据源时握手建档，换过密钥要在数据源页显式接受。
    读不到就返回 (None, 原因)，界面上那两栏写"数据源未读到"，绝不牵连 PVE 侧的指标。
    现场 7 台都是单节点集群，所以 api_addr 就是这台物理机本体；多节点集群时这个地址只
    对应其中一台，届时得改成按节点取址，别把一台的型号显示成整个集群的。
    """
    if not settings.ssh_enabled:
        return None, "硬件采集通道已关闭（SSH_ENABLED=0）"
    fingerprint = h.get("ssh_host_key_fp")
    if not fingerprint:
        return None, "该数据源未登记主机密钥指纹，未采集"

    facts: hwprobe.HwFacts | None = None
    error: str | None = None
    try:
        facts = hwprobe.probe(addr, h["account"], pwd, fingerprint, settings.ssh_port)
    except hwprobe.HwProbeError as e:
        error = str(e)
    except Exception as e:  # noqa: BLE001 - SSH 通道的意外异常也只落在那两栏上
        log.exception("hw_probe_error host=%s", h["name"])
        error = f"采集异常：{type(e).__name__}"
    _log_hw_probe(h["id"], addr, h["account"], operator, facts, error)
    return facts, error


def _log_hw_probe(host_id: int, addr: str, account: str, operator: str,
                  facts: hwprobe.HwFacts | None, error: str | None) -> None:
    """每次 SSH 采集落一条留痕：谁点的、连的哪个地址、读到还是失败、失败为什么。

    detail 里只有链路结论或失败原因——口令既不进这张表，也不进日志。
    写失败不拖垮采集：指标照常出，缺的那两栏自己会说"未读到"。
    """
    detail = ({"links": [{"iface": l.iface, "operstate": l.operstate,
                          "speed_mbps": l.speed_mbps} for l in facts.links]}
              if facts else {"error": error})
    try:
        with session() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO hw_probe_logs (source_host_id, api_addr, account, operator, "
                    "ok, model, detail, occurred_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())",
                    (host_id, addr, account, operator, 1 if facts else 0,
                     facts.model if facts else None,
                     json.dumps(detail, ensure_ascii=False)),
                )
    except Exception:  # noqa: BLE001
        log.warning("hw_probe_log_write_failed host_id=%s addr=%s", host_id, addr, exc_info=True)


def _collect_host(h: dict, collected_at: str, user: dict) -> list[NodeOut]:
    """一个数据源一条链路。任何失败都收敛成一条卡片上的原因，不外抛给整页。

    SSH 那一路与 PVE 的 6 个 GET 并发跑：实测一次 SSH 采集约 0.7~1.0 秒（连接+认证占大头，
    第一百一十六轮把三段读取并成了一次往返），串在指标后面等于给整页再加一秒，
    而它俩本来互不依赖。硬件失败只让那两栏空着，
    不会写进 `error`——那条会让这一台被顶部聚合整台剔除。
    """
    pwd = secrets_box.decrypt_password(h.pop("password_enc"))
    addr = pveclient.normalize_addr(h["api_addr"])
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="hw") as hw_pool:
        hw_future = hw_pool.submit(_hw_facts_for_host, h, addr, pwd, user["username"])
        try:
            metrics = pveclient.fetch_node_metrics(
                h["api_addr"], h["port"], h["realm"], h["account"], pwd,
                h["id"], h["name"],
            )
        except pveclient.PveError as e:
            log.warning("source_metrics_failed source=%s err=%s", h["name"], e)
            return [_failed_host_out(h, str(e), collected_at)]
        except Exception as e:  # noqa: BLE001 - 一条链路异常不该拖垮整页
            log.exception("source_metrics_error source=%s", h["name"])
            return [_failed_host_out(h, f"采集异常：{type(e).__name__}", collected_at)]
        facts, hw_error = hw_future.result()
    if sum(1 for m in metrics if m.node) > 1:
        # 多节点集群：SSH 连的这一个地址只是其中一台，把它的型号盖到整个集群头上是假话。
        # 现场 7 台都是单节点，所以这条分支平时走不到。
        facts, hw_error = None, "该数据源是多节点集群，登录地址只对应其中一台，未归属到节点"
    return [_to_out(m, h["status"], collected_at, False, facts, hw_error) for m in metrics]


def _snapshot(user: dict) -> list[NodeOut]:
    """并行采所有可用数据源；返回顺序按数据源 id、节点清单原序，稳定可对照。

    第一百一十四轮把并行度从 `min(4, 台数)` 改成按实际台数：现场 5 个数据源，排在第二波
    的那一台实测 SSH 要到 +3.3~+5.8 秒才起跑，而整页等的是最慢那台收尾——9.8 秒里有
    3.5 秒是排队排出来的，不是管理口读出来的。
    """
    hosts = _host_rows()
    if not hosts:
        return []
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    if len(hosts) == 1:
        return _collect_host(hosts[0], stamp, user)
    with ThreadPoolExecutor(max_workers=len(hosts), thread_name_prefix="node") as pool:
        results = list(pool.map(lambda h: _collect_host(h, stamp, user), hosts))
    return [row for group in results for row in group]


def _claim_flight() -> threading.Event | None:
    """抢这一轮的采集权：抢到返回 None，抢不到返回那一轮的完成信号去等。"""
    global _flight_done
    with _cache_lock:
        if _flight_done is not None:
            return _flight_done
        _flight_done = threading.Event()
        return None


def _release_flight() -> None:
    """收尾。先写缓存再放行等待者——顺序反了等待者就会拿到上一轮的旧结论。"""
    global _flight_done
    with _cache_lock:
        done, _flight_done = _flight_done, None
    if done is not None:
        done.set()


def _as_snapshot(rows: list["NodeOut"], age: float, user: dict, why: str) -> list[NodeOut]:
    """把内存里那份快照当作本轮答复交出去，如实打上 `from_cache`。

    卡片上的采样时刻走的是各行自己的 `collected_at`，所以这一份显示的就是它自己的时刻，
    不冒充本轮现读；按用户第一百一十四轮的口径，界面上不再为"命中缓存"另加提示。
    """
    log.info("node_snapshot_served reason=%s age_sec=%.0f row_count=%d user=%s",
             why, age, len(rows), user["username"])
    return [r.model_copy(update={"from_cache": True}) for r in rows]


@router.get("/nodes", response_model=list[NodeOut])
def list_nodes(refresh: bool = False, user: dict = Depends(current_user)):
    """物理机面板：每个在线节点一条；指标全部现读，除 SSH 采集留痕外对库零写入。

    留痕只在真的走了一次 SSH 的那一轮写：命中缓存的那一轮既不发 GET 也不登 SSH。

    第一百一十四轮加了单飞：同一时刻只跑一轮采集。撞进来的请求——没带 refresh 且手头快照
    不超过三分钟——直接用那份旧快照回答（`from_cache=true`，采样时刻照实），否则等这一轮
    跑完取它的结果。`refresh=1` 从不吃旧快照，但也不另开一轮：正在跑的这一轮对它来说
    就是"现在"，重发一遍只是把管理口再撞一次。
    """
    global _cache
    now = time.monotonic()
    with _cache_lock:
        snap = _cache
    if snap and not refresh and snap[0] > now:
        return _as_snapshot(snap[2], now - snap[1], user, "cache_hit")

    claimed = _claim_flight() is None
    if not claimed:
        with _cache_lock:
            snap = _cache
        if snap and not refresh and now - snap[1] <= _STALE_MAX_SEC:
            return _as_snapshot(snap[2], now - snap[1], user, "collection_in_progress_stale_fallback")
        done = _flight_done
        if done is not None:
            log.info("node_snapshot_wait user=%s snapshot_age_sec=%s", user["username"],
                     f"{now - snap[1]:.0f}" if snap else "none")
            done.wait(_WAIT_SEC)
            with _cache_lock:
                snap = _cache
            if snap:
                return _as_snapshot(snap[2], time.monotonic() - snap[1], user,
                                    "joined_in_flight_collection")

    try:
        rows = _snapshot(user)
        stamp = time.monotonic()
        with _cache_lock:
            _cache = (stamp + _TTL_SEC, stamp, rows)
        log.info("node_snapshot_collected row_count=%d user=%s", len(rows), user["username"])
        return rows
    finally:
        if claimed:
            _release_flight()


# ---------------------------------------------------------------------------
# 关注存储（第一百零五轮）：这份清单原先住在浏览器 localStorage 里，换个浏览器、
# 清一次缓存就没了，重设一遍。用户点名「不用区分用户」，所以它是**全站共用一份**的
# 面板展示口径，不是个人偏好（个人偏好在 user_preferences，那张表按人分行）。
# 存的只有"拿哪几个池子做对比"，指标照旧现读、一个字节不落库。
# ---------------------------------------------------------------------------

# 一台主机最多关注几个池子：面板那一栏横向摆开，现场一个节点上的存储池个位数
_FOCUS_MAX_POOLS = 32
# PVE 的节点名与 storage id 同一套合法字符（字母数字打头，后面可带 - _ .），长度封顶 64。
# 认不了的一律拒，不写进库——写进去就是一行谁也不认得的孤儿，页面还照样读它。
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")


def _focus_key(source_host_id: int, node: str) -> str:
    """机器身份 → 页面用的那一枚键。与 `frontend/lib/nodes.ts::nodeKey` 同一对值。"""
    return f"{source_host_id}/{node}"


def _focus_rows(cur) -> dict[str, list[str]]:
    """读全表并逐行认形状。坏行只跳过、不动库里的历史值（与 preferences 同一做法）：
    这一栏读不出顶多回到自动选择，让整个面板 500 才是真麻烦。"""
    cur.execute("SELECT source_host_id, node, storage_names FROM node_storage_focus "
                "ORDER BY source_host_id, node")
    out: dict[str, list[str]] = {}
    for row in cur.fetchall():
        raw = row["storage_names"]
        try:
            names = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
        except (ValueError, TypeError):
            log.warning("storage_focus_row_parse_failed source_host_id=%s node=%s",
                        row["source_host_id"], row["node"])
            continue
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            log.warning("storage_focus_row_shape_invalid source_host_id=%s node=%s",
                        row["source_host_id"], row["node"])
            continue
        out[_focus_key(row["source_host_id"], row["node"])] = list(dict.fromkeys(names))
    return out


class StorageFocusIn(BaseModel):
    """整体覆盖一台主机的关注清单。`storages` 必须出现：null = 恢复自动选择，
    `[]` = 明确一个都不关注，省略这一栏 = 请求本身不合法（422），不许当成"顺带重置"。"""
    model_config = ConfigDict(extra="forbid")

    source_host_id: int
    node: str
    # 默认值只为把"没带这一栏"交给下面那只校验器，好说中文；语义上它是必填的
    storages: list[str] | None = None

    @model_validator(mode="after")
    def _storages_must_appear(self) -> "StorageFocusIn":
        if "storages" not in self.model_fields_set:
            raise ValueError("请求里要带 storages 这一栏：null = 恢复自动选择，[] = 一个都不关注")
        return self

    @field_validator("node")
    @classmethod
    def _node_shape(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError("节点名不合法，这里只认数据源给出的节点名")
        return v

    @field_validator("storages")
    @classmethod
    def _pool_shape(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        if len(v) > _FOCUS_MAX_POOLS:
            raise ValueError(f"一台主机最多关注 {_FOCUS_MAX_POOLS} 个存储池")
        for name in v:
            if not isinstance(name, str) or not _NAME_RE.match(name):
                raise ValueError("存储池名称不合法，这里只认数据源给出的存储 id")
        return list(dict.fromkeys(v))


@router.get("/nodes/storage-focus")
def get_storage_focus(user: dict = Depends(current_user)) -> dict[str, list[str]]:
    """面板各主机关注的存储池，键是 `<数据源 id>/<节点名>`。

    没配过的主机不在结果里——那一台走自动选择（已启用、已激活且支持虚拟磁盘的池子），
    这份判据在前端 `lib/physical-host-view.ts::watchedNames`，后端不复制第二份。
    """
    with session() as conn:
        with conn.cursor() as cur:
            return _focus_rows(cur)


@router.put("/nodes/storage-focus")
def put_storage_focus(req: StorageFocusIn,
                      user: dict = Depends(current_user)) -> dict[str, list[str]]:
    """保存一台主机的关注清单。数据源不存在就 404，不为它凭空留一行。

    节点名只验形状、不对现读结果二次核对：存储池与节点清单都是现读不落库的，
    核一次就要发一轮 PVE GET 加一次 SSH，而这一栏本来就允许保留"本轮没读到"的旧关注项。
    """
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM pve_hosts WHERE id = %s", (req.source_host_id,))
            host = cur.fetchone()
            if host is None:
                raise HTTPException(status_code=404,
                                    detail=f"数据源 {req.source_host_id} 不存在，关注清单没地方存")
            if req.storages is None:
                cur.execute("DELETE FROM node_storage_focus "
                            "WHERE source_host_id = %s AND node = %s",
                            (req.source_host_id, req.node))
                action, new = "delete", "恢复自动选择"
            else:
                cur.execute(
                    "INSERT INTO node_storage_focus (source_host_id, node, storage_names) "
                    "VALUES (%s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE storage_names = VALUES(storage_names)",
                    (req.source_host_id, req.node, json.dumps(req.storages, ensure_ascii=False)),
                )
                action = "update"
                new = f"{len(req.storages)} 个存储池" if req.storages else "一个都不关注"
            # 与个人偏好同一条规矩：留痕只记"改了哪一栏、改成几档"，具体勾了哪几个池子
            # 不进审计——库里那一行 storage_names 就是答案，抄一份就是第二份真值。
            oplog.insert(cur, event_type="platform_op", object_type="pve_host",
                         action=action, field="关注存储", new=new, user=user,
                         ref=req.source_host_id, label=_focus_key(req.source_host_id, req.node))
            result = _focus_rows(cur)
    log.info("storage_focus_saved user=%s source_host_id=%s node=%s action=%s pools=%s",
             user["username"], req.source_host_id, req.node, action,
             req.storages if req.storages is not None else "cleared")
    return result

