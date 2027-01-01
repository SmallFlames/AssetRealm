"""
PVE 只读探测与清单读取：验证凭据能否读到虚拟机清单，并把清单原样取回来。

调用链（实测 198.51.101.6 / PVE 8.4.0，单节点约 0.6-1.0s，逐台读磁盘配置后约 1.5s）：
  POST /api2/json/access/ticket    账密换一次性票据（只在内存里用，不落库不外传；
                                   第一百一十四轮起按数据源复用，见 `_TicketCache`）
  GET  /api2/json/version          确认 API 可用并取版本号
  GET  /api2/json/nodes            节点清单，需要 Datacenter.Audit
  GET  /api2/json/nodes/{n}/qemu   虚拟机清单，需要 VM.Audit
  GET  /api2/json/nodes/{n}/qemu/{vmid}/config  逐台取挂载磁盘、创建时间与网卡 MAC

`fetch_inventory` 是唯一读取入口，探测（只数数）和同步（要明细）共用同一条链路，
两边的台数因此不可能对不上；探测走 `with_config=False`，不逐台发请求。qemu 清单实测
字段：vmid / name / status / cpus / maxmem / maxdisk / mem / cpu / uptime / diskread...
其中 cpus、maxmem 是配置口径（关机也照样返回），mem、cpu 是运行态——additional=1 在
只读账户下返回 400，所以台账规格一律取前者。清单里没有 template 与 IP 字段，模板机
只能按原名出现在台账里，地址要等存活检测阶段补。

创建时间（created_at_pve）只有 `/config` 里的 `creation_time` 一处来源，清单和
cluster/resources 都没有这一项，`additional=1` 又是 400。而 PVE 只在**较新版本创建**
虚拟机时才写这个字段，早年建的、克隆来的、恢复来的机器配置里根本没有——现场实测
两个数据源 40 台全部没有。所以它是"有就记、没有就空"的一栏，读不到不等于出错，
台账也不拿纳管时间去冒充它。

网卡 MAC 同样只在 `/config` 里，PVE 把它写成 `net0=virtio=BC:24:11:83:36:8F,bridge=vmbr0`
——总线名是键，没有 `mac=` 这种前缀，所以按六组十六进制找。现场实测 40 台全是单网卡且
都带 MAC。台账只存一张卡的地址，取 net 序号最小的那张当主网卡；config 读不到就留空，
不拿上一轮的值冒充本轮读到的结果，也不留 00:00:00 之类的占位。磁盘、创建时间与 MAC
住在同一个响应里，逐台读一次就够，不多发请求。

磁盘口径（这是踩过坑的地方）：清单与 status/current、cluster/resources 给出的
maxdisk 都只是**主盘/引导盘**，一台挂了三块盘的机器会少报两块（实测 vmid=102 索引
给 300G，真实挂载是 scsi0=300G + scsi1=500G + scsi2=500G = 1300G）。总容量只有
逐台读 `/config` 才拿得到，所以同步阶段必须逐台请求；config 读不通的那台回退到
索引 maxdisk 并记 warning，宁可少报也不给 0。计数时只认 scsi/sata/virtio/ide/usb
的数据盘：`media=cdrom` 挂的 ISO 也带真实 size（一个 ide2 就 +9G），`unused*` 是
已卸载的盘，efidisk0/tpmstate0 是固件状态，都不算资产容量。

只读约束：本模块只发 GET（外加换票据这一个 POST），权限不足直接判失败，
不做任何"换个写接口试试"的降级。证书不校验——PVE 管理口默认自签，
内网可达即可；`/access/users/{u}/permissions` 在 8.4 上返回 501，所以权限
只能靠"读不读得到清单"反证。

物理机指标口径（`fetch_node_metrics`，现场实测 PVE 8.4.0 单节点 6 个 GET 约 0.7s；
下面这五个由 `_read_metric_steps` 并发发出，第一百一十五轮）：
  GET /api2/json/nodes/{n}/status                      CPU 型号/核数、内存、swap、
                                                       系统盘、负载、运行时长、内核、版本
  GET /api2/json/nodes/{n}/storage                     逐存储池 total/used/avail/type
  GET /api2/json/nodes/{n}/rrddata?timeframe=hour      60 秒一档的收发速率（取最后一点）
  GET /api2/json/nodes/{n}/rrddata?timeframe=day       30 分钟一档的 24h CPU 曲线
  GET /api2/json/nodes/{n}/network                     网口名与 up/down
三个坑记在这里，免得以后再踩：
  1) 存储**不能把池子相加当总容量**——`local`（dir）与系统盘 rootfs 是同一块物理盘，
     相加就是重复计数。所以卡片主栏只画 rootfs，逐池明细原样列在详情里各说各的占比。
  2) rrddata 的 netin/netout 与 cpu 都是**区间平均值**，不是瞬时值：hour 是最近 60s 的
     均值，day 是最近 30min 的均值。界面要照实写成"近 1 分钟均值"，不许冒充实时数。
     单位按字节/秒换算成 Mbps（×8/1e6）。
  3) PVE 的 API 给不出 SMBIOS 整机型号与网卡链路速率——这两栏改由 SSH 读主机 sysfs 补
     （`app/hwprobe.py`，现场实测普通账户即可读，不用 root）；RAID 级别与盘数、内存类型
     DDR 几代/ECC 这两栏要 root 读 dmidecode，用户直接把它们从面板上砍了。取数层给不出
     的值一律是 None，由界面按"数据源未读到"明说，不编值也不拿相近字段顶替。
  4) 一次进页要发「数据源数 × 6」个 GET，所以指标类读取单请求 5 秒、每台 12 秒预算
     （台账那条 10 秒太宽：现场抓到过一次单请求 22 秒的管理口打嗝）。一台的五个子接口
     并发发出（第一百一十五轮）——串行时它们共用那 12 秒累加，连续两次打嗝就能把剩下的
     步骤整条掐掉。缺哪几栏就在卡片上点哪几栏的名，卡片带着已经读到的部分出来，
     并且这一台不参与顶部聚合——半张图混进平均值比缺栏更糟。
"""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable

import httpx

from .logger import get_logger

log = get_logger("pve")

