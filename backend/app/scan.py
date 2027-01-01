"""
地址探测：向地址发 ICMP 回显请求，通了就算占用，再和台账核对，四态落 `ip_scan_results`。

用户的口径是「先直接使用 ping，如果可以 ping 通就认为这个地址已占用，然后再核对台账记录，
ping 这个操作可以并发执行」。四态正好落在库里的现成枚举上，**没有迁移**：

    响应 + 台账登记   → occupied   在用，两边对得上
    响应 + 台账未登记 → conflict   未登记占用（页面的「冲突风险」）
    无响应 + 台账登记 → zombie     登记了但叫不应（页面的「僵尸 IP」）
    无响应 + 未登记   → free       可分配

**这一条纪律优先于其它一切设计**：ICMP 叫不应有两种完全不同的原因——地址真没人用，
和这条路压根不让 ICMP 过。前者才是"空闲"，后者写成"空闲"就是一个假的全绿。现场实测过：
这台 API 主机对 `198.51.100.0/23` **一个地址都 ping 不通**，连 PVE-6（后端每轮都在连它的
8006 端口）和该段登记的网关都不响应，而同一台机器对 `127.0.0.1` 是通的。所以"这段到底
能不能判"由这一轮有没有任何地址答过话说了算：

  · 只要有**任何一枚**地址响应，通道就被亲眼证明了，本轮结果照实落库；
  · 一枚都没响应时，去看参照地址（登记的网关 + 段内的台账地址）——它们答过话，
    才允许写"全段空闲"；
  · 参照也不答 → 判不了，**本段一行都不写**，verdict=unreachable，页面明说
    "本轮未执行实扫，不是全部空闲"。绝不用 0 枚占用冒充"没有冲突"；
  · 这段既没登记网关、段内也没有任何台账地址，就没有参照可用（verdict=unproven）。

范围是**用户在输入框里敲的 CIDR**（第四十五轮定稿，用户原话："我可以输入网段，然后探测，
不要局限于我设置的网段"）：填了就扫那一条网段的**全部地址**，留空才是全部**启用**的规划。
没有"可分配范围 / 整段"这一档选择——那条支路整条删掉了，包括它留下的兜底。
一轮之内**一枚地址只发一次 ICMP**：扫全部启用规划时两条同 CIDR 的段共用同一份探测结论，
既不多打一倍包，也不会让同一个地址在两条段下留下互相矛盾的一行。

**已登记规划只影响两件事**，不影响能不能扫：一是留空时扫哪些段，二是这一轮的结论
**写到谁的行上**——`ip_scan_results` 的唯一键是 `(segment_id, ip)`，而 `segment_id`
是指向 `network_segments` 的非空外键，所以一枚地址要留档就必须归属到某条规划里
（`_attribute()`：取包含它的那条 CIDR，嵌套时取前缀最长、同前缀取编号最小）。
敲进来的网段不在任何规划里时，本轮结论**只在这一次的响应里**，页面照样画全，但库里没有
留档位置——verdict 的 `stored` 与 `note` 把这件事说在明面上，不假装存下来了。
要给它留档就得改这张表的键，那是另一个决定，没有替用户做。

**定时扫描这一条支路第八十四轮整条删净**（用户点名：弹窗删、`GET|PUT /scan/schedule` 删、
排程进程不再登记 `ip_scan`，`scheduled_jobs` 那一行由迁移 0039 删掉）。删掉的那一行不是草稿：
它是 `enabled=1` + `0 * * * *` + 空目标清单，排程进程一启动就会每小时向全部启用网段发一轮
ICMP——现在库里没有这一行了，要再要定时扫描得重新保存一份配置，那是新决定。
`job_key='ip_scan'` 这个标识仍然留着：手动每一轮照样按它抢锁（`jobs.acquire_guard`）、
按它往 `job_runs` 记痕，`jobs.JOB_KEYS` 里也还有它——记的是"有人点过一轮探测"这件事实，
与有没有排程无关。旧的两张扫描表 `scan_schedules` / `scan_schedule_segments` 照 0037 归档。

命令是死的：`argv` 列表 + `shell=False`，进入 `argv` 的永远是 `ipaddress` 解析、再由
`ipaddress.ip_address()` 生成的规范点分十进制，用户输入的原始字符串一个字都进不去，
所以没有注入面；每枚只发 1 个包、单次硬超时兜底，整轮 ≤ `MAX_ADDRESSES` 枚。
现场踩过一次：这台机的 `ping.exe` **不支持 `-N`**，带上它每枚地址都以"选项 -N 不正确"
0.05 秒返回、rc=1——真按返回码判定就得到"整段空闲"。所以判活看的是输出里的 `TTL=`
（各语言版本都有），返回码只做旁证。

MAC 从本机 ARP 表读一次（`arp -a`，纯本地读，不发包）。ARP 是链路层的，跨路由的段只能
看到路由器/隧道的 MAC，所以这一栏是"本机看到的"，不是"该地址的真实网卡"。
"""
from __future__ import annotations

import ipaddress
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator

from . import jobs
from .db import session
from .deps import current_user, editor_user
from .logger import get_logger
from .segments import _pool as _pool_range, overrides_of, pool_of

log = get_logger("scan")

router = APIRouter(tags=["地址探测"])

MAX_ADDRESSES = 1024         # 一轮最多发多少枚：/22 是 1022 枚正好封顶，更大的段分开扫
WORKERS = 32                 # 现场实测单枚无响应约 0.45s 返回，510 ÷ 32 ≈ 8s
_PING_WAIT_MS = 700          # ping 的 -w：只管"等回复"这段时间
_PING_HARD_TIMEOUT = 6.0     # 进程本身卡住由这个兜住
BATCH_BUDGET = 150.0         # 整轮预算：超了就剩下的地址按"没测出来"处理，不猜成空闲
_WITNESS_MAX = 3             # 参照地址最多 3 枚：网关 + 2 枚台账地址
_RESULTS_LIMIT_MAX = 2000

STATES = ("occupied", "conflict", "zombie", "free")
# 四态里"叫得应"的那两档。库里那一行同时记了两件事——叫不叫得应、台账登没登记——
# 前者只有实扫那一次知道，读的时候照用；后者台账随时在改，读的时候得重算（见 `_restate`）
ALIVE_STATES = ("occupied", "conflict")
STATE_CN = {"occupied": "在用", "conflict": "未登记占用", "zombie": "登记但未响应",
            "free": "空闲"}
_REPLY_RE = re.compile(r"TTL=", re.IGNORECASE)
# `arp -a` 的一行：地址 + MAC（分隔符 - / : / 空格三种版本的输出都见过）
_ARP_RE = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3})\s+((?:[0-9a-fA-F]{2}[-: ]){5}[0-9a-fA-F]{2})")

# 同进程只许一轮在发：两批 ICMP 同时跑会让两批的数互相踩，也白白多打一倍包。
# 锁本身搬到 `jobs.slot()`——它是按 job_key 分的，手动与定时两侧、扫描与存活两桩任务共用
# 同一份登记表，判据不必各写一遍。**这把锁只管得到本进程**，跨进程那一半是 `jobs.acquire_guard()`。
_flight = jobs.slot(jobs.JOB_SCAN)


