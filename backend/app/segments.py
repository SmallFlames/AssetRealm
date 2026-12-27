"""
网段规划接口：CIDR / VLAN / 网关 / 可分配范围 + 特殊 IP 补录/移除，由管理员统一维护。

规则：
  - 读取：任意登录用户；写入：仅系统管理员（网段是规划基线，改错会让台账地址失去依据）
  - 校验全部走 Python 的 ipaddress：MySQL 没有 CIDR 概念，别想用 SQL 判范围
  - 重叠按**实际管到的地址集合**判（区间 ∪ 补录 − 移除），不按 CIDR 判：大段里按用途切池子是常规规划，只要两段地址互不相抢就放行
  - 池子算术只有一份出处：`IpPool`（区间不物化，/8 也算得出来）；读池子的五处（三张卡、空闲清单、网络归属、重叠判定、地址探测目标）都走 `pool_of()`
  - 特殊 IP 存子表 `segment_ip_overrides`，一行一枚、主键 (segment_id, ip)：同一枚地址不可能在这条规划下既补录又移除由数据库保证；跨规划的「从 A 移除、补进 B」是合法用法，所以 ip 上只建普通索引
  - 冗余直接拒（用户 2026-10-23："冗余肯定是要拒绝的"）；网关两份清单都拒；移除把台账归属一起摘掉，页面显示「未知网络」
  - 占用数不落库：台账 vms.ip 落在池子里实时计数，同步一次台账就自动更新
  - 停用不删数据：status=0 只是不再作为分配候选，历史记录照留
  - 标签是段的身份：全局唯一（NULL 不参与判重），配色由用户自选，地址探测页拿它描卡片
  - /segments/pools 是地址探测页的数据源，与 /segments 共用 `_stats`，两页数字必须一致
  - 特殊 IP 走 PUT /segments/{id}/ip-overrides 整份替换，不并进主表单：小弹窗没碰 CIDR 与标签，就不该把它们重发一遍
"""
from __future__ import annotations

import ipaddress
import re

from fastapi import APIRouter, Depends, HTTPException
from pymysql.err import IntegrityError
from pydantic import BaseModel, ConfigDict, field_validator

from . import oplog
from .db import session
from .deps import current_user
from .logger import get_logger

log = get_logger("segments")

router = APIRouter(tags=["网段规划"])

# 标签是给人认段的：短、干净才有用。宽度按"汉字 2、其他 1"计，封顶 20 = 10 个汉字或 20 个 ASCII。
# 这条算式与前端 Segments.tsx 的 labelWidth() 必须一致，改一边就要改另一边。
LABEL_WIDTH = 20
_LABEL_RE = re.compile(r"^[一-鿿A-Za-z0-9_-]+$")


def _label_width(v: str) -> int:
    return sum(2 if ord(c) > 0x2E80 else 1 for c in v)

# 配色存什么就渲什么：`#rrggbb` 是取色器给的任意色值，九个 key 是取色器上线前存下的旧记录。
# 具体的渲色规则（底色、边框、文字色由色值推算）只在前端有一份（`lib/segColor.ts`），
# 后端只保证存进来的是一枚能渲的颜色，NULL 表示"用户没挑过"，前端落到默认色。
LABEL_COLORS = ("sky", "indigo", "violet", "fuchsia", "rose", "amber", "emerald", "teal", "slate")
_HEX_RE = re.compile(r"^#[0-9a-f]{6}$")

# 列表页一次给完太多：卡片只列前 20 个，接口按这两个上限展开，其余靠 truncated 告知前端。
# "复制全部"走 GET /segments/{id}/free-ips，那条不设上限（cap/span 传 None），所以这里只管列表页。
FREE_IP_CAP = 200
FREE_SCAN_SPAN = 4096

# 特殊 IP 是"规划漏了几枚"的出口，不是把整段搬进清单的地方：真要走整段，那就改可分配起止。
# 上限按每份清单算，写之前先判——一次 PUT 是整份替换，不该让谁一口气插进几万行。
IP_OVERRIDES_MAX = 256

SEG_COLS = (
    "id, cidr, vlan_id, gateway, alloc_start, alloc_end, purpose, color, "
    "node_hint, status, note, created_at, updated_at"
)
SEG_SELECT = f"SELECT {SEG_COLS} FROM network_segments "