# 探测超时：连接给 6s（跨机房抖动），单次读给 10s（大节点清单可能偏慢）
_TIMEOUT = httpx.Timeout(10.0, connect=6.0)
# 面板指标超时：一页要发「数据源数 × 6」个请求，单次 5s + 每台 12s 预算，
# 管理口打嗝时（现场抓到过一次单请求 22s）宁可少读几栏，也不把整页拖到半分钟
_METRIC_TIMEOUT = httpx.Timeout(5.0, connect=4.0)
_NODE_BUDGET_SEC = 12.0
# 与 None 分开：None 是"读不通/没权限"，_SKIPPED 是"超时或被预算掐掉"，措辞不同
_SKIPPED = object()
# 一台节点的五个可选子接口：并发发出，缺栏说明按这个次序点名（不受完成先后影响）
_METRIC_STEPS: tuple[tuple[str, str, str], ...] = (
    ("status", "整机状态", "/status"),
    ("hour", "网络流量", "/rrddata?timeframe=hour"),
    ("day", "CPU 历史曲线", "/rrddata?timeframe=day"),
    ("storage", "存储清单", "/storage"),
    ("network", "网卡清单", "/network"),
)
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_MIB = 1024 * 1024
# 数据盘总线：scsi0 / sata1 / virtio0 / ide0 / usb0；unused0、efidisk0、tpmstate0 天然不匹配
_BUS_RE = re.compile(r"^(?:scsi|sata|virtio|ide|usb)\d+$")
# size= 出现在配置串里，单位缺省为字节（PVE 一般写成 500G / 8M）
_SIZE_RE = re.compile(r"(?:^|,)size=(\d+)([KMGT])?")
# 网卡挂载项：net0 / net1…，序号最小的那张当主网卡（台账只存一个 MAC）
_NIC_RE = re.compile(r"^net(\d+)$")
# PVE 把 MAC 写成 `net0=virtio=BC:24:11:83:36:8F,bridge=vmbr0`——总线名是键，
# 所以不认 "mac=" 那种前缀，直接找六组十六进制
_MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
_UNIT = {"": 1, "K": 1024, "M": _MIB, "G": _MIB * 1024, "T": _MIB * 1024 * 1024}
# creation_time 是 unix 秒（UTC 计数），要换成北京时间再落库——连接会话已 SET
# time_zone='+08:00'，所以库里存的是不带时区的北京时间；带 tzinfo 的对象会被写成偏移串
_TZ = timezone(timedelta(hours=8))


class PveError(Exception):
    """一句能直接展示给用户的失败原因，不带堆栈。

    `status_code` 只在做票据复用时用得上：缓存里那张票撞到 401 得和"口令真的不对"分得开
    （第一百一十四轮），别的调用方照旧只读那句话。
    """

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


# 票据复用（第一百一十四轮）。两张钟：
#   _TICKET_TTL_SEC   一张票最多留多久。PVE 默认给 2 小时，这里只取一半，到点必重新换；
#   _TICKET_TRUST_SEC 这些秒内成功用过就直取，连那条验证 GET 都不发。面板的快照缓存是
#                     60 秒，所以连着翻面板的下一轮正好落在这扇门里。
_TICKET_TTL_SEC = 1800.0
_TICKET_TRUST_SEC = 120.0