class ScanIn(BaseModel):
    """本轮探测哪些目标。两条来源可以并存，都不给才是全部启用规划。

    `segment_ids`：页面上点选的网段规划条目（内部编号）。**只扫这条规划实际管到的地址集合**
    （可分配范围 `alloc_start`~`alloc_end`，没设起止的那条才是整段，再并上「特殊 IP 补录」、
    减掉「特殊 IP 移除」），与「可用 IP 池」那张卡片同一条判据（都走 `segments.IpPool`），
    点 46 枚可用的标签就不会打出 510 个包。
    `cidr`：用户自己敲的一条网段（**不要求已登记**），扫整段——它是整段口径，
    任何规划的补录与移除清单都不参与，否则"敲一条 CIDR"会跟着别人的规划改目标集。
    """
    cidr: str | None = None
    segment_ids: list[int] = []

    @field_validator("cidr", mode="before")
    @classmethod
    def _blank(cls, v):
        # 空串与全空格都是"没填"，不是"一条读不出来的网段"——别把留空报成写法错
        return None if v is None or not str(v).strip() else v

    @field_validator("segment_ids", mode="before")
    @classmethod
    def _dedupe(cls, v):
        if v is None:
            return []
        if not isinstance(v, list):
            raise ValueError("网段标签要给一组规划编号")
        out: list[int] = []
        for item in v:
            pid = int(item)
            if pid not in out:
                out.append(pid)        # 重复点同一条只算一条：一轮之内一枚地址只发一次
        return out


class AssetRef(BaseModel):
    """台账里登记在这枚地址上的机器。一枚地址可能被多台机器认领（附加 IP 也算），
    所以给的是清单；页面按机器逐行列，不塞进一格。"""
    name: str
    owner_type: str | None    # 存台账原值 team/personal/project，中文口径见 `ledger.OWNER_TYPES`
    owner: str | None         # 负责人显示名
    purpose: str | None
    mac: str | None           # 这台机器登记的网卡 MAC（PVE net0），行上那一栏的来源之一


class ScanRow(BaseModel):
    ip: str
    state: str
    mac: str | None
    # 这一栏的 MAC 是谁给的：arp=本轮之后从本机 ARP 表读到的邻居，ledger=台账登记的网卡。
    # 两个来源含义不同（一个是此刻链路层的证据，一个是登记值），页面要分得开才好标注；
    # 都拿不到就是 null，不拿相近的值凑。
    mac_source: str | None = None
    assets: list[AssetRef]    # 空清单 = 台账没登记这枚地址
    last_seen_at: datetime | None
    row_batch_id: str


class ResultsOut(BaseModel):
    scanned_at: datetime | None
    batch_id: str | None
    total: int                # 按地址去重后的行数：两条同 CIDR 的段测同一枚地址只算一行
    counts: dict[str, int]
    stale: int                # 批次号不等于最新批次的那几行（换过网段留下的旧态）
    rows: list[ScanRow]


class RiskOut(BaseModel):
    """顶部那两张风险卡的一手数，判据是第五十一轮他点的那两句：
    有应答却没登记 = 冲突风险；登了记却叫不应 = 僵尸 IP。"""
    scanned: bool             # 库里一条结论都没有就画「—」，不许用 0 冒充"没有冲突"
    scanned_at: datetime | None
    addresses: int            # 按地址去重后有结论的枚数（同 CIDR 两条规划不重复数）
    conflict: int
    zombie: int


class NetVerdict(BaseModel):
    cidr: str                 # 这一轮实扫的那条网段，规范的 CIDR 写法
    purpose: str | None       # 已登记规划的标签；用户自己敲的网段没有标签，给 None
    registered: bool          # 这条 CIDR 是不是库里登记过的规划
    range_text: str           # 本轮真正发出 ICMP 的地址范围文字
    verdict: str              # ok | unreachable | unproven
    addresses: int            # 本轮实际发出并读到结论的地址数
    stored: int               # 本轮真写进库里的行数；不在任何已登记规划内就是 0
    witnesses: list[str]      # 参照地址；空 = 这段没登记网关、段内也没有台账地址
    counts: dict[str, int]
    inconclusive: int         # 没测出来的（超时/输出读不懂/预算用完），未落库
    note: str


class ScanOut(BaseModel):
    batch_id: str
    started_at: datetime
    elapsed_sec: float
    verdicts: list[NetVerdict]
    totals: dict[str, int]
    # 本轮这一条网段的行，直接由这次探测算出来：自由网段在库里可能没有留档位置，
    # 让页面再去 GET /scan/results 就会读到一张空表，等于把刚测出来的结果弄丢了
    results: ResultsOut


class SummarySeg(BaseModel):
    id: int
    cidr: str
    purpose: str | None
    color: str | None
    scanned_at: datetime | None
    batch_id: str | None
    addresses: int
    counts: dict[str, int]


class SummaryOut(BaseModel):
    scanned: bool             # 库里有没有任何一次探测结果，页面据此把 KPI 画成「—」
    scanned_at: datetime | None
    batch_id: str | None
    segments: list[SummarySeg]
    totals: dict[str, int]


# ------------------------------------------------------------------ 取地址与判活

def _net_of(text: str | None) -> ipaddress.IPv4Network:
    """用户敲进来的网段 → 规范网络。读不成就说读不成，不复述输入、也不猜成别的段。

    `strict=False` 是有意的：`10.10.10.5/24` 这种顺手敲出来的写法，按它表达的那一段
    （`10.10.10.0/24`）来扫，比抛一句 "has host bits set" 更贴近意图。
    """
    raw = (text or "").strip()
    if not raw:
        raise HTTPException(status_code=422, detail="请输入要探测的网段，例如 10.10.10.0/24")
    try:
        net = ipaddress.ip_network(raw, strict=False)
    except ValueError:
        raise HTTPException(status_code=422,
                            detail="这一栏读不成网段，请用 CIDR 写法，例如 10.10.10.0/24")
    if net.version != 4:
        raise HTTPException(status_code=422, detail="地址探测只支持 IPv4 网段")
    return net


def _hosts_of(g: dict, skip: set[int]) -> list[str]:
    """这一组本轮要发 ICMP 的地址清单：`可分配区间 ∪ 补录 − 移除 − 网关`。

    区间与特殊 IP 的并集只有一份算式（`segments.IpPool`），这里只是把它摊成清单——
    网段规划页的"可用 IP 池"与这一轮实际发包必须数出同一批地址，否则页面上"46 枚可用"
    的标签点下去打出 510 个包那种事就会重演。

    登记的网关在 `skip` 里：它不是可分配地址，答不响应都不该进"空闲/冲突"的计数，
    只当参照地址用（见 `_witnesses`）。

    **用户自己敲的 CIDR 不扣移除清单**（`from_free`）：那一条的范围是他点名的"整段都扫"，
    而「特殊 IP 移除」说的是这条规划不再把它分给人，不是"这枚地址不存在、别去看它"。
    """
    out = {n for n in range(g["lo"], g["hi"] + 1) if n not in skip}
    if not g["from_free"]:
        out -= g["excluded"]
    out |= {n for n in g["extra"] if n not in skip}
    return [str(ipaddress.ip_address(n)) for n in sorted(out)]