def _net(cidr: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    """解析 CIDR。写成主机地址时明确指出正确的网段地址，不替用户偷偷改写。"""
    raw = (cidr or "").strip()
    if not raw:
        raise ValueError("请填写网段 CIDR，例如 198.51.101.0/24")
    try:
        net = ipaddress.ip_network(raw, strict=False)
    except ValueError:
        raise ValueError("CIDR 写法不对，例如 198.51.101.0/24") from None
    if "/" not in raw:
        raise ValueError("缺少前缀长度，请写成 CIDR，例如 198.51.101.0/24")
    if ipaddress.ip_address(raw.split("/")[0]) != net.network_address:
        raise ValueError(f"这不是网段地址，该网段应写作 {net.with_prefixlen}")
    return net


def _ip_in(value: str, net, field: str) -> ipaddress._BaseAddress:
    try:
        ip = ipaddress.ip_address((value or "").strip())
    except ValueError:
        raise ValueError(f"{field}「{value}」不是合法 IP 地址") from None
    if ip.version != net.version:
        raise ValueError(f"{field} 与网段不是同一协议版本（网段为 IPv{net.version}）")
    if ip not in net:
        raise ValueError(f"{field}「{ip}」不在网段 {net.with_prefixlen} 内")
    return ip


def _range(net) -> tuple:
    """未指定可分配范围时的兜底：整段可用主机位（去掉网络地址与广播地址）。"""
    if net.version != 4:
        return net.network_address, net.broadcast_address
    hosts = list(net.hosts())
    if not hosts:                      # /32 与 /31 没有传统主机位
        return net.network_address, net.broadcast_address
    return hosts[0], hosts[-1]


def _pool(net, start: str | None, end: str | None) -> tuple[int, int]:
    """这个池子实际管到哪（整数区间）：起止留空就按整段算。重叠判定与容量统计都以它为准。"""
    lo, hi = _range(net)
    lo, hi = int(lo), int(hi)          # _range 给的是 IPv4Address，比较前必须转整数
    if start:
        lo = int(ipaddress.ip_address(start))
    if end:
        hi = int(ipaddress.ip_address(end))
    return (lo, hi) if lo <= hi else (hi, lo)


def _pool_text(net, start: str | None, end: str | None) -> str:
    if not start and not end:
        return f"整段 {net.with_prefixlen}"
    lo, hi = _pool(net, start, end)
    return f"{ipaddress.ip_address(lo)} ~ {ipaddress.ip_address(hi)}"


class IpPool:
    """一条规划**实际管到**的地址集合：`lo~hi` 区间 ∪ 补录 − 移除。

    为什么做成一个对象而不是又一对 `(lo, hi)`：读池子的地方有五处（三张卡、空闲清单、
    网络归属、重叠判定、探测目标），特殊 IP 进来之后它们必须算同一个集合，各写一遍迟早分叉。
    区间仍按边界算、不物化——一条没设起止的 /8 有 1600 多万枚地址。

    两份清单的互斥由数据库保证（主键 `(segment_id, ip)`），补录与区间不相交由写入校验保证
    （补录一枚本就在区间内的地址是冗余，直接拒），所以这里的算式不必再判重。
    """

    def __init__(self, lo: int, hi: int, added=(), removed=()):
        self.lo, self.hi = (lo, hi) if lo <= hi else (hi, lo)
        self.added = frozenset(int(a) for a in added)
        self.removed = frozenset(int(r) for r in removed)

    def holds(self, n: int) -> bool:
        """这枚地址归不归这条规划管。"""
        return n not in self.removed and (self.lo <= n <= self.hi or n in self.added)

    def size(self) -> int:
        """管到的枚数。不拼清单，所以 /8 也算得出来。

        补录只加**区间之外**的那些枚数：写入时冗余是被拒的，但可分配范围后来可以被改宽，
        改宽之后一枚补录就落在了区间里——这里再不收窄就会把它数两遍，卡片上的"可分配"
        会比清单多出一枚，那是自己跟自己打脸。
        """
        span = self.hi - self.lo + 1
        span -= sum(1 for n in self.removed if self.lo <= n <= self.hi)
        return span + sum(1 for n in self.added if not self.lo <= n <= self.hi)

    def addresses(self) -> list[int]:
        """升序的地址清单：区间部分（跳过除外的）在前，补录那几枚按数值排在后面。"""
        out = [n for n in range(self.lo, self.hi + 1) if n not in self.removed]
        out += [n for n in sorted(self.added)
                if n not in self.removed and not self.lo <= n <= self.hi]
        return out


def overrides_of(cur) -> dict[int, dict[str, set[int]]]:
    """一次读回全部特殊 IP，按规划编号分组。规划是个位数、清单是几十枚量级，不做缓存。"""
    cur.execute("SELECT segment_id, ip, kind FROM segment_ip_overrides")
    out: dict[int, dict[str, set[int]]] = {}
    for r in cur.fetchall():
        try:
            n = int(ipaddress.ip_address(r["ip"]))
        except ValueError:
            continue        # 库里不该有读不出的地址：真有一条就当没这条，别把整页拖崩
        g = out.setdefault(r["segment_id"], {"added": set(), "removed": set()})
        g[r["kind"]].add(n)
    return out


def pool_of(row: dict, ov: dict[int, dict[str, set[int]]] | None = None) -> IpPool:
    """按一条规划（连同它的特殊 IP）算出实际管到的地址集合。

    两份清单有两种来路，认同一个行内键就不会有"某一处忘了传"这种裂缝：
      `ov`——`overrides_of(cur)` 的整表结果，路由层一次读、逐条规划取；
      行上的 `added_ips`/`removed_ips`——`plan_rows(cur)` 已经挂好了，台账那边只传行就够。
    两种都没给就是这条规划没有特殊 IP，算式退化成原来的区间。
    """
    net = ipaddress.ip_network(row["cidr"])
    lo, hi = _pool(net, row["alloc_start"], row["alloc_end"])
    g = (ov or {}).get(row["id"]) or {}
    return IpPool(lo, hi,
                  g.get("added") or row.get("added_ips") or (),
                  g.get("removed") or row.get("removed_ips") or ())


class SegmentIn(BaseModel):
    cidr: str
    vlan_id: int | None = None
    gateway: str | None = None
    alloc_start: str | None = None
    alloc_end: str | None = None
    purpose: str | None = None
    color: str | None = None
    node_hint: str | None = None
    note: str | None = None

    @field_validator("cidr")
    @classmethod
    def _cidr(cls, v: str) -> str:
        return str(_net(v))

    @field_validator("vlan_id")
    @classmethod
    def _vlan(cls, v: int | None) -> int | None:
        if v is None:
            return None
        if not 1 <= v <= 4094:
            raise ValueError("VLAN ID 要在 1-4094 之间")
        return v

    @field_validator("purpose")
    @classmethod
    def _purpose(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        if not v:
            return None
        if not _LABEL_RE.match(v):
            raise ValueError("标签只能用中文、字母、数字与中划线/下划线，不能有空格和特殊字符")
        if _label_width(v) > LABEL_WIDTH:
            raise ValueError(f"标签太长，最多 {LABEL_WIDTH} 个字符（汉字按 2 个算）")
        return v

    @field_validator("color")
    @classmethod
    def _color(cls, v: str | None) -> str | None:
        v = (v or "").strip().lower()
        if not v:
            return None
        # 取色器给的是任意 #rrggbb；旧的九个 key 也继续认，免得历史记录一改别的字段就被这段拦下
        if v not in LABEL_COLORS and not _HEX_RE.match(v):
            raise ValueError("配色要是一枚 #rrggbb 色值，或从给定色板里选一个")
        return v

    @field_validator("node_hint", "note")
    @classmethod
    def _len(cls, v: str | None) -> str | None:
        v = (v or "").strip() or None
        if v and len(v) > 255:
            raise ValueError("内容太长，最多 255 字")
        return v


class SegmentEnabledIn(BaseModel):
    enabled: bool


class IpOverridesIn(BaseModel):
    """这条规划的两份特殊 IP 清单。整份替换：这次没给的就是不要了。

    `extra="forbid"`：这一栏只该改特殊 IP，客户端把主表单那些字段一起塞过来必须停在 422，
    不能让它悄悄改掉 CIDR 或标签——那是另一只弹窗的事。
    """
    model_config = ConfigDict(extra="forbid")

    added_ips: list[str] = []
    removed_ips: list[str] = []


class PoolOut(BaseModel):
    """地址探测页的数据：网段概览 + 可用 IP 池，口径完全取自网段规划。"""
    id: int
    cidr: str
    mask: str
    vlan_id: int | None
    gateway: str | None
    purpose: str | None
    color: str | None
    node_hint: str | None
    alloc_start: str | None
    alloc_end: str | None
    enabled: bool
    allocatable: int
    used: int
    free_total: int
    free_ips: list[str]
    truncated: bool

class PoolFreeIpsOut(BaseModel):
    id: int
    cidr: str
    purpose: str | None
    alloc_start: str | None
    alloc_end: str | None
    total: int
    ips: list[str]


class SegmentOut(BaseModel):
    id: int
    cidr: str
    mask: str
    vlan_id: int | None
    gateway: str | None
    alloc_start: str | None
    alloc_end: str | None
    purpose: str | None
    color: str | None
    node_hint: str | None
    status: int
    note: str | None
    allocatable: int
    used: int
    free: int
    added_ips: list[str]
    removed_ips: list[str]


def _segment_out(row: dict, stat: tuple,
                 ov: dict[int, dict[str, set[int]]] | None = None) -> SegmentOut:
    net = ipaddress.ip_network(row["cidr"])
    allocatable, used, free = stat
    g = (ov or {}).get(row["id"], {})
    return SegmentOut(
        **{k: row[k] for k in (
            "id", "cidr", "vlan_id", "gateway", "alloc_start", "alloc_end",
            "purpose", "color", "node_hint", "status", "note",
        )},
        mask=str(net.netmask),
        allocatable=allocatable,
        used=used,
        free=free,
        added_ips=_sorted_ips(g.get("added", ())),
        removed_ips=_sorted_ips(g.get("removed", ())),
    )


def _sorted_ips(nums) -> list[str]:
    """按地址数值升序，清单小的东西也要有稳定顺序——页面上的 token 不许每次刷新换位置。"""
    return [str(ipaddress.ip_address(n)) for n in sorted(nums)]


def _ledger_ips(cur) -> list:
    """台账里所有能解析的 IP，转成整数用于范围比对。500 台量级，Python 侧算即可。

    两个来源：`vms.ip` 是主地址，`vm_ips` 是这台机器的附加网卡地址——多网卡机器占的是
    两个地址，池子的空闲清单里少算一个，就会把已用的地址当成可分配的推荐出去。
    返回**去重后**的集合：这栏统计的是"占掉了几个地址"，同一个地址被两台机器登记
    （登记错误、或跨网段搬迁没清干净）也只能算占一个，否则 `used` 会大于池子大小。

    已回收的机器不占地址：它已经从 PVE 上清掉，台账里只剩留痕，那个 IP 实际上是空的。
    网段规划页、地址探测页的空闲推荐与总览的地址统计都读这一处，这里放行了，三处一起错。
    """
    rows = []
    cur.execute("SELECT ip FROM vms WHERE ip IS NOT NULL AND ip <> '' "
                "AND asset_status <> 'recycled'")
    rows += cur.fetchall()
    cur.execute("SELECT i.ip FROM vm_ips i JOIN vms v ON v.id = i.vm_id "
                "WHERE v.asset_status <> 'recycled'")
    rows += cur.fetchall()
    out = set()
    for r in rows:
        try:
            out.add(int(ipaddress.ip_address(r["ip"])))
        except ValueError:
            continue
    return sorted(out)


def _stats(cur, rows: list[dict], ips: list[int],
           ov: dict[int, dict[str, set[int]]] | None = None) -> dict[int, tuple]:
    """每个网段的 (可分配数, 台账占用数, 剩余可分数)。

    占用只算这条规划实际管到的地址（区间 ∪ 补录 − 移除）；网关若也在里面也要扣掉——
    它不可能再分给谁。地址探测页的可用 IP 池用同一条算式（见 `_free_block`），
    两个页面不会各说各话。
    """
    result: dict[int, tuple] = {}
    ipset = set(ips)
    for row in rows:
        pool = pool_of(row, ov)
        used = sum(1 for ip in ips if pool.holds(ip))
        gw = _gateway_of(row)
        gw_free = 1 if (gw is not None and pool.holds(gw) and gw not in ipset) else 0
        allocatable = pool.size()
        result[row["id"]] = (allocatable, used, max(allocatable - used - gw_free, 0))
    return result


def _gateway_of(row: dict) -> int | None:
    gw = (row.get("gateway") or "").strip()
    return int(ipaddress.ip_address(gw)) if gw else None


def plan_rows(cur) -> list[dict]:
    """一次读出全部规划的判重字段，并把各自的特殊 IP 挂在行上，交给 `match_ip`。

    规划是个位数级别的表，不做缓存。特殊 IP 跟着一起挂是刻意的：读归属的调用方只管
    `plan_rows(cur)` + `match_ip(ip, plan)`，少一步传参就少一处"忘了带补录清单"的可能。
    """
    cur.execute("SELECT id, cidr, alloc_start, alloc_end, purpose, color, status "
                "FROM network_segments ORDER BY id")
    rows = cur.fetchall()
    ov = overrides_of(cur)
    for row in rows:
        g = ov.get(row["id"], {})
        row["added_ips"] = g.get("added", frozenset())
        row["removed_ips"] = g.get("removed", frozenset())
    return rows


def match_ip(ip: str | None, rows: list[dict],
             ov: dict[int, dict[str, set[int]]] | None = None) -> dict:
    """这个地址属于哪条网络规划。返回 `{"kind": …, "label": …, "color": …, "note": …}`。

    kind 五档，措辞按成因分开，别混成一句"没有归属"：
      empty    —— 这台机器没登记主 IP，压根没得判
      pool     —— 命中某条规划实际管到的地址（可分配范围 ∪ 特殊 IP 补录），label 就是那条的标签分类
      cidr     —— 在某段地址范围内，但没占任何一条规划的可分配位（静态保留、网关、手工填的段外地址、
                  被某条规划登记成「特殊 IP 移除」的地址）
      outside  —— 不在任何已登记网段里
      invalid  —— 登记的地址本身不可解析

    为什么先按池子判而不是按 CIDR：标签挂在**一条规划**上，而同一个 CIDR 可以
    按用途切成几块池子（现场 `198.51.100.0/23` 就同时是「测试-开发」和「示例网络」），
    只有池子之间不重叠（`_check_overlap` 在写入时就把住了），所以池子命中唯一、CIDR 命中会二义。
    多段嵌套时取前缀最长（最具体）的那一段。

    「特殊 IP 移除」把归属一起摘掉是用户 2026-10-23 拍的口径：既然除出了这条规划，在补进
    别的规划之前它就是没有归属，页面显示「未知网络」——不要为了"看起来有用"把它留在那条
    规划的名下，那等于一边说这地址可以再分给别人、一边又说它属于这条规划。

    cidr 与 outside 这两档**不给标签**：判不出属于哪条规划就是判不出，界面统一说"未知网络"
    （措辞在 `ledger._net_fields`，两档各自的原因留在 `note` 里）。不要拿段名、也不要拿这个段上
    几条规划的候选标签去凑一个看起来有用的答案——凑出来的标签会让人照着它去排障，比空着更坏。
    悬停说明里带上这个段上每条池子的实际范围，想知道"为什么判不出"的人一眼能看到证据。
    """
    raw = (ip or "").strip()
    if not raw:
        return {"kind": "empty"}
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return {"kind": "invalid", "ip": raw}
    num = int(addr)
    best: ipaddress.IPv4Network | None = None     # 前缀最长（最具体）的那一段
    hits: list[dict] = []                         # 挂在这一段上的规划，同段可能切了好几块池子
    for row in rows:
        net = ipaddress.ip_network(row["cidr"])
        pool = pool_of(row, ov)
        if pool.holds(num):
            label = (row["purpose"] or "").strip() or net.with_prefixlen
            if num in pool.added:
                note = f"在「{label}」的特殊 IP 补录清单里"
            else:
                note = (f"在「{label}」的可分配范围 "
                        f"{ipaddress.ip_address(pool.lo)} ~ {ipaddress.ip_address(pool.hi)} 内")
            if not row["status"]:
                note += "（这条规划已停用）"
            return {"kind": "pool", "label": label, "color": row["color"], "note": note}
        if addr in net:
            if best is None or net.prefixlen > best.prefixlen:
                best, hits = net, [row]           # 换到更具体的段，旧的候选整批作废
            elif net.prefixlen == best.prefixlen:
                hits.append(row)                  # 前缀同长又同含一个地址，只能是同一个段
    if best is not None:
        cidr = best.with_prefixlen
        dropped = [(row["purpose"] or "").strip() or cidr
                   for row in hits if num in pool_of(row, ov).removed]
        if dropped:
            note = (f"在 {cidr} 段内，但已登记为「{'、'.join(dropped)}」的特殊 IP 移除项，"
                    f"不再算作可分配")
            return {"kind": "cidr", "note": note}
        pools = [f"「{(row['purpose'] or '').strip() or cidr}」"
                 f"{_pool_text(best, row['alloc_start'], row['alloc_end'])}" for row in hits]
        why = "（网关、静态保留或手工填的段外地址）"
        if len(pools) == 1:
            note = f"在 {cidr} 段内，但没占{pools[0]} 的可分配范围{why}"
        else:
            note = (f"在 {cidr} 段内，但没占任何一条规划的可分配范围："
                    f"{'、'.join(pools)}{why}")
        return {"kind": "cidr", "note": note}
    return {"kind": "outside", "note": f"{raw} 不在任何已登记网段内"}


def _free_block(row: dict, ipset: set[int], cap: int | None = FREE_IP_CAP,
                span: int | None = FREE_SCAN_SPAN,
                ov: dict[int, dict[str, set[int]]] | None = None) -> list[str]:
    """按台账推算这条规划实际管到的地址里哪些空闲。

    `cap` / `span` 传 `None` = 不设上限、整段扫完，给"复制全部可用 IP"用；
    列表页仍走默认上限，`free_total` 与清单长度的差由调用方翻译成"这里还有，但没列出来"。
    补录的那几枚是手工点出来的、数量小，永远跟着列出来（`span` 只限区间部分扫多远）。
    """
    pool = pool_of(row, ov)
    gw = _gateway_of(row)
    hi = pool.hi if span is None else min(pool.hi, pool.lo + span - 1)
    free: list[int] = []
    for n in range(pool.lo, hi + 1):
        if n not in pool.removed and n not in ipset and n != gw:
            free.append(n)
    free += [n for n in sorted(pool.added)
             if n not in ipset and n != gw and not (pool.lo <= n <= hi)]
    if cap is not None:
        free = free[:cap]
    return [str(ipaddress.ip_address(n)) for n in free]


def _segment_or_404(cur, segment_id: int) -> dict:
    cur.execute(SEG_SELECT + "WHERE id = %s", (segment_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="网段不存在")
    return row


# ---------------------------------------------------------------- 用户操作的留痕
#
# `object_ref` 存规划编号，`object_label` 存**当时**认这条规划的名字——标签可以改、行可以删，
# 时间线上那一行仍然说得出动的是哪条（与虚拟机那六栏快照同一套道理）。
#
# 栏名取自页面上那八个 `<Label>`（网段 CIDR / VLAN / 网关 / 标签分类 / 标签配色 /
# 可分配起始 / 可分配结束 / 节点提示 / 说明）：一次 PUT 九栏全送，只写真的换了的那几栏。


def _op(cur, actor: dict, action: str, field: str, ref: int, label: str | None,
        old=None, new=None, detail: dict | None = None) -> None:
    oplog.insert(cur, event_type="platform_op", object_type="segment", action=action,
                 field=field, old=old, new=new, user=actor, ref=ref, label=label,
                 detail=detail)


def _seg_label(row: dict) -> str:
    return row["purpose"] or row["cidr"]


SEG_FIELDS = (("cidr", "网段 CIDR"), ("vlan_id", "VLAN"), ("gateway", "网关"),
              ("alloc_start", "可分配起始"), ("alloc_end", "可分配结束"),
              ("purpose", "标签分类"), ("color", "标签配色"), ("node_hint", "节点提示"),
              ("note", "说明"))


def _ip_list(nums) -> str:
    """特殊 IP 清单写成留痕里的一句：全摊开，空清单说「无」。

    上限 256 枚（`IP_OVERRIDES_MAX`），一句也就四千字，比"补录 3 枚（详见页面）"更实——
    页面上那份清单会被下一次保存改掉，留痕里这一句才是当时的样子。
    """
    if not nums:
        return "无"
    return "、".join(str(ipaddress.ip_address(n)) for n in sorted(nums))


def _plan_desc(other: dict) -> str:
    """把一条规划说成一句能认出的话：标签、CIDR、实际管到的范围、启停。

    报错要指名道姓，否则用户拿不到"该去哪一条里改"的线索；两处判重共用这一句措辞。
    """
    label = other["purpose"] or other["cidr"]
    onet = ipaddress.ip_network(other["cidr"])
    state = "已停用" if not other["status"] else "启用中"
    return (f"「{label}」({other['cidr']}，"
            f"{_pool_text(onet, other['alloc_start'], other['alloc_end'])}，{state})")


def _check_overlap(cur, data: dict, exclude_id: int | None,
                   ov: dict[int, dict[str, set[int]]] | None = None) -> None:
    """重叠按**实际管到的地址集合**判：可分配区间 ∪ 补录，不按 CIDR 判。

    一个大段里按用途切几块池子是常规规划，只要池子互不相抢就该放行；
    起止留空等于声明"整段都归我"，那种行自然会和段内其它池子撞上。
    补录的地址虽在区间之外，它一样要分给人、一样进归属判定，所以也参与判重——
    撞别人池子了就是归属二义，`match_ip` 与探测归档会各说各话。
    """
    net = ipaddress.ip_network(data["cidr"])
    lo, hi = _pool(net, data["alloc_start"], data["alloc_end"])
    own_ov = (ov or {}).get(exclude_id or 0, {})
    own = IpPool(lo, hi, own_ov.get("added", ()), own_ov.get("removed", ()))
    if exclude_id is None:
        cur.execute(SEG_SELECT + "ORDER BY id")
    else:
        cur.execute(SEG_SELECT + "WHERE id <> %s ORDER BY id", (exclude_id,))
    for other in cur.fetchall():
        onet = ipaddress.ip_network(other["cidr"])
        if net.version != onet.version:
            continue
        opool = pool_of(other, ov)
        where = _plan_desc(other)
        # 区间对区间先撞——那是最常发生的一种，措辞沿用旧的"可分配范围 … 重叠"
        if not (hi < opool.lo or lo > opool.hi):
            raise HTTPException(
                status_code=409,
                detail=f"可分配范围 {_pool_text(net, data['alloc_start'], data['alloc_end'])} 与"
                       f"{where} 重叠，请先确认规划",
            )
        hit = next((n for n in sorted(own.added) if opool.holds(n)), None)
        if hit is not None:
            raise HTTPException(
                status_code=409,
                detail=f"补录的 {ipaddress.ip_address(hit)} 已在{where} 名下，"
                       f"一枚地址只能归一条规划，请先在那条规划里处理",
            )
        hit = next((n for n in sorted(opool.added) if own.holds(n)), None)
        if hit is not None:
            raise HTTPException(
                status_code=409,
                detail=f"{where} 已把 {ipaddress.ip_address(hit)} 补录成特殊 IP，"
                       f"这段可分配范围正好压在它上面，请先在那条规划里处理",
            )


def _override_tokens(values: list[str], field: str, net) -> set[int]:
    """把清单解析成地址集合：逗号与空格只当输入时的分隔符（粘贴友好），解析完是一枚枚地址。

    库里不存自由文本，所以这里每一条都必须过 `ipaddress`；认不出的那枚直接报错点名，
    不静默丢掉——静默会让用户以为"补录了 5 枚"，而库里只有 4 枚。
    范围只认这条规划自己的 CIDR：段外的地址按第三十四轮定的口径就是「未知网络」，
    补录进一条规划等于给它硬安一个归属。
    """
    out: set[int] = set()
    for v in values:
        for piece in re.split(r"[，,;；\s]+", (v or "").strip()):
            if not piece:
                continue
            try:
                ip = ipaddress.ip_address(piece)
            except ValueError:
                raise ValueError(f"{field}地址「{piece}」不是合法 IP 地址") from None
            if ip.version != net.version:
                raise ValueError(f"{field}地址与网段不是同一协议版本（网段为 IPv{net.version}）")
            if ip not in net:
                raise ValueError(f"{field}地址「{ip}」不在网段 {net.with_prefixlen} 内，"
                                 f"补录只用于本段里没写进可分配范围的地址")
            out.add(int(ip))
    if len(out) > IP_OVERRIDES_MAX:
        raise ValueError(f"{field}地址最多 {IP_OVERRIDES_MAX} 枚，更多地址请改进可分配范围")
    return out


def _override_sets(row: dict, req: IpOverridesIn) -> tuple[set[int], set[int]]:
    """两份清单按这条规划过一遍闸门，返回归一化后的整数集合。

    闸门顺序：先能不能解析、在不在本段（`_override_tokens`），再该不该在这儿：
      - 同一枚地址同时出现在两份清单里 → 拒（主键 `(segment_id, ip)` 也拦着，但那条只到
        "重复键"，说不清是哪枚、要说清该改哪一份）
      - 补录本来就在可分配范围内 → 拒（用户 2026-10-23："冗余肯定是要拒绝的"）
      - 移除一枚本就不在范围内的地址 → 拒（那是"无需移除"，不是"移除成功"）
      - 网关两份都拒（用户同一轮点名）：统计里网关已经自动扣过一次，填进移除清单会重复扣，
        出现"卡片 62 / 清单 63"这种自己跟自己打脸
      - 网络地址与广播地址不能补录：它们不可能分给机器
    台账里已登记的地址不在这儿拦——用户拍的口径是**按有没有归属判**：段外静态、手工填的
    那些地址正因为没有归属才需要补录；真撞上别的规划的池子由 `_check_override_clash` 拒。
    """
    net = ipaddress.ip_network(row["cidr"])
    lo, hi = _pool(net, row["alloc_start"], row["alloc_end"])
    gateway = _gateway_of(row)
    added = _override_tokens(req.added_ips, "补录", net)
    removed = _override_tokens(req.removed_ips, "移除", net)

    both = sorted(added & removed)
    if both:
        raise ValueError(f"{ipaddress.ip_address(both[0])} 同时填进了补录和移除清单，"
                         f"一枚地址只能选一样")
    for n in sorted(added):
        ip = ipaddress.ip_address(n)
        if n == gateway:
            raise ValueError(f"{ip} 是这条规划的网关地址，网关不用补录")
        if lo <= n <= hi:
            raise ValueError(f"补录的 {ip} 已经在可分配范围 "
                             f"{ipaddress.ip_address(lo)} ~ {ipaddress.ip_address(hi)} 内，不用补录")
        if net.version == 4 and n in (int(net.network_address), int(net.broadcast_address)):
            raise ValueError(f"{ip} 是 {net.with_prefixlen} 的网络地址或广播地址，"
                             f"这种地址不分给机器，不能补录")
    for n in sorted(removed):
        ip = ipaddress.ip_address(n)
        if n == gateway:
            raise ValueError(f"{ip} 是这条规划的网关地址，统计时已经自动扣过一次，"
                             f"再填进移除清单会重复扣")
        if not lo <= n <= hi:
            raise ValueError(f"移除的 {ip} 本来就不在可分配范围 "
                             f"{ipaddress.ip_address(lo)} ~ {ipaddress.ip_address(hi)} 内，无需移除")
    return added, removed


def _check_override_clash(cur, segment_id: int, added: set[int],
                          ov: dict[int, dict[str, set[int]]]) -> None:
    """补录的地址不能压在别的规划实际管到的地址上——那等于一枚地址挂两个标签。

    只判 `added`：移除是把地址从本规划让出去，让出去之后它归谁不用在这里管（那正是
    「从 A 移除、补进 B」的合法用法）。措辞与 `_check_overlap` 里补录那两条一致。
    """
    if not added:
        return
    cur.execute(SEG_SELECT + "WHERE id <> %s ORDER BY id", (segment_id,))
    for other in cur.fetchall():
        opool = pool_of(other, ov)
        hit = next((n for n in sorted(added) if opool.holds(n)), None)
        if hit is None:
            continue
        raise HTTPException(
            status_code=409,
            detail=f"补录的 {ipaddress.ip_address(hit)} 已在{_plan_desc(other)} 名下，"
                   f"一枚地址只能归一条规划，请先在那条规划里处理",
        )


def _check_label(cur, purpose: str | None, exclude_id: int | None) -> None:
    """标签是卡片上的身份，重名就没法认段，所以全局唯一。

    先查再写是为了给出一句指名道姓的中文（撞唯一索引只会拿到 MySQL 的英文报错）；
    `uk_seg_purpose` 仍然保留，兜住并发。空标签不参与判重——MySQL 的唯一索引放行多个 NULL。
    """
    if not purpose:
        return
    cur.execute(
        "SELECT id, cidr, status FROM network_segments WHERE purpose = %s AND id <> %s "
        "ORDER BY id LIMIT 1",
        (purpose, exclude_id or 0),
    )
    other = cur.fetchone()
    if not other:
        return
    state = "（已停用）" if not other["status"] else ""
    raise HTTPException(
        status_code=409,
        detail=f"标签「{purpose}」已用于网段 {other['cidr']}{state}，标签要能认段，请换一个",
    )


def _dup_error(data: dict, err: IntegrityError) -> HTTPException:
    """把唯一索引的英文报错翻译成一句中文：先认标签，再认池子。"""
    if "uk_seg_purpose" in str(err):
        return HTTPException(status_code=409,
                             detail=f"标签「{data['purpose']}」已被其它网段使用，请换一个")
    return HTTPException(status_code=409, detail=f"这套规划已登记：{data['label']}")


def _segment_admin(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="仅系统管理员可维护网段规划")
    return user


def _validated(req: SegmentIn) -> dict:
    """把整条记录按 ipaddress 过一遍，返回归一化后的字段。"""
    net = _net(req.cidr)
    gateway = str(_ip_in(req.gateway, net, "网关")) if (req.gateway or "").strip() else None
    start = _ip_in(req.alloc_start, net, "可分配起始") if (req.alloc_start or "").strip() else None
    end = _ip_in(req.alloc_end, net, "可分配结束") if (req.alloc_end or "").strip() else None
    if start and end and int(end) < int(start):
        raise ValueError("可分配起始不能大于结束")
    if start and not end:
        raise ValueError("填了起始地址就要填结束地址")
    if end and not start:
        raise ValueError("填了结束地址就要填起始地址")
    return {
        "cidr": str(net),
        "vlan_id": req.vlan_id,
        "gateway": gateway,
        "alloc_start": str(start) if start else None,
        "alloc_end": str(end) if end else None,
        "purpose": req.purpose,
        "color": req.color,
        "node_hint": req.node_hint,
        "note": req.note,
        "label": f"{net.with_prefixlen} {_pool_text(net, str(start) if start else None, str(end) if end else None)}",
    }


@router.get("/segments", response_model=list[SegmentOut])
def list_segments(user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            # 按登记顺序给（新记录的网段落在表格最下面），不按 CIDR 排——用户 2026-10-11："我新增的网段应该展示在最下面"
            cur.execute(SEG_SELECT + "ORDER BY id")
            rows = cur.fetchall()
            ov = overrides_of(cur)
            stats = _stats(cur, rows, _ledger_ips(cur), ov)
    return [_segment_out(r, stats[r["id"]], ov) for r in rows]


@router.get("/segments/pools", response_model=list[PoolOut])
def list_pools(user: dict = Depends(current_user)):
    """地址探测页用：每个池子的空闲地址清单，数字与 `GET /segments` 出自同一条算式。

    本期不跑真实扫描，空闲=台账里没登记这台地址。`truncated` 为真表示还有空闲地址，
    只是超出单次展开上限没有列出来。补录的特殊 IP 一起进这份清单（它就是要分给人的地址），
    被移除的那些一起出去。
    """
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(SEG_SELECT + "ORDER BY id")   # 与 GET /segments 同序：两页都是登记顺序
            rows = cur.fetchall()
            ips = _ledger_ips(cur)
            ov = overrides_of(cur)
            stats = _stats(cur, rows, ips, ov)
    ipset = set(ips)
    out = []
    for r in rows:
        net = ipaddress.ip_network(r["cidr"])
        allocatable, used, free_total = stats[r["id"]]
        free = _free_block(r, ipset, ov=ov)
        out.append(
            PoolOut(
                id=r["id"], cidr=r["cidr"], mask=str(net.netmask), vlan_id=r["vlan_id"],
                gateway=r["gateway"], purpose=r["purpose"], color=r["color"],
                node_hint=r["node_hint"],
                alloc_start=r["alloc_start"], alloc_end=r["alloc_end"],
                enabled=bool(r["status"]),
                allocatable=allocatable, used=used, free_total=free_total,
                free_ips=free, truncated=free_total > len(free),
            )
        )
    return out


@router.get("/segments/{segment_id}/free-ips", response_model=PoolFreeIpsOut)
def pool_free_ips(segment_id: int, user: dict = Depends(current_user)):
    """这个池子**全部**空闲地址，不设上限：地址探测页的"复制本段可用 IP 清单"用它。

    列表接口 `/segments/pools` 为了页面轻只给前若干枚，这里按可分配范围整段扫完，
    所以"清单只显示 20 个"和"复制到的个数"可以相差很远，两者都取同一条 `_free_block` 算式。
    """
    with session() as conn:
        with conn.cursor() as cur:
            row = _segment_or_404(cur, segment_id)
            free = _free_block(row, set(_ledger_ips(cur)), cap=None, span=None,
                               ov=overrides_of(cur))
    return PoolFreeIpsOut(
        id=row["id"], cidr=row["cidr"], purpose=row["purpose"],
        alloc_start=row["alloc_start"], alloc_end=row["alloc_end"],
        total=len(free), ips=free,
    )


@router.post("/segments", response_model=SegmentOut)
def create_segment(req: SegmentIn, admin: dict = Depends(_segment_admin)):
    try:
        data = _validated(req)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    with session() as conn:
        with conn.cursor() as cur:
            ov = overrides_of(cur)
            _check_overlap(cur, data, None, ov)
            _check_label(cur, data["purpose"], None)
            try:
                cur.execute(
                    "INSERT INTO network_segments (cidr, vlan_id, gateway, alloc_start, "
                    "alloc_end, purpose, color, node_hint, status, note) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s)",
                    (data["cidr"], data["vlan_id"], data["gateway"], data["alloc_start"],
                     data["alloc_end"], data["purpose"], data["color"], data["node_hint"],
                     data["note"]),
                )
            except IntegrityError as e:
                raise _dup_error(data, e) from None
            cur.execute("SELECT LAST_INSERT_ID() AS id")
            sid = cur.fetchone()["id"]
            row = _segment_or_404(cur, sid)
            _op(cur, admin, "create", "网段记录", sid, _seg_label(row), None, "已创建")
            stat = _stats(cur, [row], _ledger_ips(cur), ov)[sid]
        log.info("segment_created id=%s cidr=%s vlan=%s purpose=%s color=%s by=%s",
                 sid, data["cidr"], data["vlan_id"], data["purpose"], data["color"],
                 admin["username"])
        return _segment_out(row, stat, ov)


@router.put("/segments/{segment_id}", response_model=SegmentOut)
def update_segment(segment_id: int, req: SegmentIn, admin: dict = Depends(_segment_admin)):
    try:
        data = _validated(req)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    with session() as conn:
        with conn.cursor() as cur:
            before = _segment_or_404(cur, segment_id)
            # 特殊 IP 先读：它挂在规划编号上，不受这次改 CIDR/范围的影响，改完仍要按它算账
            ov = overrides_of(cur)
            _check_added_fit(cur, data, ov.get(segment_id, {}).get("added", ()))
            _check_overlap(cur, data, segment_id, ov)
            _check_label(cur, data["purpose"], segment_id)
            try:
                cur.execute(
                    "UPDATE network_segments SET cidr=%s, vlan_id=%s, gateway=%s, "
                    "alloc_start=%s, alloc_end=%s, purpose=%s, color=%s, node_hint=%s, note=%s "
                    "WHERE id=%s",
                    (data["cidr"], data["vlan_id"], data["gateway"], data["alloc_start"],
                     data["alloc_end"], data["purpose"], data["color"], data["node_hint"],
                     data["note"], segment_id),
                )
            except IntegrityError as e:
                raise _dup_error(data, e) from None
            for col, field in SEG_FIELDS:
                old, new = before[col], data[col]
                if old != new:
                    _op(cur, admin, "update", field, segment_id, _seg_label(before),
                        oplog.value_text(old), oplog.value_text(new))
            row = _segment_or_404(cur, segment_id)
            stat = _stats(cur, [row], _ledger_ips(cur), ov)[segment_id]
        log.info("segment_updated id=%s cidr=%s by=%s", segment_id, data["cidr"], admin["username"])
        return _segment_out(row, stat, ov)


def _check_added_fit(cur, data: dict, added: set[int]) -> None:
    """改了 CIDR 之后，这条规划已经补录着的地址不能落到段外去。

    补录的地址是**归属**的依据之一（`match_ip` 按池子判），一旦新段装不下它，这条规划就
    还在给别人名下的地址盖章。与其留一份对不上的记录，不如把改动的门槛摆在这里。
    """
    if not added:
        return
    net = ipaddress.ip_network(data["cidr"])
    lost = sorted(n for n in added if ipaddress.ip_address(n) not in net)
    if not lost:
        return
    shown = "、".join(str(ipaddress.ip_address(n)) for n in lost[:5])
    more = f" 等 {len(lost)} 枚" if len(lost) > 5 else ""
    raise HTTPException(
        status_code=409,
        detail=f"这条规划还补录着 {shown}{more}，新的 CIDR {net.with_prefixlen} 装不下它们，"
               f"请先在「特殊 IP」里去掉再改",
    )


@router.patch("/segments/{segment_id}", response_model=SegmentOut)
def set_segment_enabled(segment_id: int, req: SegmentEnabledIn,
                        admin: dict = Depends(_segment_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            before = _segment_or_404(cur, segment_id)
            status = 1 if req.enabled else 0
            cur.execute("UPDATE network_segments SET status=%s WHERE id=%s",
                        (status, segment_id))
            if before["status"] != status:
                _op(cur, admin, "enable" if status else "disable", "状态", segment_id,
                    _seg_label(before), oplog.STATUS_TEXT.get(before["status"]),
                    oplog.STATUS_TEXT.get(status))
            row = _segment_or_404(cur, segment_id)
            ov = overrides_of(cur)
            stat = _stats(cur, [row], _ledger_ips(cur), ov)[segment_id]
        log.info("segment_enabled_toggled id=%s cidr=%s enabled=%s by=%s",
                 segment_id, row["cidr"], req.enabled, admin["username"])
        return _segment_out(row, stat, ov)


@router.put("/segments/{segment_id}/ip-overrides", response_model=SegmentOut)
def set_ip_overrides(segment_id: int, req: IpOverridesIn,
                     admin: dict = Depends(_segment_admin)):
    """整份替换这条规划的两份特殊 IP 清单：先删后插，回一份新的统计。

    为什么不并进 `PUT /segments/{id}`：小弹窗只管这两份清单，跟着主表单一起提交就得把
    CIDR、标签这些它一个字没碰的字段再发一遍，任何一边改坏了都要连带另一边一起回滚。
    整份替换而不是增量：清单是"这一条规划的特殊 IP 就这些"，一次保存说清一件事。
    """
    with session() as conn:
        with conn.cursor() as cur:
            row = _segment_or_404(cur, segment_id)
            ov = overrides_of(cur)
            try:
                added, removed = _override_sets(row, req)
            except ValueError as e:
                raise HTTPException(status_code=422, detail=str(e)) from None
            _check_override_clash(cur, segment_id, added, ov)
            cur.execute("DELETE FROM segment_ip_overrides WHERE segment_id=%s", (segment_id,))
            rows = [(str(ipaddress.ip_address(n)), "added") for n in sorted(added)] \
                + [(str(ipaddress.ip_address(n)), "removed") for n in sorted(removed)]
            if rows:
                cur.executemany(
                    "INSERT INTO segment_ip_overrides (segment_id, ip, kind) VALUES (%s, %s, %s)",
                    [(segment_id, ip, kind) for ip, kind in rows],
                )
            fresh = overrides_of(cur)
            was = ov.get(segment_id, {})
            for field, old, new in (("特殊 IP 补录", was.get("added") or set(), added),
                                    ("特殊 IP 移除", was.get("removed") or set(), removed)):
                if old != new:
                    _op(cur, admin, "update", field, segment_id, _seg_label(row),
                        _ip_list(old), _ip_list(new))
            stat = _stats(cur, [row], _ledger_ips(cur), fresh)[segment_id]
        log.info("segment_special_ips_saved id=%s cidr=%s added=%d removed=%d by=%s",
                 segment_id, row["cidr"], len(added), len(removed), admin["username"])
        return _segment_out(row, stat, fresh)


@router.delete("/segments/{segment_id}")
def delete_segment(segment_id: int, admin: dict = Depends(_segment_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            row = _segment_or_404(cur, segment_id)
            cur.execute("SELECT COUNT(*) AS c FROM ip_scan_results WHERE segment_id=%s",
                        (segment_id,))
            scanned = cur.fetchone()["c"]
            cur.execute("DELETE FROM network_segments WHERE id=%s", (segment_id,))
            # 行删了，`object_label` 是库里唯一留下它叫什么的地方；连带清掉的探测记录数进 detail
            _op(cur, admin, "delete", "网段规划", segment_id, _seg_label(row),
                oplog.STATUS_TEXT.get(row["status"]), "已删除",
                detail={"连带探测记录": f"{scanned} 条"})
        log.info("segment_deleted id=%s cidr=%s cascaded_scan_rows=%d by=%s",
                 segment_id, row["cidr"], scanned, admin["username"])
        return {"ok": True, "cidr": row["cidr"], "scan_rows": scanned}