class _TicketCache:
    """按 (地址, 端口, 认证域, 账号) 记一张票据，外加它换到的时刻与上次用上的时刻。

    键里没有口令：口令换了这张键照样命中，所以改口令、改账号、删数据源时必须调
    `drop_host()`，否则旧票会在 TTL 内被继续端出去——那张票代表的是旧凭据的权限。
    票据只住进程内存，不落库、不进日志、不出这台机器；重启即空。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[tuple, tuple[str, float, float]] = {}

    def get(self, key: tuple) -> str | None:
        with self._lock:
            hit = self._items.get(key)
            if hit is None or time.monotonic() - hit[1] > _TICKET_TTL_SEC:
                return None
            return hit[0]

    def needs_check(self, key: tuple) -> bool:
        with self._lock:
            hit = self._items.get(key)
            return bool(hit) and time.monotonic() - hit[2] > _TICKET_TRUST_SEC

    def put(self, key: tuple, ticket: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._items[key] = (ticket, now, now)

    def used(self, key: tuple) -> None:
        with self._lock:
            hit = self._items.get(key)
            if hit:
                self._items[key] = (hit[0], hit[1], time.monotonic())

    def drop(self, key: tuple) -> None:
        with self._lock:
            self._items.pop(key, None)

    def drop_host(self, host: str) -> int:
        """清掉某个地址上的全部票据，返回清了几张。调用方：数据源改口令 / 被删除。"""
        with self._lock:
            dead = [k for k in self._items if k[0] == host]
            for k in dead:
                self._items.pop(k, None)
            return len(dead)


_tickets = _TicketCache()


def drop_tickets(hosts: Iterable[str]) -> int:
    """数据源改口令、改账号、被删除时调用：把这些地址上的票据全清掉，返回清了几张。

    不清的后果是具体的——旧票在 TTL 内照样能读，于是"改了口令"这件事在面板上看不出来，
    而那张票代表的是旧凭据。调用方在 `pvehosts.py`。
    """
    return sum(_tickets.drop_host(normalize_addr(h)) for h in hosts)

@dataclass(frozen=True)
class ProbeResult:
    version: str
    node_count: int
    online_count: int
    vm_count: int


@dataclass(frozen=True)
class VmInfo:
    """台账要用的一条虚拟机记录，字段口径全部来自数据源，不做推断。"""
    node: str
    vmid: int
    name: str
    power_state: str    # running / stopped，PVE 的其他取值（paused 等）归到 stopped
    cpu: int
    memory_mb: int
    disk_gb: int        # 所有数据盘的合计，不是主盘
    mac: str | None = None       # 主网卡 MAC；config 没读到就是 None，不拿别的机器凑
    # PVE 侧的创建时间；老机器与克隆/恢复来的机器配置里没这一项，读不到就是 None
    created_at_pve: datetime | None = None


@dataclass(frozen=True)
class Inventory:
    version: str
    node_count: int
    online_count: int
    vms: tuple[VmInfo, ...]


def normalize_addr(raw: str) -> str:
    """剥掉误粘进来的协议头与路径；端口另有去处，所以 "IP:端口" 里的端口也摘掉。"""
    addr = _SCHEME_RE.sub("", (raw or "").strip()).split("/")[0].strip()
    if addr.count(":") == 1:  # IPv6 的多冒号不动
        addr = addr.split(":")[0]
    return addr


def _data(resp: httpx.Response) -> object:
    try:
        return resp.json().get("data")
    except (ValueError, AttributeError):
        raise PveError(f"PVE 返回了无法解析的内容（HTTP {resp.status_code}）") from None


def _fail_status(resp: httpx.Response, base: str, who: str | None = None) -> None:
    code = resp.status_code
    if code == 401:
        raise PveError(f"认证失败：账号或密码错误（{who or base}）", 401)
    if code == 403:
        raise PveError(f"权限不足：{base} 拒绝该账号访问此接口", 403)
    if code >= 500:
        raise PveError(f"PVE 接口异常（HTTP {code}）：管理口可能在重启或证书已失效")
    raise PveError(f"意外的响应（HTTP {code}）：{base} 可能不是 PVE 管理口")


def _describe(e: httpx.HTTPError, base: str) -> str:
    if isinstance(e, httpx.ConnectTimeout):
        return f"连接超时：{base} 无响应，请确认地址、端口与防火墙"
    if isinstance(e, httpx.TimeoutException):
        return f"请求超时：{base} 响应过慢，请稍后重试"
    if isinstance(e, httpx.ConnectError):
        return f"无法连接 {base}：地址不可达或端口未开放"
    if isinstance(e, httpx.RemoteProtocolError):
        return f"{base} 不是 PVE 管理口：TLS 握手后拿到的是异常响应"
    return f"PVE 接口调用失败：{type(e).__name__}"


def _int(value: object) -> int:
    """PVE 把这些字段返回成字符串或浮点，缺失时按 0（未知）处理。"""
    try:
        return int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _volume_bytes(value: object) -> int:
    """一条挂载项里的磁盘字节数；CD-ROM（挂 ISO 也带真实 size）与无 size 的一律 0。"""
    text = str(value or "")
    if "media=cdrom" in text:
        return 0
    match = _SIZE_RE.search(text)
    if not match:
        return 0
    return int(match.group(1)) * _UNIT[match.group(2) or ""]


def _attached_disk_bytes(cfg: object) -> int:
    """把一台虚拟机所有数据盘的容量加起来，就是台账要的那个数。"""
    if not isinstance(cfg, dict):
        return 0
    return sum(_volume_bytes(v) for k, v in cfg.items() if _BUS_RE.match(str(k)))


def _primary_mac(cfg: object) -> str | None:
    """主网卡（net 序号最小那张）的 MAC，统一成大写冒号分隔。整张配置里找不到网卡
    或那张卡没写 MAC 就返回 None——台账宁可空着，也不编一个地址出来。"""
    if not isinstance(cfg, dict):
        return None
    nics = sorted((int(m.group(1)), str(v)) for k, v in cfg.items()
                  if (m := _NIC_RE.match(str(k))))
    for _, value in nics:
        match = _MAC_RE.search(value)
        if match:
            return match.group(1).upper()
    return None


def _creation_time(cfg: object) -> datetime | None:
    """PVE 侧的创建时间；这个字段本来就可能不存在，所以读不到是 None，不是 0，
    拿到 0 也不当成 1970 年——那是"没有值"，不是一个时间。"""
    raw = cfg.get("creation_time") if isinstance(cfg, dict) else None
    try:
        epoch = int(raw)
        if epoch <= 0:
            return None
        return datetime.fromtimestamp(epoch, _TZ).replace(tzinfo=None)
    except (TypeError, ValueError, OSError):
        return None


def _to_vm_info(node: str, row: dict, cfg: dict | None) -> VmInfo | None:
    """把一条 qemu 清单项转成台账口径；拿不到 vmid 的行直接丢弃，不给假记录。"""
    raw = row.get("vmid")
    if raw is None:
        return None
    # 磁盘取逐台算出的挂载总量；config 没读到或算出 0 时退回索引里的 maxdisk，不给 0
    total = max(_attached_disk_bytes(cfg), _int(row.get("maxdisk")))
    return VmInfo(
        node=node,
        vmid=_int(raw),
        name=str(row.get("name") or f"vm-{_int(raw)}"),
        power_state="running" if row.get("status") == "running" else "stopped",
        cpu=_int(row.get("cpus")),
        memory_mb=_int(row.get("maxmem")) // _MIB,
        disk_gb=total // (_MIB * 1024),
        mac=_primary_mac(cfg),
        created_at_pve=_creation_time(cfg),
    )


@contextmanager
def _authed(addr: str, port: int, realm: str, account: str, password: str,
            reuse_ticket: bool = True, *, writable: bool = False):
    """换票据并挂上 Cookie，默认只读。写请求使用同一次登录签发的 CSRF 令牌与票据。

    第一百一十四轮起票据在内存里复用（`_TicketCache`）：面板一轮要发 7 个请求，换票那一次
    带口令的 POST 平时实测 0.26~1.03 秒、管理口忙时到过 5.8 秒，却不带来任何一个新指标。
    票据只住内存、不落库、不进日志；口令除了换票那一次也不参与任何请求。

    `reuse_ticket=False` 是给「测试连接」那一条链路的：那颗按钮要验的就是库里这套口令现在
    还对不对，端一张三分钟内验过的旧票出去再说"连接成功"，这句话就成了假的。
    """
    host = normalize_addr(addr)
    if not host:
        raise PveError("API 地址不能为空")
    base = f"https://{host}:{port}"
    key = (host, port, realm, account)
    cache = _tickets
    try:
        with httpx.Client(base_url=base, verify=False, timeout=_TIMEOUT) as client:
            ticket = cache.get(key) if reuse_ticket and not writable else None
            if ticket is None:
                if reuse_ticket and not writable:
                    cache.drop(key)      # 过期或作废：把那一行摘掉，别留一张死票在里头
                ticket = _fetch_ticket(client, base, key, account, realm, password)
            elif cache.needs_check(key):
                # 隔了一阵没用：先拿一条最便宜的认证 GET 问问这张票还作数，
                # 不作数就重新换——省下面那一串 GET 全部撞上 401 去报"密码不对"的假话
                if not _ticket_alive(client, ticket):
                    log.info("pve_ticket_expired host=%s account=%s@%s", base, account, realm)
                    cache.drop(key)
                    ticket = _fetch_ticket(client, base, key, account, realm, password)
            if writable and not client.headers.get("CSRFPreventionToken"):
                raise PveError("PVE 未签发写入所需的 CSRF 令牌")
            client.cookies.set("PVEAuthCookie", ticket)
            # 票据"确认可用"这个钟由下面的 `else` 打，不在这里打：这里只说明票挂上了。
            # 提前打会让一张死票每轮都被盲信 120 秒。
            yield client, base
    except PveError as e:
        # 缓存里的票被对端拒了（我们这边判它还没过期）：扔掉，下一轮重新换，
        # 免得一张死票被反复端出来。这一轮的措辞照旧由 `_fail_status` 决定。
        if e.status_code == 401:
            cache.drop(key)
        log.warning("pve_probe_failed host=%s account=%s@%s", base, account, realm)
        raise
    except httpx.HTTPError as e:
        log.warning("pve_probe_failed host=%s account=%s@%s err=%s", base, account, realm, type(e).__name__)
        raise PveError(_describe(e, base)) from None
    else:
        # 整个会话读完了都没被 401 打回来 —— 这张票确认可用，钟往前打
        cache.used(key)


def _ticket_alive(client: httpx.Client, ticket: str) -> bool:
    """这张缓存票据还能用吗。只发一条 `GET /access/user`：它不要额外权限，正文几十字节。

    判得保守——只有明确被拒（401/403）才算死。网络抖动、5xx 一律当作"这张票没问题，
    后面的请求自己会说"，不因一次探测失败就重发口令。
    """
    client.cookies.set("PVEAuthCookie", ticket)
    try:
        resp = client.get("/api2/json/access/user", timeout=_METRIC_TIMEOUT)
    except httpx.HTTPError:
        return True
    return resp.status_code not in (401, 403)


def _fetch_ticket(client: httpx.Client, base: str, key: tuple, account: str, realm: str,
                  password: str) -> str:
    """带口令换一张新票并放进缓存。失败原因与改动前一字不差。"""
    resp = client.post(
        "/api2/json/access/ticket",
        data={"username": f"{account}@{realm}", "password": password},
    )
    if resp.status_code != 200:
        _fail_status(resp, base, who=f"{account}@{realm}")
    data = _data(resp) or {}
    ticket = data.get("ticket")
    if data.get("CSRFPreventionToken"):
        client.headers["CSRFPreventionToken"] = data["CSRFPreventionToken"]
    if not ticket:
        raise PveError("PVE 未返回票据，请确认账号未被锁定")
    _tickets.put(key, ticket)
    log.info("pve_ticket_issued host=%s account=%s@%s", base, account, realm)
    return ticket


def _read_config(client: httpx.Client, node: str, vmid: int) -> dict | None:
    """逐台读虚拟机配置：磁盘总量与创建时间都在这一个响应里。读不到返回 None，
    让上层磁盘退回索引 maxdisk、创建时间留空，不把一台机器判成 0 或判成没建。"""
    resp = client.get(f"/api2/json/nodes/{node}/qemu/{vmid}/config")
    if resp.status_code != 200:
        log.warning("vm_config_read_failed node=%s vmid=%s http_status=%s", node, vmid, resp.status_code)
        return None
    try:
        cfg = resp.json().get("data")
    except ValueError:
        log.warning("vm_config_parse_failed node=%s vmid=%s", node, vmid)
        return None
    return cfg if isinstance(cfg, dict) else None


def fetch_inventory(addr: str, port: int, realm: str, account: str, password: str,
                    with_config: bool = True, reuse_ticket: bool = True) -> Inventory:
    """一次登录读全量：版本 + 节点 + 每个节点的虚拟机明细。任何一步不通都抛 PveError。

    `with_config` 决定是否逐台补读配置（磁盘总量、PVE 创建时间）。同步要（台账得显示
    挂载总量，一台约 40-60ms）；连接测试不要——它只回答"这台主机连得上吗、有几台机"，
    为它发 N 个请求不值得。
    """
    with _authed(addr, port, realm, account, password, reuse_ticket=reuse_ticket) as (client, base):
        ver = client.get("/api2/json/version")
        if ver.status_code != 200:
            _fail_status(ver, base)
        version = str((_data(ver) or {}).get("version") or "未知")

        nodes_resp = client.get("/api2/json/nodes")
        if nodes_resp.status_code == 403:
            raise PveError(f"能登录但读不到节点清单（PVE {version}）：请授予 Datacenter.Audit")
        if nodes_resp.status_code != 200:
            _fail_status(nodes_resp, base)
        rows = _data(nodes_resp) or []
        node_names = tuple(str(r["node"]) for r in rows if r.get("node"))
        online = sum(1 for r in rows if r.get("status") == "online")
        if not node_names:
            raise PveError(f"认证成功，但该账号名下看不到任何节点（PVE {version}）")

        collected: list[VmInfo] = []
        for node in node_names:
            qemu = client.get(f"/api2/json/nodes/{node}/qemu")
            if qemu.status_code == 403:
                raise PveError(
                    f"能登录但读不到「{node}」的虚拟机清单（PVE {version}）：请授予 VM.Audit"
                )
            if qemu.status_code != 200:
                _fail_status(qemu, base)
            for item in _data(qemu) or []:
                cfg = None
                if with_config and item.get("vmid") is not None:
                    cfg = _read_config(client, node, _int(item["vmid"]))
                info = _to_vm_info(node, item, cfg)
                if info:
                    collected.append(info)

        log.info("pve_inventory_fetched host=%s version=%s node_count=%d online_count=%d "
                 "vm_count=%d with_config=%s account=%s@%s",
                 base, version, len(node_names), online, len(collected),
                 with_config, account, realm)
        return Inventory(version=version, node_count=len(node_names),
                         online_count=online, vms=tuple(collected))


def probe(addr: str, port: int, realm: str, account: str, password: str) -> ProbeResult:
    """连接测试用：只关心版本与台数，明细读完即弃，也不逐台追读配置。

    `reuse_ticket=False`：这颗按钮答的是"库里这套口令现在还管用吗"，端一张内存里的旧票去连，
    口令错了也会报连接成功。所以这一条永远重新换票，代价是那一次带口令的 POST。
    """
    inv = fetch_inventory(addr, port, realm, account, password, with_config=False,
                          reuse_ticket=False)
    return ProbeResult(version=inv.version, node_count=inv.node_count,
                       online_count=inv.online_count, vm_count=len(inv.vms))


# ------------------------------------------------------------------ 物理机指标


@dataclass(frozen=True)
class StoragePool:
    """一个存储池的容量口径。逐池各说各的话，不合计（local 与系统盘是同一块物理盘）。"""
    name: str
    stype: str            # dir / lvmthin / nfs / zfs ...
    content: str          # PVE 声明的用途：images,backup,iso...
    total_bytes: int
    used_bytes: int
    avail_bytes: int
    active: bool          # 0/1：这轮没读到容量就是 False
    enabled: bool


@dataclass(frozen=True)
class NicPort:
    """节点上的一个网口。PVE 只给名字、类型与 up/down，速率与厂商型号 API 里没有。"""
    iface: str
    ntype: str
    active: bool


@dataclass(frozen=True)
class NodeMetrics:
    """物理机面板的一张卡：一个数据源里的一个节点。

    节点名在集群之间会重复（现场两个数据源都叫 node-01），所以标识一台机器要靠
    (source_host_id, node) 这一对，光 node 不能当键。
    数值字段一律"读到才算"：读不到的是 None，不是 0——把没采到画成 0% 使用率，
    比留白更误导人。
    """
    source_host_id: int
    source_host_name: str     # 数据源展示名（PVE-6），用来区分同名节点
    api_addr: str
    node: str | None
    node_status: str          # online / offline / unknown
    pve_version: str | None
    kernel: str | None
    cpu_model: str | None
    cpu_sockets: int | None
    cpu_cores: int | None
    cpu_threads: int | None
    cpu_mhz: str | None
    cpu_pct: float | None
    loadavg: tuple[float, float, float] | None
    mem_used: int | None
    mem_total: int | None
    swap_used: int | None
    swap_total: int | None
    rootfs_used: int | None
    rootfs_total: int | None
    uptime_sec: int | None
    netin_bps: float | None   # 近 1 分钟均值，来自 hour 档 rrddata
    netout_bps: float | None
    cpu_history: tuple[float, ...]   # 24h 曲线（30 分钟一档），无数据时为空元组
    storages: tuple[StoragePool, ...]
    nics: tuple[NicPort, ...]
    rrd_time: int | None      # 最后一个采样点的 unix 秒，界面上"采样于"用它
    error: str | None = None  # 这一轮没读到的原因；有它就不画指标，不画半截图


def _fnum(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _opt_int(value: object) -> int | None:
    """PVE 少给一个字段是常态：少给就是 None，不当 0 处理。"""
    if value is None:
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _short_version(raw: object) -> str | None:
    """pve-manager/8.4.0/ec58e45e1bcdf2ac → 8.4.0。切不出中段就原样给回去。"""
    text = str(raw or "").strip()
    if not text:
        return None
    parts = text.split("/")
    return parts[1] if len(parts) >= 2 and parts[1] else text


def _soft_get(client: httpx.Client, path: str, node: str,
              deadline: float | None = None) -> tuple[object, str | None]:
    """可选数据源：读不到就空着手回去，不影响这一台的其他栏。

    返回 `(值, 缺栏原因)`。原因只在值确实是 `_SKIPPED` 时非空（`"超时"` / `"超出采集预算"`），
    措辞层靠它把"这一栏没读到"和"这台读不到"分开写；读不通/没权限那类返回 `(None, None)`，
    由界面按缺栏显示，不额外编一句超时。

    403 单独记一行——权限没给全（比如只给了 VM.Audit 没给 Sys.Audit）时，用户要的
    是"哪一项没授权"，不是整页报错。

    指标类接口走 `_METRIC_TIMEOUT`（5 秒）而不是台账那条 10 秒：第一百一十五轮起一台
    的五个子接口并发发，单请求 5 秒就是这一台的实际天花板（串行时它们共用一台 12 秒的
    累加预算，管理口连续打嗝两次就会把剩下的步骤整条掐掉）。`deadline` 仍留着兜慢滴的
    响应——5 秒是"两次读到数据之间"的上限，不是一切的总长。
    """
    if deadline is not None and time.monotonic() > deadline:
        log.warning("node_metric_budget_exceeded node=%s path=%s", node, path)
        return _SKIPPED, "超出采集预算"
    try:
        resp = client.get(path, timeout=_METRIC_TIMEOUT)
    except httpx.TimeoutException:
        log.warning("node_metric_timeout node=%s path=%s", node, path)
        return _SKIPPED, "超时"
    except httpx.HTTPError as e:
        log.warning("node_metric_request_error node=%s path=%s err=%s", node, path, type(e).__name__)
        return None, None
    if resp.status_code == 403:
        log.warning("node_metric_forbidden node=%s path=%s", node, path)
        return None, None
    if resp.status_code != 200:
        log.warning("node_metric_read_failed node=%s path=%s http_status=%s", node, path, resp.status_code)
        return None, None
    try:
        return resp.json().get("data"), None
    except ValueError:
        log.warning("node_metric_parse_failed node=%s path=%s", node, path)
        return None, None


def _metric_step_names(missing: dict[str, str]) -> str:
    """把缺的那几步按固定次序写成一句中文（"存储清单、网卡清单"）。"""
    labels = {key: label for key, label, _ in _METRIC_STEPS}
    return "、".join(labels[key] for key, _label, _path in _METRIC_STEPS if key in missing)


def _missing_note(missing: dict[str, str]) -> str:
    """按原因分组点名缺的栏：一次打嗝只说那一栏，不替整台认罪。"""
    parts = []
    for why in ("超时", "超出采集预算"):
        names = _metric_step_names({k: v for k, v in missing.items() if v == why})
        if names:
            parts.append(f"{names}{why}")
    return "，".join(parts)


def _read_metric_steps(client: httpx.Client, node: str,
                       deadline: float, *, placement_only: bool = False) -> tuple[dict[str, object], dict[str, str]]:
    """一台节点的五个可选子接口并发发出，回到 `(各步的值, 缺的步与原因)`。

    并发的是这一台内部的五路，跨数据源那一路并行还在 `nodes.py`。代价是同一台要多开
    四条 TLS 连接；换来的是十二秒预算不再被五步累加吃穿——一次打嗝只缺那一栏。
    """
    # 工单调度不需要历史曲线和网卡，避免无关接口的超时影响评估。
    steps = [step for step in _METRIC_STEPS if not placement_only or step[0] in ("status", "storage")]
    values: dict[str, object] = {key: None for key, _, _ in _METRIC_STEPS}
    missing: dict[str, str] = {}
    gets = ThreadPoolExecutor(max_workers=len(steps), thread_name_prefix="pveget")
    futures = {key: gets.submit(_soft_get, client, f"/api2/json/nodes/{node}{path}", node, deadline)
               for key, _label, path in steps}
    try:
        for key, fut in futures.items():
            try:
                value, why = fut.result(timeout=max(0.0, deadline - time.monotonic()))
            except FuturesTimeout:
                # 慢滴的响应能越过单请求 5 秒把这一台按住不放，掐表时只说"超出采集预算"
                log.warning("node_metric_step_budget_exceeded node=%s step=%s", node, key)
                value, why = _SKIPPED, "超出采集预算"
            except Exception as e:  # noqa: BLE001 - 单步的意外异常不许带走其余四步已读到的数
                log.warning("node_metric_step_error node=%s step=%s err=%s", node, key,
                            type(e).__name__)
                value, why = None, None
            values[key] = value
            if value is _SKIPPED:
                missing[key] = why or "超时"
    finally:
        # 已经掐表的步骤留给它自己收尾：等它就是串行，这一台的预算白省了
        gets.shutdown(wait=False)
    return values, missing


def _rrd_last(points: object, key: str) -> float | None:
    """从最后一个有该字段的采样点取值；一个都没有就是 None，不补 0。"""
    if not isinstance(points, list):
        return None
    for row in reversed(points):
        if isinstance(row, dict) and row.get(key) is not None:
            return _fnum(row[key])
    return None


def _rrd_series(points: object, key: str, factor: float = 1.0) -> tuple[float, ...]:
    """把采样序列取出来画折线；缺点的采样位跳过，不拿 0 填坑（填 0 会在曲线上画一次假低谷）。"""
    if not isinstance(points, list):
        return ()
    out: list[float] = []
    for row in points:
        if isinstance(row, dict) and row.get(key) is not None:
            out.append(round(_fnum(row[key]) * factor, 1))
    return tuple(out)


def _rrd_time(points: object) -> int | None:
    if not isinstance(points, list):
        return None
    for row in reversed(points):
        if isinstance(row, dict) and row.get("time") is not None:
            return _opt_int(row["time"])
    return None


def _storage_pools(rows: object) -> tuple[StoragePool, ...]:
    if not isinstance(rows, list):
        return ()
    pools = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("storage"):
            continue
        pools.append(StoragePool(
            name=str(r["storage"]),
            stype=str(r.get("type") or "未知"),
            content=str(r.get("content") or ""),
            total_bytes=_int(r.get("total")),
            used_bytes=_int(r.get("used")),
            avail_bytes=_int(r.get("avail")),
            active=bool(_int(r.get("active"))),
            enabled=bool(_int(r.get("enabled"))),
        ))
    return tuple(pools)


def _nic_ports(rows: object) -> tuple[NicPort, ...]:
    if not isinstance(rows, list):
        return ()
    ports = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("iface"):
            continue
        ports.append(NicPort(iface=str(r["iface"]), ntype=str(r.get("type") or "unknown"),
                             active=bool(_int(r.get("active")))))
    return tuple(ports)


def _loadavg(raw: object) -> tuple[float, float, float] | None:
    """/status 的 loadavg 是三个字符串（1/5/15 分钟）；给不全就整条判没有。"""
    if not isinstance(raw, list) or len(raw) < 3:
        return None
    return (round(_fnum(raw[0]), 2), round(_fnum(raw[1]), 2), round(_fnum(raw[2]), 2))


def _read_node(client: httpx.Client, host_id: int, host_name: str, api_addr: str,
               row: dict, *, placement_only: bool = False) -> NodeMetrics:
    """一个在线节点的六次 GET：先落 /nodes 已经给到的数，再用子接口补细节。

    `/nodes` 那一行本身就带 cpu/mem/maxmem/disk/maxdisk/uptime/maxcpu，所以即使
    子接口全部读不到，主栏的三条百分比照样是真实值——这是刻意排的顺序，不是巧合。

    五个子接口并发（`_read_metric_steps`）：串行时它们共用一台 12 秒的累加预算，
    管理口连续两次打嗝就把后面几步整条掐掉，缺栏因此常常是"累加超时"而不是"这台读不到"。
    """
    node = str(row.get("node") or "")
    # 每一台一个时间预算：五路并发共用它，超了就把还没回来的那几栏判为未读到
    deadline = time.monotonic() + _NODE_BUDGET_SEC
    values, missing = _read_metric_steps(client, node, deadline, placement_only=placement_only)
    status = values["status"]
    st: dict = status if isinstance(status, dict) else {}
    cpuinfo: dict = st.get("cpuinfo") or {}
    mem: dict = st.get("memory") or {}
    swap: dict = st.get("swap") or {}
    rootfs: dict = st.get("rootfs") or {}

    hour = values["hour"]
    day = values["day"]
    storage = values["storage"]
    if placement_only and isinstance(storage, list):
        # 未上报剩余空间不能当作 0 字节，留给后台重试。
        storage = [dict(r, avail=-1) if isinstance(r, dict) and _opt_int(r.get("avail")) is None else r
                   for r in storage]
    pools = _storage_pools(storage)
    nics = _nic_ports(values["network"])

    # CPU 百分比：/nodes 行与 /status 都给，取行里那份（同一次登录，口径一致）
    cpu_pct = round(_fnum(row.get("cpu")) * 100, 1) if row.get("cpu") is not None else None
    mem_used = _opt_int(mem.get("used")) if mem else _opt_int(row.get("mem"))
    mem_total = _opt_int(mem.get("total")) if mem else _opt_int(row.get("maxmem"))
    # 系统盘：/status 的 rootfs 多一个 avail，读不到才退回 /nodes 行的 disk/maxdisk
    rf_used = _opt_int(rootfs.get("used")) if rootfs else _opt_int(row.get("disk"))
    rf_total = _opt_int(rootfs.get("total")) if rootfs else _opt_int(row.get("maxdisk"))

    # 结论分三层：哪几栏没读到就点哪几栏的名 / 什么都没多读到 / 全部读到。
    # 超时那句从前写的是"管理口响应超出采集预算，缺的栏位标为数据源未读到"——一次网卡
    # 清单打嗝被说成整机读不到，顶部聚合也就跟着把整台剔掉了（第一百十五轮改口）。
    if missing:
        # 五栏全没回来时不许说"其余栏位为真实值"——那时真实值只有 /nodes 那一行
        tail = ("，其余栏位为本次真实值" if len(missing) < len(_METRIC_STEPS) else "，仅得清单行数据")
        err = _missing_note(missing) + tail
    elif st or pools or isinstance(hour, list):
        err = None
    else:
        err = "节点指标接口无响应，仅得清单行数据"

    netin = _rrd_last(hour, "netin")
    netout = _rrd_last(hour, "netout")
    kernel = str(st.get("kversion") or "").split(" #")[0].strip() or None

    return NodeMetrics(
        source_host_id=host_id,
        source_host_name=host_name,
        api_addr=api_addr,
        node=node,
        node_status=str(row.get("status") or "unknown"),
        pve_version=_short_version(st.get("pveversion")) or None,
        kernel=kernel,
        cpu_model=str(cpuinfo.get("model") or "").strip() or None,
        cpu_sockets=_opt_int(cpuinfo.get("sockets")),
        cpu_cores=_opt_int(cpuinfo.get("cores")),
        cpu_threads=_opt_int(cpuinfo.get("cpus")) or _opt_int(row.get("maxcpu")),
        cpu_mhz=str(cpuinfo.get("mhz") or "").strip() or None,
        cpu_pct=cpu_pct,
        loadavg=_loadavg(st.get("loadavg")),
        mem_used=mem_used,
        mem_total=mem_total,
        swap_used=_opt_int(swap.get("used")) if swap else None,
        swap_total=_opt_int(swap.get("total")) if swap else None,
        rootfs_used=rf_used,
        rootfs_total=rf_total,
        uptime_sec=_opt_int(st.get("uptime")) if st else _opt_int(row.get("uptime")),
        # netin/netout 是字节/秒的区间均值，×8/1e6 换成 Mbps
        netin_bps=round(netin * 8 / 1e6, 2) if netin is not None else None,
        netout_bps=round(netout * 8 / 1e6, 2) if netout is not None else None,
        cpu_history=_rrd_series(day, "cpu", 100),
        storages=pools,
        nics=nics,
        rrd_time=_rrd_time(hour) or _rrd_time(day),
        error=err,
    )


def fetch_node_metrics(addr: str, port: int, realm: str, account: str, password: str,
                       host_id: int, host_name: str, *, placement_only: bool = False) -> list[NodeMetrics]:
    """物理机面板取数：一个数据源里的每个节点一条 NodeMetrics。全程只发 GET。

    整台读不通（认证/网络/权限）由 `_authed` 抛 PveError，调用方按数据源记一条失败；
    单个节点的失败只落在那一条的 error 上，不牵连同集群其他节点。
    """
    with _authed(addr, port, realm, account, password) as (client, base):
        nodes_resp = client.get("/api2/json/nodes")
        if nodes_resp.status_code == 403:
            raise PveError("能登录但读不到节点清单：请授予 Datacenter.Audit")
        if nodes_resp.status_code != 200:
            _fail_status(nodes_resp, base)
        rows = _data(nodes_resp) or []
        if not rows:
            raise PveError("认证成功，但该账号名下看不到任何节点")

        out: list[NodeMetrics] = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("node"):
                continue
            node = str(row["node"])
            if str(row.get("status")) != "online":
                out.append(NodeMetrics(
                    source_host_id=host_id, source_host_name=host_name, api_addr=normalize_addr(addr),
                    node=node, node_status=str(row.get("status") or "unknown"),
                    pve_version=None, kernel=None, cpu_model=None, cpu_sockets=None,
                    cpu_cores=None, cpu_threads=_opt_int(row.get("maxcpu")), cpu_mhz=None,
                    cpu_pct=None, loadavg=None, mem_used=None, mem_total=_opt_int(row.get("maxmem")),
                    swap_used=None, swap_total=None, rootfs_used=None, rootfs_total=None,
                    uptime_sec=None, netin_bps=None, netout_bps=None, cpu_history=(),
                    storages=(), nics=(), rrd_time=None,
                    error=f"节点当前状态为 {row.get('status') or '未知'}，未采集运行指标",
                ))
                continue
            try:
                out.append(_read_node(client, host_id, host_name, normalize_addr(addr), row,
                                      placement_only=placement_only))
            except httpx.HTTPError as e:
                log.warning("node_metrics_aborted source=%s node=%s err=%s", host_name, node,
                            type(e).__name__)
                out.append(NodeMetrics(
                    source_host_id=host_id, source_host_name=host_name,
                    api_addr=normalize_addr(addr), node=node, node_status="online",
                    pve_version=None, kernel=None, cpu_model=None, cpu_sockets=None,
                    cpu_cores=None, cpu_threads=None, cpu_mhz=None, cpu_pct=None, loadavg=None,
                    mem_used=None, mem_total=None, swap_used=None, swap_total=None,
                    rootfs_used=None, rootfs_total=None, uptime_sec=None, netin_bps=None,
                    netout_bps=None, cpu_history=(), storages=(), nics=(), rrd_time=None,
                    error=_describe(e, base),
                ))
        log.info("node_metrics_done source=%s node_count=%d account=%s@%s",
                 host_name, len(out), account, realm)
        return out


# ------------------------------------------------------------- 数据源操作流（任务）


@dataclass(frozen=True)
class TaskEvent:
    """一条 PVE 任务记录，字段与 /nodes/{n}/tasks 的返回一一对应。

    `vmid` 是 PVE 的 `id` 那栏：虚拟机级任务给 VMID，主机级任务（aptupdate、startall、
    vncshell 那类）给空串，这里一律收敛成 None——空串既不是数字也不是"没有对象"，
    带着它往下走只会在某个地方被当成 0 号虚拟机。
    """
    source_host_id: int
    source_host_name: str
    node: str
    upid: str
    type_key: str
    vmid: int | None
    pve_user: str
    status: str
    ok: bool
    starttime: int | None
    endtime: int | None
    # 一个节点一条：读到 0 条与"读不到"是两件事，后者要让界面显形
    error: str | None = None


@dataclass(frozen=True)
class TaskPage:
    """一次节点采集的结论：行 + 节点清单 + 是否被 limit 截断。

    `nodes` 单独带出去，是因为"这一台读到了、这个节点这段时间确实没任务"和"这一台压根
    没读到"要分成两句话——只数事件的话，0 条的节点会连名字一起消失。

    `truncated` 必须传出去：PVE 只留约半年的任务记录，取数又按条数封顶，
    窗口很宽时"这一页看到的"不等于"这段时间发生的"，不许让人误读成完整。
    """
    events: tuple[TaskEvent, ...]
    truncated: bool
    nodes: tuple[str, ...] = ()
    error: str | None = None


_TASK_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
# 单节点单次取数上限。实测四个数据源全历史 1000 条截断（PVE-6 实有 1195），
# 30 天窗口最多 172 条，所以 5000 足以覆盖任何合理窗口；再大就按截断处理。
_TASK_LIMIT_MAX = 5000


def _task_rows(client: httpx.Client, node: str, since: int | None,
               until: int | None, limit: int) -> tuple[list[dict], bool]:
    """一个节点的 tasks GET。`since` / `until` 是真筛（实测传 30 天前能从 1000 掉到 172），
    返回按 starttime 倒序（PVE 原样），读不通整条抛 PveError 由调用方收敛成一行原因。
    """
    params: dict[str, str] = {"limit": str(limit)}
    if since is not None:
        params["since"] = str(since)
    if until is not None:
        params["until"] = str(until)
    resp = client.get(f"/api2/json/nodes/{node}/tasks", params=params, timeout=_TASK_TIMEOUT)
    if resp.status_code == 403:
        raise PveError("能登录但读不到任务：请授予 Sys.Audit")
    if resp.status_code != 200:
        raise PveError(f"任务读取失败 HTTP {resp.status_code}：{resp.text[:120]}")
    try:
        data = resp.json().get("data")
    except ValueError:
        raise PveError("任务响应无法解析") from None
    rows = [r for r in (data or []) if isinstance(r, dict)]
    return rows, len(rows) >= limit


def fetch_node_tasks(addr: str, port: int, realm: str, account: str, password: str,
                     host_id: int, host_name: str, since: int | None,
                     until: int | None, limit: int) -> TaskPage:
    """数据源操作流取数：一个数据源里每个节点一次 GET，全程只发 GET。

    不发 `/tasks/{upid}/log`——任务明细入口用户点名不要，多那一次请求只为省掉它。
    单节点失败只落在那一个节点的那一行原因上（现场三个数据源的节点同名都叫 node-01，
    一台失败不能把同名的另一台也说成失败）；整台读不通才由 `_authed` 抛 PveError。
    """
    with _authed(addr, port, realm, account, password) as (client, base):
        nodes_resp = client.get("/api2/json/nodes")
        if nodes_resp.status_code == 403:
            raise PveError("能登录但读不到节点清单：请授予 Datacenter.Audit")
        if nodes_resp.status_code != 200:
            _fail_status(nodes_resp, base)
        rows = _data(nodes_resp) or []
        if not rows:
            raise PveError("认证成功，但该账号名下看不到任何节点")

        seen = tuple(str(r["node"]) for r in rows if isinstance(r, dict) and r.get("node"))
        events: list[TaskEvent] = []
        truncated = False
        for row in rows:
            if not isinstance(row, dict) or not row.get("node"):
                continue
            node = str(row["node"])
            try:
                got, cut = _task_rows(client, node, since, until, limit)
            except PveError as e:
                log.warning("task_fetch_failed source=%s node=%s err=%s", host_name, node, e)
                events.append(TaskEvent(
                    source_host_id=host_id, source_host_name=host_name, node=node,
                    upid="", type_key="", vmid=None, pve_user="", status="", ok=False,
                    starttime=None, endtime=None, error=str(e),
                ))
                continue
            except httpx.HTTPError as e:
                log.warning("task_fetch_aborted source=%s node=%s err=%s",
                            host_name, node, type(e).__name__)
                events.append(TaskEvent(
                    source_host_id=host_id, source_host_name=host_name, node=node,
                    upid="", type_key="", vmid=None, pve_user="", status="", ok=False,
                    starttime=None, endtime=None, error=_describe(e, base),
                ))
                continue
            truncated = truncated or cut
            for r in got:
                events.append(TaskEvent(
                    source_host_id=host_id, source_host_name=host_name, node=node,
                    upid=str(r.get("upid") or ""),
                    type_key=str(r.get("type") or ""),
                    vmid=_int(r.get("id")) or None,
                    pve_user=str(r.get("user") or ""),
                    status=str(r.get("status") or ""),
                    # PVE 的成功判据就是这一串字面量；余下全是失败原因原文，不当枚举用
                    ok=str(r.get("status") or "") == "OK",
                    starttime=_opt_int(r.get("starttime")),
                    endtime=_opt_int(r.get("endtime")),
                ))
        log.info("task_fetch_done source=%s node_count=%d event_count=%d truncated=%s account=%s@%s",
                 host_name, len(rows), len(events), truncated, account, realm)
        return TaskPage(events=tuple(events), truncated=truncated, nodes=seen)