def _union_size(ranges: list[tuple[int, int]]) -> int:
    """几段整数区间去重后一共多少枚地址。用来在物化清单之前判单次上限：
    多条规划叠着选、或标签与自由网段重叠时，按并集算才不把同一段地址数两遍。"""
    total = 0
    lo = hi = None
    for start, end in sorted(ranges):
        if lo is None:
            lo, hi = start, end
            continue
        if start > hi + 1:
            total += hi - lo + 1
            lo, hi = start, end
        else:
            hi = max(hi, end)
    if lo is not None:
        total += hi - lo + 1
    return total


def _witnesses(gateways: list[str], ledger_in_net: list[str]) -> list[str]:
    """参照地址：登记的网关 + 段内的台账地址，最多 `_WITNESS_MAX` 枚。

    它们只回答一个问题——"一枚都没响应，究竟是没人用，还是这条路不通"。
    网关与台账地址都是**已知该活着**的地址，它们答话就证明 ICMP 过得去。
    自由网段没有登记网关，能用的就只有段内的台账地址；一个都没有就没有参照。
    """
    out: list[str] = []
    out += [gw for gw in gateways if _parsable(gw) and gw not in out]
    out += [ip for ip in ledger_in_net if ip not in out][: _WITNESS_MAX - len(out)]
    return out[:_WITNESS_MAX]


