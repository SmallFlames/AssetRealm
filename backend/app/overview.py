"""总览页聚合接口：GET /api/overview —— 一次请求给出一整页的真数。

设计上有三条是硬的：

一、**这里一个数都不重新发明**。台账规模、电源构成、环境分布来自 `vms` 的既有列；
地址那几项直接调 `app.segments` 那份池子算式（可分配 =（区间 ∪ 补录）− 移除 − 网关），
所以总览上的「已登记 / 可分配」与网段规划页、地址探测页必然同数；节点身份沿用
(数据源, 节点) 这一对，与台账聚合、物理机面板同一个键。

二、**近 30 天的规模曲线不落新表**。`vm_change_logs` 里本来就有事实流：同步纳管一台写一行
`field='纳管'`，人工登记写一行 `field='台账记录'`（`new_value='手动录入'`），注销写一行
`field='台账记录'`（`new_value='已删除'`，且 `vm_id` 随外键置空但行留着）。
今日台数 −（此后每天的建档 − 注销）逐日回推，就是历史。这是"落事实不落结论"的用法：
库里存的是发生过的动作，不是别人算好的结论。反推成立的前提是留痕完整，所以接口把
留痕覆盖起点一并下发（`growth.covered_from`），早于它的那几天给 `total=null`，
页面画不出来就画不出来，不拿第一天的值往前平推。

三、**读不到的东西由接口自己说是读不到的**。`resources_ready=false` 加一句原因，
就是「资源运行态势」那一块本轮没接真数的自证——页面顶上的徽标摘掉不等于它变真了。

对库只有 SELECT；对 PVE 一个请求都不发（现读节点指标是 `/api/nodes` 的事，
打开总览页不该顺手去拨他的管理口）。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import jobs, segments
from .db import session
from .deps import current_user
from .ledger import ENVS

router = APIRouter(tags=["总览"])

# 规模曲线往回看多少天。含今天，所以 30 就是 30 个点。
GROWTH_DAYS = 30

# 建档与注销的判据。写成一处，接口回推和 `covered_from` 用的是同一段条件——
# 两处各写一份，就会有一处数多了、另一处数少了，而曲线看上去还是平的。
# 注意不能按 `action='create'` 数：人工登记是一栏一行（`ledger.py` 每台写 N 行 create），
# 只有 `field='台账记录'` 那一行才是"这台机器进了台账"。
ADDED_SQL = ("(l.field = '纳管' OR (l.field = '台账记录' AND "
             "(l.new_value = '手动录入' OR l.action = 'create')))")
# 移出纳管有两条路，各数一次：
#   1. 台账记录被删除——但删的是一条已回收的记录时不算：它在回收那一刻就已经移出了，
#      删记录只是清理留痕（删除审计的旧值记着当时的资产状态，已回收的写的是「已回收」）；
#   2. 回收确认处置——资产状态变成「已回收」那一条。已回收是终态，一台机器只会有一条。
# 少了第 2 条，今天的总数（不含已回收）与按留痕回推的历史曲线就会差出回收的台数。
REMOVED_SQL = ("((l.field = '台账记录' AND (l.new_value = '已删除' OR l.action = 'delete') "
               "AND COALESCE(l.old_value, '') <> '已回收') "
               "OR (l.field = '资产状态' AND l.new_value = '已回收'))")

# 台账里没选标签分类的规划条目归到这一档。文案由接口给，页面不再自己写一句"未分类"，
# 否则两处措辞迟早分家。
UNLABELED_GROUP = "（未标注标签）"


class NodeRowOut(BaseModel):
    source_host_id: int | None
    source_host_name: str | None
    node: str
    vms: int
    # 这一台节点最近一次被同步确认存在的时刻；null = 台账上这个节点的机器从没同步见过
    last_seen_at: str | None
    # 最近两个同步周期内见过 = 本轮还在
    seen: bool


class NodesOut(BaseModel):
    total: int            # 台账上出现过的 (数据源, 节点) 组合数
    seen: int             # 其中本轮同步仍确认得到的
    sources: int          # 启用中的数据源数
    connected: int        # 其中上次验证连通的
    last_sync_at: str | None
    period_minutes: int
    items: list[NodeRowOut]
    # 一台虚拟机都不挂的节点不会进这张表（库里没有节点建档，只有台账上的节点归属），
    # 手动登记的机器 source_host_id 为空，也不计入节点数——这句话由接口说，不让页面猜
    note: str


class PowerOut(BaseModel):
    total: int
    running: int
    stopped: int
    unseen: int           # 数据源上已经读不到：这一档的电源值是最后一次同步留下的，不算当前状态
    unseen_note: str


class EnvOut(BaseModel):
    key: str | None       # null = 台账上还没登记资产标签
    label: str
    count: int


class AddressGroupOut(BaseModel):
    name: str             # 标签分类（network_segments.purpose）；未标注的归到一句中文里
    segments: int
    planned: int
    registered: int


class AddressesOut(BaseModel):
    segments: int         # 启用中的规划条目数
    disabled_segments: int
    planned: int          # 可分配地址总数（启用中条目）
    registered: int       # 台账上登记了、且落在启用中规划范围内的地址数
    free: int             # planned − registered − 网关占用，与 /segments/pools 同一只算式
    off_plan: int         # 台账上有、但不落在任何规划范围内的地址数
    groups: list[AddressGroupOut]


class GrowthPointOut(BaseModel):
    day: date
    total: int | None     # null = 那一天早于留痕覆盖起点，无从还原，页面就不画这个点
    added: int
    removed: int


class GrowthOut(BaseModel):
    days: list[GrowthPointOut]
    added: int            # 窗口内的建档笔数（留痕里看得见的）
    removed: int          # 窗口内的注销笔数
    net: int              # = added − removed = end_total − start_total
    start_total: int | None   # 窗口第一天前一天的收工规模；留痕没覆盖整个窗口则为 null
    end_total: int        # = 今日纳管台数（台账行数减去已回收），与 KPI「纳管虚拟机」同一个数
    covered_from: date | None
    window_days: int


class OverviewOut(BaseModel):
    sampled_at: str
    assets: int
    nodes: NodesOut
    power: PowerOut
    environments: list[EnvOut]
    addresses: AddressesOut
    growth: GrowthOut
    # 「资源运行态势」本轮未接真数：这块的百分比与趋势线仍来自前端设计稿
    resources_ready: bool
    resources_note: str


def _int(v) -> int:
    return int(v or 0)


def _stamp(v: datetime | None) -> str | None:
    return v.strftime("%Y-%m-%d %H:%M") if v else None


# 纳管范围：已回收的机器已经从 PVE 上清掉，台账只留痕、不再纳管，总览里不数它们。
# 总数、电源三档、环境分布、节点台数都用这一处条件——任何一处漏掉，几个数就对不上。
# 被同号新机器取代的行不在这里排除：它们带着 missing_since，本来就归「数据源未见」，
# 是需要有人看一眼的异常，不是已经闭环的记录。
_MANAGED = "asset_status <> 'recycled'"


def _globals(cur) -> dict:
    """整页"只回一行"的那些数，一条 SELECT 拿完。

    台账规模、电源构成、资产标签分布、数据源汇总，再加上服务端那一刻的 `NOW()`——
    合起来是**一趟往返**。分开写就是四五趟，而 96/97 轮量过的代价模型摆在那儿：
    这一页的等待按往返数算，不按 SQL 长短算。`NOW()` 由服务端给也是同一层意思：
    同一次请求里"现在"只能有一个瞬间，否则「最近两个同步周期内见过」会和各卡的时间戳分家。
    """
    cur.execute(
        "SELECT NOW() AS sampled_at, v.*, h.*"
        " FROM (SELECT COUNT(*) AS total,"
        "       SUM(missing_since IS NULL AND power_state = 'running') AS running,"
        "       SUM(missing_since IS NULL AND power_state = 'stopped') AS stopped,"
        "       SUM(missing_since IS NOT NULL) AS unseen,"
        "       SUM(env = 'prod') AS prod, SUM(env = 'test') AS test,"
        "       SUM(env = 'dev') AS dev, SUM(env = 'demo') AS demo,"
        f"       SUM(env IS NULL) AS env_unset FROM vms WHERE {_MANAGED}) v,"
        "     (SELECT COUNT(*) AS sources, SUM(status = 'connected') AS connected,"
        "       MAX(last_sync_at) AS last_sync_at"
        "      FROM pve_hosts WHERE status <> 'disabled') h"
    )
    row = dict(cur.fetchone())
    for key in ("total", "running", "stopped", "unseen", "prod", "test", "dev", "demo",
                "env_unset", "sources", "connected"):
        row[key] = _int(row[key])   # SUM 在零行时回 NULL、有行时回 Decimal，两处都归成 int
    return row


def _node_rows(cur) -> list[dict]:
    """节点按 (数据源, 节点) 成组——节点名跨集群会重复，只拿名字会把两处算成一处。"""
    cur.execute(
        "SELECT v.source_host_id AS source_host_id, h.name AS source_host_name,"
        " v.node AS node, COUNT(*) AS vms, MAX(v.last_seen_sync_at) AS last_seen_at"
        " FROM vms v LEFT JOIN pve_hosts h ON h.id = v.source_host_id"
        f" WHERE v.{_MANAGED}"
        " GROUP BY v.source_host_id, h.name, v.node"
        " ORDER BY v.source_host_id IS NULL, v.source_host_id, v.node"
    )
    return list(cur.fetchall())


def _nodes_out(cur, g: dict, period_minutes: int, cutoff: datetime) -> NodesOut:
    rows = _node_rows(cur)
    items: list[NodeRowOut] = []
    seen = 0
    for r in rows:
        if r["source_host_id"] is None:
            continue  # 手动登记的机器不在任何数据源里，它那一栏的 node 是填的，不是节点
        last = r["last_seen_at"]
        is_seen = last is not None and last >= cutoff
        seen += 1 if is_seen else 0
        items.append(NodeRowOut(
            source_host_id=r["source_host_id"], source_host_name=r["source_host_name"],
            node=r["node"], vms=_int(r["vms"]), last_seen_at=_stamp(last), seen=is_seen))
    return NodesOut(
        total=len(items), seen=seen, sources=g["sources"],
        connected=g["connected"], last_sync_at=_stamp(g["last_sync_at"]),
        period_minutes=period_minutes, items=items,
        note="按台账上的节点归属统计：一台虚拟机都不挂的节点不出现在这里，"
             "手动登记的机器也不算节点")


def _env_rows(agg: dict) -> list[EnvOut]:
    """四档固定顺序 + 未登记单列。数量为 0 的档位照样给，页面才不会今天少一档明天多一档。"""
    out = [EnvOut(key=k, label=f"{v}环境", count=agg[k]) for k, v in ENVS.items()]
    out.append(EnvOut(key=None, label="未登记", count=agg["env_unset"]))
    return out


def _addresses_out(cur) -> AddressesOut:
    """地址那几格复用 `app.segments` 的池子算式，一行都不重写。

    取数序列与 `GET /segments/pools` 逐字相同（SEG_SELECT + `_ledger_ips` +
    `overrides_of` + `_stats`），所以三页的数必然对得上。汇总只加**启用中**的条目——
    与地址探测页那只「可用 IP」KPI 同一个口径；停用的条目另行给个数，
    页面要说"另有 N 条停用规划未计"就说得出口。
    """
    cur.execute(segments.SEG_SELECT + "ORDER BY id")
    rows = cur.fetchall()
    ips = segments._ledger_ips(cur)
    ov = segments.overrides_of(cur)
    stats = segments._stats(cur, rows, ips, ov)

    planned = registered = free = 0
    disabled = 0
    groups: dict[str, list[int]] = {}
    for row in rows:
        alloc, used, rest = stats[row["id"]]
        if not row["status"]:
            disabled += 1
            continue
        planned += alloc
        registered += used
        free += rest
        g = groups.setdefault(row["purpose"] or UNLABELED_GROUP, [0, 0, 0])
        g[0] += 1
        g[1] += alloc
        g[2] += used
    out_groups = [AddressGroupOut(name=name, segments=n[0], planned=n[1], registered=n[2])
                  for name, n in groups.items()]
    out_groups.sort(key=lambda g: (-g.planned, g.name))
    return AddressesOut(
        segments=len(rows) - disabled, disabled_segments=disabled,
        planned=planned, registered=registered, free=free,
        # 台账上的地址总数（去重、可解析）减去落在启用中规划范围内的枚数
        off_plan=max(len(ips) - registered, 0),
        groups=out_groups)


def _growth_series(cur, today: date, assets: int) -> GrowthOut:
    """今日台数当锚点，按留痕逐日回推：total(D) = 今日 − 此后的建档 + 此后的注销。

    留痕里每台机器的建档与注销各一行（本轮探针 `tools/r101_facts3.py` 实测：
    160 建 − 8 注销 = 152 = `COUNT(vms)`，分毫不差），锚点又直接读台账，所以这条曲线不是估算值。
    早于 `covered_from` 的那些天没有留痕可推，`total` 给 null——那天到底几台，
    平台不知道，画一条平线上去就是编。

    `start_total` 是**窗口第一天前一天**的收工规模（= 今日 − 窗口内全部建档 + 全部注销），
    所以恒有 `end_total − start_total = added − removed = net`：页面上「净增」「新增/移出」
    「较期初」三处说的必须是同一笔账。窗口里留痕不全时 `start_total` 为 null，宁缺不编。
    """
    cur.execute(
        f"SELECT DATE(l.occurred_at) AS day,"
        f" SUM({ADDED_SQL}) AS added, SUM({REMOVED_SQL}) AS removed"
        f" FROM vm_change_logs l WHERE ({ADDED_SQL} OR {REMOVED_SQL})"
        " GROUP BY DATE(l.occurred_at)"
    )
    per_day = {r["day"]: (_int(r["added"]), _int(r["removed"])) for r in cur.fetchall()}
    # 覆盖起点就是这批日期的最早一个，不必再发一趟 MIN(occurred_at)：
    # 有事件的天才会出现在这张表里，而"最早有事件的那天"正是判据本身
    covered = min(per_day, default=None)

    points: list[GrowthPointOut] = []
    total = assets
    for offset in range(GROWTH_DAYS):
        day = today - timedelta(days=offset)
        added, removed = per_day.get(day, (0, 0))
        # day 这个点 = 当天收工后的规模，所以先记值、再把当天发生的两笔退回去
        knowable = covered is not None and day >= covered
        points.append(GrowthPointOut(
            day=day, total=total if knowable else None, added=added, removed=removed))
        total = total - added + removed
    points.reverse()
    first_day = points[0].day
    start_total = total if (covered is not None and covered <= first_day) else None
    return GrowthOut(
        days=points,
        added=sum(p.added for p in points),
        removed=sum(p.removed for p in points),
        net=assets - total,
        start_total=start_total, end_total=assets, covered_from=covered,
        window_days=GROWTH_DAYS)


@router.get("/overview", response_model=OverviewOut)
def overview(user: dict = Depends(current_user)):
    """总览页：一次请求，全部现算，对库只有 SELECT。

    与 96/97 轮定下的代价模型一致——**一个连接、七趟往返**：单行的那些数（台账规模、
    电源构成、标签分布、数据源汇总、`NOW()`）合成一条 SELECT，节点分组、规划条目、
    台账地址、特殊 IP、留痕逐日各一趟。拆成十个接口是十次 HTTP 加十次建连，
    而这一屏本来就该同时亮。对 PVE 一个包都不发（现读指标是 `/api/nodes` 的事）。
    """
    with session() as conn:
        with conn.cursor() as cur:
            g = _globals(cur)
            now = g["sampled_at"]
            period = jobs.int_settings(cur).get(jobs.SYNC_MIN_KEY)
            if period is None:
                raise HTTPException(status_code=409,
                                    detail="PVE 台账同步周期读不出来，请先在系统设置里配置")
            cutoff = now - timedelta(minutes=period * 2)
            nodes = _nodes_out(cur, g, period, cutoff)
            addresses = _addresses_out(cur)
            growth = _growth_series(cur, now.date(), g["total"])
    return OverviewOut(
        sampled_at=now.strftime("%Y-%m-%d %H:%M"),
        assets=g["total"],
        nodes=nodes,
        power=PowerOut(
            total=g["total"], running=g["running"], stopped=g["stopped"],
            unseen=g["unseen"],
            unseen_note="数据源已不再返回这些机器，其电源值为最后一次同步时的记录"),
        environments=_env_rows(g),
        addresses=addresses,
        growth=growth,
        resources_ready=False,
        resources_note="CPU、内存、存储三项与两条趋势线尚未接入真实数据："
                       "节点指标现读不落库，库内无历史采样，接入前需先确定采样口径",
    )