def _ping(ip: str) -> str:
    """一枚地址的结论：`alive` / `dead` / `inconclusive`。

    inconclusive 只在进程超时或输出读不懂时出现——那是"没测出来"，绝不能当"无响应"落库。
    """
    if sys.platform == "win32":
        argv = ["ping.exe", "-n", "1", "-w", str(_PING_WAIT_MS), ip]
    else:                              # 后端部署到网段内的 Linux 主机上时，同一套判定照用
        argv = ["ping", "-c", "1", "-W", "1", ip]
    try:
        p = subprocess.run(argv, capture_output=True, shell=False,
                           timeout=_PING_HARD_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return "inconclusive"
    text = p.stdout.decode("gbk" if sys.platform == "win32" else "utf-8", "replace")
    if _REPLY_RE.search(text):
        return "alive"
    if p.returncode != 0:
        return "dead"
    # rc=0 却没看到 TTL=：能认出"一个都没收到"才判无响应，认不出的文面不猜
    return "dead" if ("已接收 = 0" in text or "Received = 0" in text
                      or "100% loss" in text) else "inconclusive"


def _sweep(ips: list[str], deadline: float) -> dict[str, str]:
    """并发发 ICMP，返回 {地址: 结论}。预算用完就不再提交新地址，缺的那些按"没测"处理。

    **没答话的地址要再问一次**才允许落库。现场实测过：同一次批次里 `198.51.101.167`
    在 4 号段那一趟答了话、在 11 号段那一趟没答，于是同一个地址同时留下
    `occupied` 和 `zombie` 两行——单发一枚 ICMP 就是有这种丢包率，而"无响应"这一档
    写下去的代价最坏：活机器会被判成僵尸 IP，已用地址会被推荐成分配候选。
    再问一次只对着没答话的那些发（答过话的 30ms 就回来了，不重复花），代价是
    全段无响应时耗时翻倍，实测 506 枚从 5s 变 10s，仍在预算内。
    """
    out = _sweep_once(ips, deadline)
    retry = [ip for ip, st in out.items() if st != "alive"]
    if retry:
        for ip, st in _sweep_once(retry, deadline).items():
            # 第二次答了话就改判；两次都没答话才记成无响应，第二次没测出来则保留第一次的结论
            if st == "alive":
                out[ip] = "alive"
            elif st != "inconclusive":
                out[ip] = st
    return out


def _sweep_once(ips: list[str], deadline: float) -> dict[str, str]:
    out: dict[str, str] = {}
    with ThreadPoolExecutor(WORKERS) as ex:
        futs = {}
        for ip in ips:
            if time.monotonic() > deadline:
                break
            futs[ex.submit(_ping, ip)] = ip
        for fut in as_completed(futs):
            out[futs[fut]] = fut.result()
    return out


def _witness_prove(wit: list[str], results: dict[str, str], deadline: float) -> bool:
    """参照地址只要有一枚答话就算通道可用。

    走 `_sweep`，所以同样吃"无响应再问一次"这条规矩；答过话的地址要把结论写回本轮结果，
    免得同一个地址在参照这一侧记成"活着"、在段里那一侧记成"无响应"。
    """
    if any(results.get(w) == "alive" for w in wit):
        return True
    for ip, st in _sweep([w for w in wit if results.get(w) != "alive"], deadline).items():
        if st != "inconclusive":
            results[ip] = st
        if results.get(ip) == "alive":
            return True
    return False


def _arp_table() -> dict[str, str]:
    """本机 ARP 表 {地址: MAC}。纯本地读，一个包都不发；读失败给空表，探测照做。"""
    try:
        p = subprocess.run(["arp", "-a"], capture_output=True, shell=False, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    text = p.stdout.decode("gbk" if sys.platform == "win32" else "utf-8", "replace")
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = _ARP_RE.match(line.strip())
        if m:
            out.setdefault(m.group(1), re.sub(r"[-: ]", ":", m.group(2)).upper())
    return out


def _assets_map(cur) -> dict[str, list[dict]]:
    """台账地址 → 登记在这枚地址上的机器（名称、资产类型、负责人、用途、网卡 MAC）。

    主 IP 与附加 IP 都算占用了这个地址；一台机器多个地址、一个地址多台机器都登记得出来，
    所以两边都是清单。负责人取显示名、没有显示名才退回登录名——与台账页同一口径（`users o`）。
    `mac` 是 PVE 配置里 net0 那枚（同步时读回、写进 `vms.mac`），它是台账登记的网卡地址，
    与"本机 ARP 看到的邻居"是两件事，谁顶谁由 `_row_mac()` 判，这里只负责把原件带回来。

    两句合成一句 `UNION ALL` 发出去：这一只游标到 MySQL 单趟 32 ms，原先各发一次就是两趟。
    两段的行必须逐栏对齐，第二段的表前缀换成 `i`，其余一字照抄——差一栏就会串位。
    """
    sel = ("SELECT {src}.ip AS ip, v.name AS name, v.owner_type AS owner_type, "
           "v.purpose AS purpose, v.mac AS mac, "
           "COALESCE(NULLIF(o.display_name, ''), o.username) AS owner "
           "FROM {join} LEFT JOIN users o ON o.id = v.owner_user_id{where}")
    # 已回收的机器不参与归属：它已经不存在，扫到这个地址应当说"台账没登记"，
    # 而不是把一台早就清掉的机器认成它的主人
    cur.execute(sel.format(src="v", join="vms v",
                           where=" WHERE v.ip IS NOT NULL AND v.ip <> ''"
                                 " AND v.asset_status <> 'recycled'")
                + " UNION ALL "
                + sel.format(src="i", join="vm_ips i JOIN vms v ON v.id = i.vm_id",
                             where=" WHERE v.asset_status <> 'recycled'"))
    rows = cur.fetchall()
    out: dict[str, list[dict]] = {}
    named: dict[str, set[str]] = {}
    for r in rows:
        ip = (r["ip"] or "").strip()
        # 写歪的地址不参与核对：它落在任何池子之外，本轮也没朝它发过包
        if not _parsable(ip):
            continue
        if r["name"] in named.setdefault(ip, set()):
            continue          # 同一台机器把主 IP 又填进附加地址，不重复占一行
        named[ip].add(r["name"])
        out.setdefault(ip, []).append(
            {"name": r["name"], "owner_type": r["owner_type"],
             "owner": r["owner"], "purpose": r["purpose"], "mac": r["mac"]})
    return out


def _parsable(ip: str) -> bool:
    try:
        ipaddress.ip_address(ip)
        return True
    except ValueError:
        return False


def _counts(states: list[str]) -> dict[str, int]:
    return {s: states.count(s) for s in STATES}


def _row_mac(arp: str | None, assets: list[dict]) -> tuple[str | None, str | None]:
    """这一行的 MAC 用哪个值、它是哪儿来的。返回 `(mac, 来源)`，来源给页面标注用。

    两个来源不是一回事，优先级是死的：
      `arp`——本轮 ICMP 之后从本机 ARP 表读到的邻居，是链路层的现读证据；只有同一二层才拿得到，
        跨路由或走隧道时结构性为空（这台开发机的 198.51.100.0/23 就整段走隧道，一条都没有）。
      `ledger`——台账登记在这枚地址上的机器的网卡 MAC（PVE 配置 net0，`vms.mac`）。
        它是登记值不是本轮测到的邻居，所以只在 ARP 空着时才顶上，且不写进 `ip_scan_results.mac`：
        台账改了这里跟着变，库里那份才会跟着下一轮实扫走，落两份必然脱节。

    台账上一枚地址挂着多台机器且各说一个 MAC 时**留空**——挑一台的网卡顶上就是凑数，
    那种地址本来就该看 `conflict` 那一档。空闲行没有台账归属（`assets` 为空），恒为空。
    """
    if arp:
        return arp, "arp"
    vals = {a.get("mac") for a in assets if a.get("mac")}
    if len(vals) == 1:
        return next(iter(vals)), "ledger"
    return None, None


def _state_of(alive: bool, listed: bool) -> str:
    if alive:
        return "occupied" if listed else "conflict"
    return "zombie" if listed else "free"


def _restate(state: str, listed: bool) -> str:
    """读库里那一行时，拿**今天**的台账把四态重算一遍。

    库里存的是扫的那一刻的结论，两件事挤在一个键里：叫不叫得应（只有实扫知道，照用）
    和登没登记（台账一直在改）。拿旧的那一份去数「冲突风险」，就等于要求他补完登记
    再扫一遍才降得下来——账是本日账，不该跟着上星期的快照走。
    """
    return _state_of(state in ALIVE_STATES, listed)


def _scan_groups(cur, cidr: str | None, segment_ids: list[int]) -> list[dict]:
    """本轮实扫哪几组（每组给出整数区间、补录与移除两份清单，地址清单由调用方判过上限才物化）。

    三种目标来源，语义各不相同，措辞也不许混：
      点选的规划条目 → 只扫这条规划**实际管到的地址**（可分配范围 ∪ 特殊 IP 补录 − 移除）；
      用户自己敲的 CIDR → 整段，**在不在规划里都照扫**（第四十五轮他点名的行为），
        特殊 IP 两份清单都不参与——他敲的那一段范围就是他要的答案；
      两者都不给 → 每条启用规划各自的池子，一条不落。

    一条待扫范围 = 一个 group。同一个 CIDR 登记成两条规划时（现场 4 号「测试-开发」与
    11 号「示例网络」同为 `198.51.100.0/23`），整段那一档它们的地址清单是同一批，
    合成一组：分两趟发既多打一倍包，又会因单发丢包让同一枚地址留下互相矛盾的两行。
    各扫自己的可分配范围时两条池子本就不重叠（写入时 `_check_overlap` 把住了），
    所以分组键是「CIDR + 区间」而不是 CIDR。
    `ids` 只用于「这条 CIDR 登记过没有」与参照地址，写库走 `_attribution()` 另算。
    """
    cols = ("SELECT id, cidr, gateway, purpose, status, alloc_start, alloc_end "
            "FROM network_segments ORDER BY id")
    cur.execute(cols)
    plans = cur.fetchall()
    ov = overrides_of(cur)          # 补录与移除：池子算式在这一页也算同一份
    groups: dict[tuple, dict] = {}

    def group_for(net, lo: int, hi: int, registered: bool, free: bool) -> dict:
        key = (net.with_prefixlen, lo, hi, free)
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "cidr": net.with_prefixlen, "net": net, "lo": lo, "hi": hi,
                "ids": [], "gateways": [], "purposes": [],
                "registered": registered, "from_free": free,
                "extra": set(), "excluded": set()}
        g["registered"] = g["registered"] or registered
        return g

    def add(g: dict, plan: dict) -> None:
        """把一条规划并进组里：区间照旧，特殊 IP 按同一份算式并进来。"""
        pool = pool_of(plan, ov)
        g["extra"] |= {n for n in pool.added if not pool.lo <= n <= pool.hi}
        g["excluded"] |= {n for n in pool.removed if pool.lo <= n <= pool.hi}
        _merge_group(g, plan)

    by_id = {p["id"]: p for p in plans}
    if segment_ids:
        for pid in segment_ids:
            plan = by_id.get(pid)
            if plan is None:
                raise HTTPException(status_code=422,
                                    detail="这条网段规划不存在，请重新选择")
            net = ipaddress.ip_network(plan["cidr"], strict=False)
            lo, hi = _pool_range(net, plan["alloc_start"], plan["alloc_end"])
            add(group_for(net, lo, hi, True, False), plan)
    elif cidr is None:
        rows = [p for p in plans if p["status"]]
        if not rows:
            raise HTTPException(status_code=422, detail="一条启用中的网段都没有，本轮无从探测")
        for p in rows:
            net = ipaddress.ip_network(p["cidr"], strict=False)
            lo, hi = _pool_range(net, p["alloc_start"], p["alloc_end"])
            add(group_for(net, lo, hi, True, False), p)
    if cidr is not None:
        net = _net_of(cidr)
        lo, hi = _pool_range(net, None, None)      # 自己敲的段没有"可分配范围"这回事，整段扫
        hits = [p for p in plans if _same_net(p["cidr"], net)]
        g = group_for(net, lo, hi, bool(hits), True)
        for p in hits:
            _merge_group(g, p)      # 只并网关与标签（参照地址、卡片描色），特殊 IP 不参与整段扫描

    return list(groups.values())


def _same_net(raw: str, net) -> bool:
    """这条登记的 CIDR 与待扫的那段是不是同一段（写法差异按解析后的网络比）。"""
    try:
        return ipaddress.ip_network(raw, strict=False) == net
    except ValueError:
        return False


def _merge_group(g: dict, plan: dict) -> None:
    """把一条规划并进待扫网段：网关并集合、标签按出现顺序去重，一条规划一个都别丢。"""
    g["ids"].append(plan["id"])
    gw = (plan["gateway"] or "").strip()
    if gw and gw not in g["gateways"]:
        g["gateways"].append(gw)
    purpose = (plan["purpose"] or "").strip()
    if purpose and purpose not in g["purposes"]:
        g["purposes"].append(purpose)


def _attribution(cur) -> list[tuple[ipaddress.IPv4Network, int]]:
    """留档归属表：`[(网段, 规划编号)]` 按前缀从长到短、编号从小到大排好。

    `ip_scan_results` 的唯一键是 `(segment_id, ip)`，`segment_id` 又是指向
    `network_segments` 的非空外键——所以一枚地址要留下档，就必须落到某条规划上。
    取**包含它的那条 CIDR 里最具体的一条**（前缀最长），同前缀时取编号最小的，
    和台账那边 `match_ip` 「嵌套取最长前缀」同一口径。判不出归属的地址本轮不落库，
    页面仍画得出来（结论就在这一次的响应里），`stored` 与 `note` 会把没留档这件事说明白。
    """
    cur.execute("SELECT id, cidr, status FROM network_segments ORDER BY id")
    out: list[tuple[ipaddress.IPv4Network, int]] = []
    for p in cur.fetchall():
        out.append((ipaddress.ip_network(p["cidr"], strict=False), p["id"]))
    out.sort(key=lambda t: (-t[0].prefixlen, t[1]))
    return out


def _owner_of(ip: str, table: list[tuple[ipaddress.IPv4Network, int]]) -> int | None:
    addr = ipaddress.ip_address(ip)
    return next((sid for net, sid in table if addr in net), None)


def _range_text(g: dict) -> str:
    """这一组的「范围」那一栏：整数区间，外加特殊 IP 那两笔账。

    不拿清单的头尾当范围——补录的那几枚本来就在可分配范围之外，用 `ips[0] ~ ips[-1]`
    会说成一条连续的跨度，看着像整段都扫过了；被除外的地址也照样被这句话盖住。
    """
    if g["lo"] > g["hi"]:
        return g["cidr"]
    text = f"{ipaddress.ip_address(g['lo'])} ~ {ipaddress.ip_address(g['hi'])}"
    bits = []
    if g["extra"]:
        bits.append(f"补录 {len(g['extra'])} 枚")
    if not g["from_free"] and g["excluded"]:
        bits.append(f"除外 {len(g['excluded'])} 枚")
    return f"{text}（{' · '.join(bits)}）" if bits else text


def _verdict_of(g: dict, ips: list[str], got: dict[str, str], witnesses: list[str],
                states: list[str], code: str, stored: int, inconclusive: int,
                note: str | None = None) -> NetVerdict:
    """组装一条网段的结论。措辞按成因分开：`没测出来` 不许混进 `空闲`。"""
    range_text = _range_text(g)
    counts = _counts(states)
    purpose = "、".join(g["purposes"]) or None
    if note is None:
        note = "、".join(f"{STATE_CN[k]} {v}" for k, v in counts.items() if v) \
            or "本轮没有可比对的地址"
        if inconclusive:
            note += (f"；另有 {inconclusive} 枚没测出来（单枚超时或整轮预算用完），"
                     f"不计入空闲，页面上保留的是它们上一轮的记录")
        note += _stored_text(g, stored, len(states))
    return NetVerdict(
        cidr=g["cidr"], purpose=purpose, registered=g["registered"],
        range_text=range_text, verdict=code, addresses=len(got), stored=stored,
        witnesses=witnesses, counts=counts, inconclusive=inconclusive, note=note,
    )


def _stored_text(g: dict, stored: int, judged: int) -> str:
    """留档情况必须显形：自由网段在库里可能压根没有位置，不许让它看起来已经存好了。"""
    if not g["registered"] and stored == 0:
        return (f"；这条网段没有登记在「网段规划」里，{judged} 枚结论只在本轮响应里，"
                f"库里没有留档位置")
    if stored < judged:
        return (f"；其中 {judged - stored} 枚不在任何已登记网段内，库里没有给它们留档位置，"
                f"只在本轮响应里")
    return ""


# ------------------------------------------------------------------ 接口

def _scan_round(req: ScanIn, user: dict) -> ScanOut:
    """探测本轮的几组目标：点选的网段规划（各扫这条规划**实际管到的地址**：可分配范围 ∪ 特殊
    IP 补录 − 移除）、用户自己敲的 CIDR（整段，**不要求登记过**，特殊 IP 两份清单都不参与），
    两者都不给才是全部启用规划。

    同步返回：现场 56 枚地址一轮约 2 秒，整段 /23 约 8 秒，不值得再开一条进度接口。
    批次号是 `<用户名>-<yyyymmddHHMMSS>`——"这一轮是谁扫的"就写在行上，不必另加栏位。

    一轮之内一枚地址只发一次 ICMP：同一段地址被两条规划或"标签 + 自由网段"重复覆盖时，
    分两趟发既多打一倍包，又会因单发丢包让同一枚地址各留一行、一行"在用"一行"僵尸"。
    所以先对去重后的地址发一趟，再把结论摊回去；`totals` 也因此按地址去重后计数，
    几组重叠时不许把同一枚地址数两遍。

    **本轮结果直接跟着响应一起回（`results`）**：自由网段在库里可能压根没有落库位置
    （见 `_attribution()`），让页面再回 `GET /scan/results` 读一次，就等于把刚测出来的
    那一轮丢掉——扫完显示一张空表，比不扫更坏。

    这一轮只有人在页面上点的那一条来路：定时扫描的支路已由第八十四轮整条删净，
    但 `job_runs` 的留痕照记（`fired_by` 恒为 `manual`）——记的是"有人扫过一轮、成没成、多久"这件事实。
    """
    if not _flight.acquire(blocking=False):
        raise HTTPException(status_code=409,
                            detail="已有一轮探测正在发，等它跑完再开下一轮")
    guard = None
    run_id = None
    run_status, run_error, run_rows = "failed", "本轮没有跑完", 0
    try:
        with session() as conn:
            # 发任何一个包之前先抢跨进程的那道锁：生产机上 API 是多 worker，两个人点的请求
            # 可能落在两个 worker 上，同一批地址被两轮同时 ICMP，两边的计数就都不可信
            # （`_flight` 只看得见本进程）。
            guard = jobs.acquire_guard(jobs.JOB_SCAN)
            run_id = jobs.start_run(jobs.JOB_SCAN, "manual", user["username"])
            started = datetime.now()
            batch_id = f"{user['username']}-{started:%Y%m%d%H%M%S}"
            t0 = time.monotonic()
            deadline = t0 + BATCH_BUDGET
            with conn.cursor() as cur:
                groups = _scan_groups(cur, req.cidr, req.segment_ids)
                ledger = _assets_map(cur)
                attr = _attribution(cur)
                # 上限分两道判，各管一件事：
                #   第一道在物化清单**之前**按整数区间并集判——一条不设可分配范围的 /8 有
                #   1600 多万枚地址，先拼成列表再报错会把进程撑死；补录那几十枚不可能撑爆它。
                #   第二道在拼出去重后的清单之后判，报的是本轮真会发出的枚数，含补录。
                span = _union_size([(g["lo"], g["hi"]) for g in groups])
                if span > MAX_ADDRESSES:
                    raise HTTPException(
                        status_code=422,
                        detail=f"本轮目标有 {span} 枚地址，超过单次上限 {MAX_ADDRESSES} 枚，"
                               f"请减少选中的网段或换更小的段（/22 以内）分开扫")
                for g in groups:
                    skip = {int(ipaddress.ip_address(w))
                            for w in g["gateways"] if _parsable(w)}
                    g["hosts"] = _hosts_of(g, skip)
                targets = sorted({ip for g in groups for ip in g["hosts"]},
                                 key=lambda v: int(ipaddress.ip_address(v)))
                if len(targets) > MAX_ADDRESSES:
                    # 补录把清单撑过了上限：这里是真会发出的枚数，报这个数而不是区间的数
                    raise HTTPException(
                        status_code=422,
                        detail=f"本轮目标有 {len(targets)} 枚地址，超过单次上限 {MAX_ADDRESSES} 枚，"
                               f"请减少选中的网段或换更小的段（/22 以内）分开扫")
                got = _sweep(targets, deadline)
                macs = _arp_table()
                now = datetime.now()

                verdicts: list[NetVerdict] = []
                writes: list[tuple] = []
                fresh: dict[str, ScanRow] = {}
                for g in groups:
                    ips = g["hosts"]
                    in_net = sorted((ip for ip in ledger
                                     if ipaddress.ip_address(ip) in g["net"]),
                                    key=lambda v: int(ipaddress.ip_address(v)))
                    wit = _witnesses(g["gateways"], in_net)
                    mine = {ip: got[ip] for ip in ips if ip in got}
                    untested = len(ips) - len(mine)
                    inconclusive = sum(1 for st in mine.values() if st == "inconclusive")
                    alive = sum(1 for st in mine.values() if st == "alive")

                    if alive == 0:
                        # 参照地址答不答话，决定这段是"判不了"还是"全段空闲"
                        if wit and not _witness_prove(wit, got, deadline):
                            # 参照也不答：分不清"没人用"和"这条路不让 ICMP 过"，一行都不写
                            verdicts.append(_verdict_of(
                                g, ips, mine, wit, [], "unreachable", 0,
                                inconclusive=inconclusive + untested,
                                note=(f"段内 {len(mine)} 枚地址与参照地址（{'、'.join(wit)}）"
                                      f"都没有 ICMP 响应：分不清是这段没人用还是这条路不让 "
                                      f"ICMP 过，本段一行未记录")))
                            continue
                        if not wit and mine:
                            verdicts.append(_verdict_of(
                                g, ips, mine, [], [], "unproven", 0,
                                inconclusive=inconclusive + untested,
                                note=(f"段内 {len(mine)} 枚地址都没有 ICMP 响应，而这段没有可参照的"
                                      f"网关或台账地址，无从判断是没人用还是不通，一行未记录")))
                            continue
                        # 参照答了话：它的结论要一起带进本段，同一枚地址不许两边不一致
                        mine = {ip: got[ip] for ip in ips if ip in got}
                        alive = sum(1 for st in mine.values() if st == "alive")

                    states: list[str] = []
                    stored = 0
                    for ip in ips:
                        st = got.get(ip)
                        if st is None or st == "inconclusive":
                            continue      # 没测出来的地址不落库，免得下轮读成"空闲"
                        state = _state_of(st == "alive", ip in ledger)
                        states.append(state)
                        assets = [AssetRef(**a) for a in ledger.get(ip, [])]
                        mac, mac_source = _row_mac(macs.get(ip) if st == "alive" else None,
                                                   ledger.get(ip, []))
                        fresh[ip] = ScanRow(
                            ip=ip, state=state, mac=mac, mac_source=mac_source,
                            assets=assets,
                            last_seen_at=now if st == "alive" else None,
                            row_batch_id=batch_id)
                        sid = _owner_of(ip, attr)
                        if sid is None:
                            continue      # 不在任何已登记网段内：本轮看得见，库里没有它的位置
                        stored += 1
                        writes.append((
                            sid, ip,
                            macs.get(ip) if st == "alive" else None,
                            state, batch_id, now if st == "alive" else None,
                        ))
                    verdicts.append(_verdict_of(g, ips, mine, wit, states, "ok", stored,
                                                inconclusive=inconclusive + untested))
                    log.info("segment_scanned cidr=%s registered=%s range=%s resolved=%d "
                             "responded=%d unresolved=%d witness=%s stored=%d by=%s",
                             g["cidr"], g["registered"],
                             verdicts[-1].range_text, len(mine), alive,
                             inconclusive + untested, wit, stored, user["username"])
                if writes:
                    cur.executemany(
                        "INSERT INTO ip_scan_results (segment_id, ip, mac, hostname, state, "
                        "scan_batch_id, last_seen_at) "
                        "VALUES (%s, %s, %s, NULL, %s, %s, %s) "
                        "ON DUPLICATE KEY UPDATE mac=VALUES(mac), state=VALUES(state), "
                        "scan_batch_id=VALUES(scan_batch_id), last_seen_at=VALUES(last_seen_at)",
                        writes,
                    )
                    # 本轮判出来的态覆盖旧态；本轮没测到的地址保留上一轮的记录，
                    # 页面按 batch_id 显出"这行来自更早的一轮"，不假装它是刚测的。
                # 每个地址只保留最新态（uk_scan_seg_ip），所以本轮没扫到的地址不会消失
            conn.commit()
        # 整轮的数字按地址去重后算：几组目标重叠时（同一段既点了标签又敲了 CIDR），
        # 把各组的计数相加会把同一枚地址数两遍，页面上就会出现对不上的总枚数
        totals = {k: sum(1 for r in fresh.values() if r.state == k) for k in STATES}
        totals["addresses"] = len(targets)
        totals["inconclusive"] = max(len(targets) - len(fresh), 0)
        elapsed = round(time.monotonic() - t0, 2)
        log.info("scan_batch_done batch_id=%s segment_count=%d stored=%d duration_sec=%.2f by=%s",
                 batch_id, len(verdicts), len(writes), elapsed, user["username"])
        rows = [fresh[ip] for ip in sorted(fresh, key=lambda v: int(ipaddress.ip_address(v)))]
        run_status, run_error, run_rows = "ok", None, len(writes)
        return ScanOut(batch_id=batch_id, started_at=started, elapsed_sec=elapsed,
                       verdicts=verdicts, totals=totals,
                       results=ResultsOut(
                           scanned_at=now, batch_id=batch_id, total=len(rows),
                           counts={k: sum(1 for r in rows if r.state == k) for k in STATES},
                           stale=0, rows=rows[:_RESULTS_LIMIT_MAX]))
    except jobs.Busy:
        # 别的进程上已经有一轮在发（`jobs.acquire_guard` 没抢到那道跨进程命名锁），本轮一个包都没发。
        # 不再往 `job_runs` 补 `skipped` 行：那一行是给"到点自己动、没人看着屏幕"的排程侧写的，
        # 而现在点这颗按钮的人当场就读得到这句 409。
        raise HTTPException(status_code=409,
                            detail="已有一轮探测正在发（另一个进程上的那一轮），等它跑完再开下一轮")
    except HTTPException as exc:
        # 超限、没有可扫的段……这一轮确实起跑过却没成，`error` 记的就是接口给的那句中文
        run_error = str(exc.detail)
        raise
    except Exception as exc:  # noqa: BLE001 - 留痕要把任何一档挂法记下来
        run_error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if run_id is not None:
            jobs.finish_run(run_id, jobs.JOB_SCAN, run_status,
                            rows_written=run_rows, error=run_error)
        if guard is not None:
            guard.release()
        _flight.release()


@router.post("/scan", response_model=ScanOut)
def run_scan(req: ScanIn, user: dict = Depends(editor_user)):
    """页面上那一点。范围、上限、单飞与留痕全在 `_scan_round` 里——那是探测唯一的起跑入口。"""
    return _scan_round(req, user)


def _plan_ids_for(cur, cidr: str | None) -> list[int]:
    """这条 CIDR 上有几条规划就都算进来；留空 = 库里全部规划。

    读侧不挑启用还是停用：停用的规划底下可能还压着上一轮的记录，页面要说"库里没有"
    也得是真没有，不能因为这条规划停用了就把它的数据说成不存在。
    填了却没登记过不是错——库里确实没有它的档，给空清单，页面照实说。

    取的是**有交集**的规划，不是"恰好等于这条 CIDR"的那条：写侧会把敲进来的段按最深
    规划拆开归档（`198.51.101.0/28` 落在 4 号的 `198.51.100.0/23` 里就记到 4 号），读侧要按
    同一条规则找回来，否则刚存下的行会凭空读不到——明明留了档，接口却说没有。
    """
    cur.execute("SELECT id, cidr FROM network_segments ORDER BY id")
    rows = cur.fetchall()
    if cidr is None:
        return [r["id"] for r in rows]
    net = _net_of(cidr)
    ids: list[int] = []
    for r in rows:
        plan = ipaddress.ip_network(r["cidr"], strict=False)
        if plan.version != net.version:
            continue
        # 两个网段要么嵌套要么不相交，所以这两句就等价于"有交集"
        if net.subnet_of(plan) or plan.subnet_of(net):
            ids.append(r["id"])
    return ids


@router.get("/scan/results", response_model=ResultsOut)
def scan_results(cidr: str | None = None, limit: int = _RESULTS_LIMIT_MAX,
                 user: dict = Depends(current_user)):
    """这条网段里每一枚地址**最近一次被测到**的结论；`cidr` 留空 = 库里所有规划记录。

    这个接口读的是库，所以只有落在已登记规划范围内的地址有档可读
    （`ip_scan_results` 的键是 `(segment_id, ip)`，没登记过的网段没有留档位置）。
    刚扫完那一轮走的是 `POST /scan` 响应里的 `results`，不会到这里来读空表。

    每行只保留自己最近一次的态（唯一键 `uk_scan_seg_ip`），换了网段以后再读，
    这一轮没覆盖到的地址仍留着上一轮的记录——`row_batch_id` 与 `stale` 就是为了让这种行
    在页面上显出来，而不是让人以为整段都是刚测的。

    同一条 CIDR 可以登记成多条规划（现场 4 号与 11 号同为 `198.51.100.0/23`），所以把它们
    的行合起来**按地址去重**（取写入时间最新的那一次结论），计数与 `stale` 都在去重后的
    集合上算——不然 `198.51.100.0/23` 的数会凭空翻一倍。

    问的是一段比规划更窄的范围时（`198.51.101.0/28` 压在 `198.51.100.0/23` 里），只回这段
    内的地址：留档挂在最深规划名下，但页面问的是这 14 枚，不能把整段 /23 的历史一并端出来。
    """
    limit = max(1, min(limit, _RESULTS_LIMIT_MAX))
    wanted = _net_of(cidr) if cidr else None
    with session() as conn:
        with conn.cursor() as cur:
            ids = _plan_ids_for(cur, cidr)
            if not ids:
                return ResultsOut(scanned_at=None, batch_id=None, total=0,
                                  counts={k: 0 for k in STATES}, stale=0, rows=[])
            ph = ",".join(["%s"] * len(ids))
            cur.execute(
                "SELECT ip, state, mac, scan_batch_id, last_seen_at, updated_at "
                f"FROM ip_scan_results WHERE segment_id IN ({ph}) "
                "ORDER BY INET_ATON(ip), updated_at DESC", ids)
            picked: dict[str, dict] = {}
            for r in cur.fetchall():
                if wanted is not None and ipaddress.ip_address(r["ip"]) not in wanted:
                    continue
                picked.setdefault(r["ip"], r)   # 同一枚地址取最近一次写入的结论
            ledger = _assets_map(cur)
            rows = sorted(picked.values(), key=lambda r: int(ipaddress.ip_address(r["ip"])))
            # 行上的态与它旁边的 `assets[]` 得是同一份真相：先拿今天的台账重算再数，
            # 否则会出现「未登记占用」的徽标底下摆着两台登记在册的机器
            for r in rows:
                r["state"] = _restate(r["state"], r["ip"] in ledger)
                # MAC 与行上的归属同一时刻算：库里那一栏只有本机 ARP 命中的时候才有值，
                # 跨路由（走隧道）的段结构性为空，此时才拿台账登记的网卡顶上，见 `_row_mac`
                r["mac"], r["mac_source"] = _row_mac(r["mac"], ledger.get(r["ip"], []))
            counts = {k: sum(1 for r in rows if r["state"] == k) for k in STATES}
            total = len(rows)
            latest = max((r["updated_at"] for r in rows), default=None)
            batch_id, cur_rows = None, 0
            if latest:
                # 最新批次 = `updated_at` 最大的那行所属的批次；其余行是更早几轮留下的
                batch_id = next(r["scan_batch_id"] for r in rows if r["updated_at"] == latest)
                cur_rows = sum(1 for r in rows if r["scan_batch_id"] == batch_id)
            stale = max(total - cur_rows, 0)
    return ResultsOut(
        scanned_at=latest, batch_id=batch_id, total=total, counts=counts, stale=stale,
        rows=[ScanRow(
            ip=r["ip"], state=r["state"], mac=r["mac"], mac_source=r["mac_source"],
            assets=[AssetRef(**a) for a in ledger.get(r["ip"], [])],
            last_seen_at=r["last_seen_at"], row_batch_id=r["scan_batch_id"])
            for r in rows[:limit]],
    )


def risk_counts(cur) -> dict:
    """那一手数本身。**只读库**：每枚地址最近一次被测到的结论 × 今天的台账。
    `GET /scan/risk` 与通知中心的待办读的都是这一句——两条路各算一遍就会有一天数不一样。
    返回的是 `RiskOut` 那五栏，字段名与它逐字对齐，接口层只剩一次构造。

    这一句要的是四个数，不是那 509 行，所以去重与相加都留在库里（第九十七轮实测）：
    原先把每枚地址那一行都端回 Python 再数，509 行在这条链路上要多走 60 ms；
    库里聚合成一行回来只要 46 ms。「登记在册」那只判据仍然只有 `_assets_map` 一份——
    这里拿的是它的键，不是重抄一遍联表。规划 id 也不再单发一条 `SELECT id`：
    留空时那句返回的就是全部规划，直接写成子查询。

    `ALIVE_STATES` 写进句子而不是占位符（那是代码里的枚举，不是谁敲进来的），
    于是全句剩下的参数只有台账那份清单，而且它在句里**出现两次**——给少一份整句错位。
    """
    ledger = _assets_map(cur)
    ips = sorted(ledger)
    alive = ",".join(f"'{s}'" for s in ALIVE_STATES)
    # 台账为空时这一句恒假：每一枚有应答的地址都算冲突、僵尸为 0，
    # 与 Python 里"空集合不含任何地址"是同一条结论。`IN ()` 是语法错误，不能那么写。
    listed = f"ip IN ({','.join(['%s'] * len(ips))})" if ips else "0"
    cur.execute(
        "SELECT COUNT(*) AS addresses, MAX(updated_at) AS scanned_at, "
        # SUM() 回来的是 DECIMAL，而 `RiskOut` 那两栏是 int——在库里就 CAST 成整数，
        # 别让 Python 再抄一遍转换
        f"       CAST(COALESCE(SUM(state IN ({alive}) AND NOT ({listed})), 0) AS SIGNED)"
        " AS conflict, "
        f"       CAST(COALESCE(SUM(({listed}) AND state NOT IN ({alive})), 0) AS SIGNED)"
        " AS zombie "
        "  FROM (SELECT ip, state, updated_at,"
        "               ROW_NUMBER() OVER"
        "                 (PARTITION BY ip ORDER BY updated_at DESC, id DESC) AS rn"
        "        FROM ip_scan_results"
        "        WHERE segment_id IN (SELECT id FROM network_segments)) t "
        "  WHERE rn = 1", tuple(ips) * 2)
    got = cur.fetchone()
    return {
        "scanned": got["addresses"] > 0,
        "scanned_at": got["scanned_at"],
        "addresses": got["addresses"],
        "conflict": got["conflict"],
        "zombie": got["zombie"],
    }


@router.get("/scan/risk", response_model=RiskOut)
def scan_risk(user: dict = Depends(current_user)):
    """「冲突风险」「僵尸 IP」两张卡的一手数，判据是第五十一轮他点的那两句：
    有应答却没登记 = 冲突风险；登了记却叫不应 = 僵尸 IP。

    取**每枚地址最近一次被测到的结论**，按地址去重：现场 4 号与 11 号两条规划同为
    `198.51.100.0/23`，按段各数一遍会凭空翻倍（`/scan/summary` 那个 263 就是这么来的）。
    读的是库里全部规划（含停用的），与 `GET /scan/results` 留空同一套找档规则。

    台账按**今天**的账算（`_restate`）：他在台账里把一台机器补完登记，这个数当场就降，
    不必再扫一轮——应答那一半只有实扫知道，登记那一半不该跟着上周的快照走。

    通道没被自证的那几段一行都不写，那些地址压根不在分母里，所以这里说不出"测不出"；
    库里一行都没有时 `scanned=false`，页面必须画「—」并写「尚未实扫」，不许用 0 冒充。
    """
    with session() as conn:
        with conn.cursor() as cur:
            return RiskOut(**risk_counts(cur))


@router.get("/scan/summary", response_model=SummaryOut)
def scan_summary(user: dict = Depends(current_user)):
    """每条已登记网段的最新一轮汇总，给页面顶部那两张 KPI 用。

    库里一行都没有时 `scanned=False`——页面必须把「冲突风险」「僵尸 IP」画成「—」并说
    "尚未实扫"，而不是显示 0 让人以为"没有冲突"。
    """
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, cidr, purpose, color FROM network_segments ORDER BY id")
            segs = cur.fetchall()
            cur.execute("SELECT segment_id, state, COUNT(*) AS c FROM ip_scan_results "
                        "GROUP BY segment_id, state")
            agg: dict[int, dict] = {}
            for r in cur.fetchall():
                d = agg.setdefault(r["segment_id"], {"counts": {k: 0 for k in STATES},
                                                     "n": 0})
                d["counts"][r["state"]] = r["c"]
                d["n"] += r["c"]
            cur.execute("SELECT segment_id, MAX(updated_at) AS at FROM ip_scan_results "
                        "GROUP BY segment_id")
            for r in cur.fetchall():
                agg[r["segment_id"]]["at"] = r["at"]
            cur.execute(
                "SELECT r.segment_id AS id, MAX(r.scan_batch_id) AS b "
                "FROM ip_scan_results r "
                "JOIN (SELECT segment_id, MAX(updated_at) AS m FROM ip_scan_results "
                "      GROUP BY segment_id) x "
                "  ON x.segment_id = r.segment_id AND x.m = r.updated_at "
                "GROUP BY r.segment_id")
            for r in cur.fetchall():
                agg[r["id"]]["batch"] = r["b"]
    out = [
        SummarySeg(
            id=s["id"], cidr=s["cidr"], purpose=s["purpose"], color=s["color"],
            scanned_at=agg.get(s["id"], {}).get("at"),
            batch_id=agg.get(s["id"], {}).get("batch"),
            addresses=agg.get(s["id"], {}).get("n", 0),
            counts=agg.get(s["id"], {}).get("counts", {k: 0 for k in STATES}),
        ) for s in segs
    ]
    latest = max((s.scanned_at for s in out if s.scanned_at), default=None)
    return SummaryOut(
        scanned=latest is not None, scanned_at=latest,
        batch_id=next((s.batch_id for s in out if s.scanned_at == latest), None),
        segments=out,
        totals={k: sum(s.counts[k] for s in out) for k in STATES},
    )
