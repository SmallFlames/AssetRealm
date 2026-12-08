"""
审计日志的读侧：页面时间线、按 VM 聚合、以及导出日志。

库里 `event_type` 记的是**谁动的手**（同步 / 人工 / 密码），页面要的四档记的是
**发生了什么事**，两者不是一回事——所以这里有一张唯一的归类表 `LIVENESS_FIELDS`，
`_TYPE_CASE` 由它拼出来，SQL 的筛选、计数、聚合和导出全都走这一段表达式。
新增一档类型只改这张表和 `_TYPE_CASE`，前端不抄第二份（候选由接口下发）。

归类只发生在读侧：这张表的纪律是「仅插入」，历史行不许为了让时间线好看而被改写。

第九十二轮起，时间线之上再叠一层**一级分类**（访问记录 / 用户操作 / 资产变更 / 系统事件）。
判据是「这条事件的业务含义」，不是触发方式、也不是操作者是谁——所以「管理员手动把 CPU 从
4 核改成 8 核」和「采集发现这台机器从运行变停止」是同一档分类，分别带着「人工」和「自动采集」
两个来源属性；分类与来源是两条正交的轴，不是一回事。这一层同样只由存量列现算，零迁移。
"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel

from . import menus, oplog
from .db import session
from .deps import current_user
from .jobs import AUDIT_FINISH, AUDIT_TRIGGER
from .logger import get_logger

log = get_logger("audit")

router = APIRouter()

# 页面每一档。顺序就是导出抬头与筛选下拉的顺序，只在这里定义一次。
# 「任务运行」是第八十五轮加的：他点的那一句「当平台任何的任务触发时，同时落入平台的审计
# 日志」——这一档不对应任何一台机器，它记的是平台自己动了一次（开跑一条、收尾一条）。
# 「用户操作」是第九十三轮加的：改一栏配置、动一个账号、导出一份日志——设计说明 §3.2 那一长串
# 动作今天总算有了写入者（`oplog` 里 `event_type='platform_op'` 那一路）。
# 末尾两档是第九十四轮给「访问记录」那一路加的：`auth_event` 记登录、登出与会话过期，
# `page_view` 记谁打开了哪一页。加在末尾是有意的——`_sql_str` 认的是这张表的字面值，
# 历史行里没有这两档，插到中间去只会让已经存下来的筛选串和页面看到的顺序对不上。
EVENT_TYPES = ["采集变更", "人工登记", "状态跃迁", "用户操作", "密码访问", "任务运行",
               "登录会话", "页面访问", "邮件投递"]

# 顶部那排计数卡（第八十七轮）：一个不对应任何机器的数摆在四档台账变化旁边，
# 看不出台账有没有变、也看不出该找谁。摘的只是这张卡——留痕照写、时间线照列、
# 筛选与导出仍给得出这一档。
# 这张表**写死**，不再从 `EVENT_TYPES` 里减：第九十四轮起「登录会话」「页面访问」也是
# 非机器的事件，按减法写会跟着冒成第七、第八张卡，而他要的是那一排四档台账变化加一档用户操作。
# 加一档事件类型时页面那一排不动，除非有人在这里点名加一张卡。
CARD_TYPES = ["采集变更", "人工登记", "状态跃迁", "用户操作", "密码访问"]

# 归到「状态跃迁」的栏目：这台机器"处在什么状态"变了，而不是某个属性填错又改了。
# 纳管（台账记录诞生）与数据源可见性的来回也算——它们是同步里最大的一类，
# 划出去之后「采集变更」只剩 MAC / 磁盘 / 名称这类技术字段的抖动。
LIVENESS_FIELDS = {
    "电源状态", "资产状态", "纳管", "台账记录", "数据源未再发现", "数据源重新出现",
}

# SQL 侧的同一只判据。值都是本模块写死的常量，不来自请求，所以直接拼。
# `event_type` 是那几档「这一行属于哪一路」，按路认；`field IN (...)` 那一档才看栏目。
# 顺序不能反：`platform_op` 的 `field` 是栏名（「资产状态」「电源状态」这类改配置、改账号也会用），
# 排到 `field IN (...)` 后面就会被当成虚拟机的状态跃迁。
# `job_run` 排第一：那种行的 `field` 是「任务触发」/「任务结束」，落在后面那几档里都说不通。
# `auth_event` 与 `page_view` 排在 `platform_op` 之前（第九十四轮）：这两档的 `field` 写的是
# 「登录会话」「页面访问」，撞不上 `field IN` 那六个栏名，但和它俩同路的 `platform_op` 一样
# 都是"人干了什么"而不是"台账变了什么"，必须在落到最后那两句之前就被自己的路认走。
_TYPE_CASE = (
    "CASE "
    "WHEN event_type = 'email_delivery' THEN '邮件投递' "
    "WHEN event_type = 'job_run' THEN '任务运行' "
    "WHEN event_type = 'pwd_access' THEN '密码访问' "
    "WHEN event_type = 'auth_event' THEN '登录会话' "
    "WHEN event_type = 'page_view' THEN '页面访问' "
    "WHEN event_type = 'platform_op' THEN '用户操作' "
    f"WHEN field IN ({', '.join(repr(f) for f in sorted(LIVENESS_FIELDS))}) THEN '状态跃迁' "
    "WHEN event_type = 'sync_change' THEN '采集变更' "
    "ELSE '人工登记' END"
)

# ------------------------------------------------------------------ 一级分类（第九十二轮）
#
# 页面顶部那排统计与分类导航读这四档。`key` 是给页面挑配色系用的稳定标识（换中文说法
# 不该把页面的颜色映射打断），`label` 是全站唯一那一份中文——页面不抄第二份。
CATEGORIES = [("access", "访问记录"), ("operation", "用户操作"),
              ("asset", "资产变更"), ("system", "系统事件")]
CATEGORY_LABEL = dict(CATEGORIES)

# 上面每一档事件类型落在哪一档分类——唯一一张交表。
# 「密码访问」进访问记录：这些行记的是「谁碰了这份敏感资源、碰的结果」，不是「这台机器的
# 属性填错了又改了」，设计说明 §3.1 的「敏感资源访问、密码验证及其他安全相关访问行为」就是它。
# 「登录会话」「页面访问」同样进访问记录（第九十四轮）：§3.1 那一档写的就是「登录、登出、
# 会话过期、页面访问」，与密码那一路是同一类事——都是「谁来过」，不是「台账变了什么」。
# 「任务运行」进系统事件；任务在运行中发现的 CPU / 电源变化是另外那些行，进资产变更——
# 这两档不打架的唯一写法就是 §3.5 那一句「任务执行属于系统事件，任务发现的资产变化属于资产变更」。
# 「用户操作」是第九十三轮才有的账：§3.2 那一长串（改配置、动账号、导出）从这一天起才有写入者，
# 历史行一条都没有——不是归类漏了一档，是那一档当时还没有账。
TYPE_CATEGORY = {"采集变更": "asset", "人工登记": "asset", "状态跃迁": "asset",
                 "用户操作": "operation", "密码访问": "access", "任务运行": "system",
                 "登录会话": "access", "页面访问": "access", "邮件投递": "system"}

# 少一档或多一档都别想悄悄混过去：分类表与事件类型表必须一一对齐，导入时当场炸给运维看
_missing = [t for t in EVENT_TYPES if t not in TYPE_CATEGORY]
if _missing or len(TYPE_CATEGORY) != len(EVENT_TYPES):
    raise RuntimeError(f"事件类型没有对应的一级分类：{_missing or list(TYPE_CATEGORY)}")
del _missing

# SQL 里的同一只判据：直接套在上面那段 `_TYPE_CASE` 外面，两处不是各写一份
_CATEGORY_CASE = (
    "CASE " + _TYPE_CASE + " "
    + " ".join(f"WHEN '{t}' THEN '{TYPE_CATEGORY[t]}'" for t in EVENT_TYPES)
    + " END"
)

# ------------------------------------------------------------------ 操作来源与结果（同上，只算不存）
#
# 来源回答「这一行是谁发的」，分类回答「发生了什么事」——两轴正交，所以手动触发的那一轮
# 是「系统事件 + 人工」，不是「用户操作 + 定时任务」。`fired_by` 只有任务那两行才有，
# 认不出来的一律 NULL：宁可页面写「未知」，不许代码替这一行猜一个来源。
SOURCE_LABEL = {"manual": "人工", "collect": "自动采集", "schedule": "定时任务"}
# `platform_op` 天然全是「人工」：那一路的每一行都是有人点了什么才写的，排程进程不发这种行。
# `auth_event` 与 `page_view` 同理（第九十四轮）：登录、登出、会话过期、打开一页，
# 都只能由一个人（或他的浏览器）发起——排程进程既不登录也不翻页。
_SOURCE_CASE = (
    "CASE "
    "WHEN event_type IN ('manual_edit', 'pwd_access', 'platform_op', "
    "'auth_event', 'page_view') THEN 'manual' "
    "WHEN event_type = 'sync_change' THEN 'collect' "
    "WHEN event_type = 'email_delivery' THEN 'schedule' "
    "WHEN event_type = 'job_run' AND detail->>'$.fired_by' = 'manual' THEN 'manual' "
    "WHEN event_type = 'job_run' THEN 'schedule' "
    "ELSE NULL END"
)

# 结果列。资产那些行只有「这件事记下来了」这一种结果——写这一行本身就是那条 UPDATE 或
# INSERT 已经提交成功的证据，把它显示成「成功」是废话，显示成「已记录」才是实话（§7.7）。
# 任务那两行不同：开跑那一行还没有结果可言，收尾那一行的成败在 `job_runs.status` 里，
# 所以走下面那次 LEFT JOIN 现读，不在代码里第二次判一遍。
# 「用户操作」里也有真有成败的那几行——连通测试、测试发信。写侧把结论放进
# `detail.result`（`oplog.result_detail`），这里读那把键；不去猜 `new_value` 里「连接成功」
# 那四个字，文案改一个字结果列就跟着翻脸。§7.7 那句「不要将所有日志都强行显示为成功」
# 说的就是这一栏。
RESULT_LABEL = {"ok": "成功", "failed": "失败", "skipped": "按设计跳过",
                "running": "执行中", "recorded": "已记录"}
_RESULT_CASE = (
    "CASE "
    "WHEN event_type <> 'job_run' THEN COALESCE(detail->>'$.result', 'recorded') "
    f"WHEN field = {AUDIT_TRIGGER!r} THEN 'recorded' "
    "WHEN rj.status IS NULL THEN NULL "
    "ELSE rj.status END"
)
# 「按设计跳过」不能并进「失败」：那一轮是没抢到锁，任务好得很（`jobs.RUN_STATUS` 同一条理由）。
# 这一栏的说法与 `jobs.RUN_LABEL`（结论那句话说「正常结束 / 失败 / 跳过」）是两件事：
# 一个填结果那一格，一个是任务结束那一行的正文，凑成一份反而两头对不上。

# 关联对象类型。中文与键都只有一份，长在写侧那张表上（`oplog.OBJECT_LABEL`），这里 import
# 而不是抄——§8.3 那八档候选（虚拟机 / 用户 / 团队 / 数据源 / 网段 / 系统设置 / 平台任务 /
# 平台级事件）与写侧认的那八档从此是同一张表，加一档只改一处。
TARGET_LABEL = oplog.OBJECT_LABEL
# 新行读 `object_type`：那一栏就是写下这一行时认定的类型，不用现猜。
# 0047 之前的行那一栏是空的（这张表只插不改，历史行不回填），所以下面三句退回第九十二轮那份
# 老判据——任务行仍是「平台任务」、有快照的仍是「虚拟机」、剩下的落「平台级事件」，
# 迁表前后的时间线在这一点上一行都不该变（对账见部署文档第九十三轮）。
_TARGET_CASE = (
    "CASE "
    "WHEN object_type IS NOT NULL THEN object_type "
    "WHEN event_type = 'job_run' THEN 'job' "
    "WHEN vm_snapshot_vmid IS NOT NULL OR vm_snapshot_name IS NOT NULL "
    "     OR vm_snapshot_node IS NOT NULL THEN 'vm' "
    "ELSE 'platform' END"
)

# 任务那一行说「是什么任务、怎么来的」，这两处中文也只写在这里
FIRED_BY_LABEL = {"schedule": "排程进程到点发出", "manual": "页面上点的那一轮"}

# 台账行被注销后 vm_id 置空，快照里的地址也可能本来就没登记过——两种空是两回事
NO_IP_GONE = "已注销，当时地址未记录"
NO_IP_BLANK = "登记时未填地址"
# 任务那一行压根不是机器：说"已注销"是冤枉它，说"未填地址"是替它填了一份它没有的登记
NO_IP_JOB = "平台任务，不对应机器"

# 「一台机器」的钥匙：数据源 → 节点 → VMID，三栏一起算才认得出是谁。
# 现场四台数据源里三台节点同名 example-node，VMID 100 就在两个集群上各有一台，只按后两栏聚合
# 会把它们当成一台；手动登记的机器没有数据源（快照为空），它与同步行也不是一台机器。
# 键里不许留 NULL：COUNT(DISTINCT a,b,c) 会整行跳过含 NULL 的行，`(a,b,c) IN ((NULL,..))`
# 永不成立——那样「共几台」会少数、那一组还会静默显示成「已注销」。所以先归到哨兵，
# 出接口时再换回 null。0 / -1 / 空串都撞不上真值：数据源 id 从 1 起、PVE 的 VMID 恒为正、
# 节点名不可能为空串。
_SRC_NONE, _VMID_NONE = 0, -1
_VM_KEY_SQL = (f"COALESCE(vm_snapshot_source_host_id, {_SRC_NONE}), "
               "COALESCE(vm_snapshot_node, ''), "
               f"COALESCE(vm_snapshot_vmid, {_VMID_NONE})")

MAX_EXPORT = 5000
PAGE_MAX = 200
# 两份导出都带 BOM：Excel 认 UTF-8 靠的就是它，少了中文全是乱码（第六十七轮那条老规矩）
_BOM = "\ufeff"


def _sql_str(text: str) -> str:
    """把页面传来的档位拼回 SQL；候选集就是 EVENT_TYPES，不在里面的一律不认。"""
    if text not in EVENT_TYPES:
        raise HTTPException(status_code=422, detail="日志类型认不出来，请重新选择")
    return f"'{text}'"


def _sql_key(text: str, allowed: tuple[str, ...], label: str) -> str:
    """分类 / 来源 / 结果 / 对象类型这四栏的同一只闸门：值域是代码里那几张表，
    越界一律 422 挡回，不静默丢掉那一栏条件（丢条件等于替用户改了筛选）。"""
    if text not in allowed:
        raise HTTPException(status_code=422, detail=f"{label}认不出来，请重新选择")
    return f"'{text}'"


def _split(raw: str | None) -> list[str] | None:
    """逗号分隔的入参；空串与全空白当成没给（不给 = 这一栏不限）。"""
    if raw is None or not raw.strip():
        return None
    return [p for p in (x.strip() for x in raw.split(",")) if p]


def _where(types: list[str] | None, operator: str | None, q: str | None,
           date_from: datetime | None = None, date_to: datetime | None = None,
           *, q_operator: bool = True, vm_only: bool = False,
           categories: list[str] | None = None, source: str | None = None,
           result: str | None = None, target_kind: str | None = None,
           actions: list[str] | None = None, operator_ip: str | None = None):
    """时间线、聚合、导出共用的一套筛选条件——三处不许各写一份。

    `q_operator=False` 只给聚合那一页：它画不出「操作者」这一栏，
    搜索命中一栏看不见的维度就是替用户做主（第七十一轮）。同样的道理，`actions` 与
    `operator_ip` 这两栏也不给聚合那一页传——那一页一个都画不出来。
    `vm_only=True` 只给聚合那一页（第八十五轮对「任务运行」那条理由的完整版，第九十四轮推广到
    整个"不是机器"这一类）：这一页数的是「共几台」，而任务、账号、配置、导出、登录、翻页那些行
    都没有机器身份（快照四栏全空），落进 `_VM_KEY_SQL` 就是 `(0,'',-1)` 那个哨兵桶——
    页面会把它画成一台"无数据源的机器"，一个根本不是台数的数混进去，整个标题就错了。
    判据用 `_TARGET_CASE` 而不重抄一份：那一栏就是"这一行的对象是不是虚拟机"的唯一出处。
    """
    sql, args = ["1=1"], []
    if vm_only:
        sql.append(f"({_TARGET_CASE}) = 'vm'")
    picked = types or EVENT_TYPES
    if len(picked) < len(EVENT_TYPES):
        sql.append(f"{_TYPE_CASE} IN ({', '.join(_sql_str(t) for t in picked)})")
    # 一级分类：导航那一排点出来的那一档。给了分类又给了类型时两栏取交集（AND），
    # 谁也不覆盖谁——「资产变更 + 状态跃迁」是「资产变更里只看状态跃迁」，不是「只看状态跃迁」
    if categories:
        sql.append(f"{_CATEGORY_CASE} IN "
                   f"({', '.join(_sql_key(c, tuple(CATEGORY_LABEL), '事件分类') for c in categories)})")
    if source:
        sql.append(f"{_SOURCE_CASE} = {_sql_key(source, tuple(SOURCE_LABEL), '操作来源')}")
    if result:
        sql.append(f"{_RESULT_CASE} = {_sql_key(result, tuple(RESULT_LABEL), '执行结果')}")
    if target_kind:
        sql.append(f"{_TARGET_CASE} = {_sql_key(target_kind, tuple(TARGET_LABEL), '关联对象类型')}")
    if operator:
        sql.append("operator = %s")
        args.append(operator)
    # 「操作动作」那一档（§8.3 高级筛选里的「事件类型」在用户操作这一类下的第二层）与
    # 「操作者 IP」只能按新栏位筛：0047 之前的行这两栏是 NULL，筛它们就只出新行——
    # 这不是漏，那几百行当年确实没记下"是哪一下"和"从哪儿来的"。
    if actions:
        keys = ", ".join(_sql_key(a, tuple(oplog.ACTION_LABEL), "操作动作") for a in actions)
        sql.append(f"action IN ({keys})")
    if operator_ip:
        sql.append("operator_ip = %s")
        args.append(operator_ip)
    if date_from:
        sql.append("occurred_at >= %s")
        args.append(date_from)
    if date_to:
        # 精确到秒：选中的那一秒整条都要算在内，右边界推到下一秒开头
        sql.append("occurred_at < %s")
        args.append(date_to + timedelta(seconds=1))
    if q:
        cols = ["COALESCE(vm_snapshot_ip, '')", "COALESCE(vm_snapshot_name, '')",
                "COALESCE(vm_snapshot_node, '')", "CAST(COALESCE(vm_snapshot_vmid, 0) AS CHAR)",
                "COALESCE(field, '')", "COALESCE(old_value, '')", "COALESCE(new_value, '')"]
        # §8.1 那一条「关键词搜资产名称」对非机器的行来说搜的就是对象当时的名字：
        # 有人筛 "example-node" 要能把动过那台数据源的三次修改都捞出来，即使那一行没有 VM 快照。
        cols.append("COALESCE(object_label, '')")
        if q_operator:
            cols.append("operator")
        sql.append("(" + " OR ".join(f"{c} LIKE %s" for c in cols) + ")")
        args.extend([f"%{q}%"] * len(cols))
    return " AND ".join(sql), args


def _ts(value) -> str | None:
    return value.strftime("%Y-%m-%d %H:%M:%S") if isinstance(value, datetime) else value


def _vm_key(row: dict) -> tuple:
    """一条留痕属于哪台机器——与 SQL 里那只 `_VM_KEY_SQL` 是同一条规则，两处必须一起改。"""
    src, node, vmid = (row["vm_snapshot_source_host_id"], row["vm_snapshot_node"],
                       row["vm_snapshot_vmid"])
    return (_SRC_NONE if src is None else src,
            "" if node is None else node,
            _VMID_NONE if vmid is None else vmid)


_SELECT_EVENTS = (
    "SELECT l.id, l.vm_id, l.vm_snapshot_name, l.vm_snapshot_source_host_id, "
    "l.vm_snapshot_node, l.vm_snapshot_vmid, l.vm_snapshot_ip, l.event_type, l.field, "
    "l.old_value, l.new_value, l.operator, l.detail, l.occurred_at, "
    # 0047 那六栏：对象与批次。历史行这几栏是空的，读侧照旧退回快照六栏现算
    "l.object_type, l.object_ref, l.object_label, l.action, l.batch_no, l.operator_ip, "
    # 这一次操作在这份筛选结果里一共写了几条留痕。`batch_no` 为空的老行全落进同一个分区，
    # 但 `COUNT(表达式)` 跳过 NULL，所以那一批数出来就是 0——`_row` 见 0 就当没有批次可言，
    # 不给历史行编一把「这一批只有我自己」。窗口在 LIMIT 之前算完，翻到第二页这个数也不变。
    "COUNT(l.batch_no) OVER (PARTITION BY l.batch_no) AS batch_rows, "
    "rj.job_key, rj.started_at AS run_started_at, rj.finished_at, rj.duration_ms, "
    "rj.rows_written, rj.error, rj.fired_by, "
    f"{_TYPE_CASE} AS audit_type, {_CATEGORY_CASE} AS audit_category, "
    f"{_SOURCE_CASE} AS audit_source, {_RESULT_CASE} AS audit_result, "
    f"{_TARGET_CASE} AS audit_target "
)

# 任务那一行的开始 / 结束 / 耗时 / 处理数量 / 错误原文都在 `job_runs` 里，不在审计行里——
# 抄一份进 `detail` 就是第二份真值（改一次流水历史行全失真，与 `email_logs` 不存正文同一条理由），
# 所以这里现读。`run_id` 是主键，LEFT JOIN 顶多落空：落空就是 NULL，页面写「未知」，
# 不拿「执行中」冒充那一轮的下场。审计行与流水是 1:2 配对的（第八十五轮），这一句不会把行放大。
_FROM = ("FROM vm_change_logs l LEFT JOIN job_runs rj "
         "ON rj.id = CAST(l.detail->>'$.run_id' AS UNSIGNED)")


def _pair(old, new) -> str | None:
    """变更前后对照的那一句话。空值两种成因分开说：从没填过 vs 现在清空了。"""
    has_old, has_new = old not in (None, ""), new not in (None, "")
    if has_old and has_new:
        return f"{old} → {new}"
    if has_new:
        return f"{new}（此前未填）"
    if has_old:
        return f"{old}（现已清空）"
    return None


def _headline(item: dict, detail: dict, action: str | None) -> tuple[str, str | None]:
    """事件列那两层：第一层「发生了什么」，第二层「具体是哪一下」。

    文案全部由这一处拼，时间线、聚合页那条最近事件、导出（`.log` 与 CSV）读的都是它——
    页面自己不再拼第二份，导出也不会和列表说两句不同的话。
    """
    et, field = item["event_type"], item["field"]
    if et == "email_delivery":
        return ("邮件投递", item.get("new_value"))
    if et == "job_run":
        # 开跑那一行 `new_value` 是任务名，收尾那一行 `old_value` 是任务名、`new_value` 是结论
        if field == AUDIT_TRIGGER:
            return (f"{item.get('new_value') or ''}触发",
                    FIRED_BY_LABEL.get(detail.get("fired_by") or item.get("fired_by"), None))
        if field == AUDIT_FINISH:
            return (f"{item.get('old_value') or ''}结束", item.get("new_value"))
        return (field or "任务运行", item.get("new_value"))
    if et == "pwd_access":
        return (action or field or "密码访问", item.get("new_value"))
    if et == "auth_event":
        # 第一层是哪一个动作（登录 / 登出 / 会话过期），第二层是那一下的结论
        # （口令校验通过 / 账号或密码错误 / 本人退出登录 / 令牌已过有效期）。
        # 结论写在 `new_value` 里，失败那一行还多一句 `原因`——两个都是判据，不是口令本身。
        verb = oplog.ACTION_LABEL.get(item.get("action") or "", "") or "会话"
        tail = item.get("new_value") or ""
        reason = detail.get("原因")
        return (verb, f"{tail}（{reason}）" if tail and reason else (tail or reason or None))
    if et == "page_view":
        # 谁打开了哪一页：名字在「关联对象」那一栏（`object_label` 存的是当时的中文页名），
        # 这里补的是它对应的路由，页面与导出都从 `new_value` 读，不各拼一份
        return ("页面访问", item.get("new_value"))
    if et == "platform_op":
        # 第一层是「对哪一类东西干了哪一下」，两个词都来自 `oplog` 那两张档位表；
        # 第二层说动了哪一栏、从什么改成了什么。一次请求改了几栏就是几条这样的行，
        # 共用一把 `batch_no`，页面据此把它们读成一件事。
        verb = oplog.ACTION_LABEL.get(item.get("action") or "", "")
        kind = TARGET_LABEL.get(item.get("object_type") or "", "")
        name = f"{kind}{verb}" if kind and verb else (verb or field or "用户操作")
        old, new = item.get("old_value"), item.get("new_value")
        body = f"{old} → {new}" if old and new else (new or old or "")
        if field and body:
            return (name, f"{field}：{body}")
        return (name, body or field or None)
    return (f"{field}变化" if field else "台账变化", _pair(item["old_value"], item["new_value"]))


def _row(item: dict) -> dict:
    """一条留痕的对外形状：类型、分类、来源、结果、对象在这里一次算齐，页面只负责画。"""
    detail = item.get("detail")
    if isinstance(detail, str):
        detail = json.loads(detail) if detail else {}
    detail = detail or {}
    # 任务那一行不是机器：`vm_id` 为空是**它本来就没有对象**，不是"这台已注销"。
    # 这一判据放在这里而不是页面里，导出那一份也走同一处。
    job = item["event_type"] == "job_run"
    # 「这台机器」那三栏（地址 / 名称 / 节点+VMID）只对虚拟机成立。任务是平台自己动的，
    # 用户、网段、配置那些行压根不是机器——把它们塞进 VM 的格子里，页面就会给一条
    # 「改配置」的记录写出「已注销，当时地址未记录」，那是冤枉。
    kind = item["audit_target"]
    is_vm = kind == "vm"
    name, summary = _headline(item, detail, (detail or {}).get("action"))
    if is_vm:
        target_title = item["vm_snapshot_name"]
        ip_note = None if item["vm_snapshot_ip"] else (
            NO_IP_GONE if item["vm_id"] is None else NO_IP_BLANK)
    elif job:
        # 任务那一行说的是哪个任务：开跑那行的新值、收尾那行的旧值都是任务名
        target_title = item.get("old_value") or item.get("new_value")
        ip_note = NO_IP_JOB
    else:
        # 其余对象的名字只存在 `object_label` 里，而且存的是**当时**叫的是什么——
        # 账号删了、网段改了名，这一行仍然说得出动的是谁（§13.5）
        target_title = item.get("object_label")
        ip_note = None
    batch_no = item.get("batch_no")
    return {
        "id": item["id"],
        "time": _ts(item["occurred_at"]),
        "type": item["audit_type"],
        "action": (detail or {}).get("action"),
        # 0047 那一栏的动作档位：键给页面做筛选与配色，中文取自 `oplog` 那唯一一份表。
        # 与上面那只 `action` 不是一回事——那一只是密码那一路写在 `detail` 里的老说法。
        "action_key": item.get("action"),
        "action_label": oplog.ACTION_LABEL.get(item.get("action") or ""),
        "ip": item["vm_snapshot_ip"] or "",
        "ip_note": ip_note,
        "name": item["vm_snapshot_name"] or "-",
        "node": item["vm_snapshot_node"] or "-",
        "vmid": item["vm_snapshot_vmid"],
        "field": item["field"],
        "from": item["old_value"],
        "to": item["new_value"],
        "operator": item["operator"],
        "operator_ip": item.get("operator_ip"),
        "role": (detail or {}).get("role"),
        # 一次提交写了几条留痕：`no` 是写下这几条的那一把号，`rows` 是它在这次筛选里带动了几条。
        # 「用户操作」和台账编辑那一路上，这把号说的就是"有人按了一次保存"；采集与排程那两路
        # 的号是"这一轮"（一轮几百台），页面要拼"一次操作"只该拼前那种——这里不替它猜。
        # 0047 之前的行没有号，整块给 null，不拿"1 条"冒充一次操作。
        "batch": None if not batch_no else {"no": batch_no, "rows": item.get("batch_rows") or 1},
        "gone": item["vm_id"] is None and is_vm,
        # ---- 第九十二轮新增：四层派生值，全部由上面那些存量栏现算，一栏不落库
        "category": item["audit_category"],
        "category_label": CATEGORY_LABEL.get(item["audit_category"]),
        "event_name": name,
        "summary": summary,
        "source": item["audit_source"],
        "source_label": SOURCE_LABEL.get(item["audit_source"]),
        "result": item["audit_result"],
        "result_label": RESULT_LABEL.get(item["audit_result"]),
        "target": {
            "kind": kind,
            "kind_label": TARGET_LABEL.get(kind),
            "title": target_title,
            "ref": item.get("object_ref"),
            "node": item["vm_snapshot_node"],
            "vmid": item["vm_snapshot_vmid"],
            "ip": item["vm_snapshot_ip"] or "",
        },
        # 只有任务那两行带得出这些：流水那一行读不到就是 NULL，页面那一栏整块不画
        "task": ({
            "job_key": item.get("job_key"),
            "run_id": detail.get("run_id"),
            "fired_by": detail.get("fired_by") or item.get("fired_by"),
            "started_at": _ts(item.get("run_started_at")),
            "finished_at": _ts(item.get("finished_at")),
            "duration_ms": item.get("duration_ms"),
            "rows_written": item.get("rows_written"),
            "error": item.get("error"),
        } if job else None),
    }


class AccessIn(BaseModel):
    """上报的那一页用 `nav_menus` 的 `menu_key` 认，不传路由：
    路由是前端自己的事（它想报 `/inventory` 还是 `inventory` 都不该影响记到哪一页），
    key 才是这张表里的身份，也是页面上那一行中文的来源。"""
    page: str


@router.post("/audit/access")
def note_page_view(req: AccessIn, user: dict = Depends(current_user)) -> dict[str, bool]:
    """页面访问上报：谁在哪一刻打开了哪一页。

    白名单是 `nav_menus` 里「分组下面、带路由的那一行」（`menus.known_pages()`），
    不是代码里的第二份常量表：前端加一页只要往菜单种一行，这一档记录当场就认，
    后端不用跟着发版；报一个菜单里没有的 key 就 422 挡回——审计表里不许出现一页
    根本不存在的访问记录，那等于替页面编数据。

    只写一次、不判成败：这一条留痕本身没有"结果"可言，读侧 `detail->>'$.result'`
    拿不到键就退回「已记录」，与台账变更那一档同一条口径。
    写在 `oplog.write` 的独立事务里（旁路留痕）：上报接口不该因为留痕没写进去而让
    页面打不开，那一行没记上也有日志可查。

    一次翻页一行，服务端不节流——真嫌多了再谈窗口合并，现在先不替页面猜哪一次算数。
    """
    pages = menus.known_pages()
    if req.page not in pages:
        raise HTTPException(status_code=422, detail="这一页不在菜单里，请先在导航登记")
    label, route = pages[req.page]
    oplog.write(event_type="page_view", object_type="page", action="view",
                field="页面访问", new=route, user=user, ref=req.page, label=label)
    return {"ok": True}


@router.get("/audit/events")
def list_events(
    types: str | None = Query(default=None, description="逗号分隔的档位，不给就是全部"),
    categories: str | None = Query(default=None, description="逗号分隔的一级分类键，不给就是全部"),
    operator: str | None = Query(default=None, description="谁动的手，不给就是全部"),
    source: str | None = Query(default=None, description="操作来源：manual / collect / schedule"),
    result: str | None = Query(default=None, description="执行结果：ok / failed / skipped / running / recorded"),
    target_kind: str | None = Query(
        default=None,
        description="关联对象类型：vm / user / team / pve_host / segment / setting / job / platform"),
    actions: str | None = Query(default=None, description="逗号分隔的操作动作键，不给就是全部"),
    operator_ip: str | None = Query(default=None, description="操作者来源 IP，精确匹配"),
    q: str | None = Query(default=None),
    date_from: str | None = Query(default=None, alias="from", description="起始时刻，不给 = 不限"),
    date_to: str | None = Query(default=None, alias="to", description="截止时刻（含这一秒），不给 = 不限"),
    limit: int = Query(default=40, ge=1, le=PAGE_MAX),
    offset: int = Query(default=0, ge=0),
    user: dict = Depends(current_user),
):
    """平台事件流 + 顶部统计 + 筛选候选，一次给全（候选来自存量数据，不来自常量表）。

    `stats` 与 `kpi` 是两件事，都留着：`kpi` 是这张表的**全量**家底（第一条留痕到最后一条、
    每档一共多少行），`stats` 是**跟着当前时间范围走**的那五格——设计说明 §5.1 要的是后者
    （四档之和恒等于「全部事件」，切换时间范围五格一起动），§15.1 那句「保留原有顶部统计」
    说的是位置，不是口径。
    """
    picked = _split(types)
    picked_cat = _split(categories)
    picked_action = _split(actions)
    lo, hi = _window(date_from, date_to)
    cond, args = _where(picked, operator, q, lo, hi, source=source, result=result,
                        target_kind=target_kind, categories=picked_cat,
                        actions=picked_action, operator_ip=operator_ip)
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_TYPE_CASE} AS audit_type, COUNT(*) AS n {_FROM} "
                        "GROUP BY audit_type")
            kpi = {r["audit_type"]: r["n"] for r in cur.fetchall()}
            cur.execute(f"SELECT COUNT(*) AS n, MIN(occurred_at) AS first_at, "
                        f"MAX(occurred_at) AS last_at {_FROM}")
            span = cur.fetchone()
            cur.execute(f"SELECT DISTINCT operator {_FROM} ORDER BY operator")
            operators = [r["operator"] for r in cur.fetchall()]

            # 顶部那五格：只跟着时间范围走，其余条件一概不掺
            # （那一排是分类导航的替身：拿「当前分类 + 当前关键词」去数分类自己的数，
            #   四格就会随点随塌，`§5.1` 要的「四档之和 = 全部」当场不成立）
            wcond, wargs = _where(None, None, None, lo, hi)
            cur.execute(f"SELECT {_CATEGORY_CASE} AS c, COUNT(*) AS n {_FROM} "
                        f"WHERE {wcond} GROUP BY c", wargs)
            by_cat = {r["c"]: r["n"] for r in cur.fetchall()}
            # 每档分类下的事件类型候选（§8.2「事件类型必须跟随一级分类变化」）：
            # 同样只跟着时间范围，页面据此裁剪那个下拉，不自己写第二份映射
            cur.execute(f"SELECT {_CATEGORY_CASE} AS c, {_TYPE_CASE} AS t, COUNT(*) AS n "
                        f"{_FROM} WHERE {wcond} GROUP BY c, t", wargs)
            type_options: dict[str, list[dict]] = {k: [] for k, _ in CATEGORIES}
            for r in cur.fetchall():
                type_options.setdefault(r["c"], []).append({"type": r["t"], "count": r["n"]})
            for opts in type_options.values():
                opts.sort(key=lambda x: EVENT_TYPES.index(x["type"]))

            # 操作动作那一层同样按分类裁（§8.2「事件类型必须跟随一级分类变化」往下那一格）：
            # 「用户操作」里挑「导出数据」与「资产变更」里挑「导出数据」是两个不同的下拉。
            # 0047 之前的行 `action` 是 NULL，那一档根本筛不出东西，就不摆进候选里。
            cur.execute(f"SELECT {_CATEGORY_CASE} AS c, action AS a, COUNT(*) AS n {_FROM} "
                        f"WHERE {wcond} AND action IS NOT NULL GROUP BY c, a", wargs)
            action_options: dict[str, list[dict]] = {k: [] for k, _ in CATEGORIES}
            for r in cur.fetchall():
                action_options.setdefault(r["c"], []).append({
                    "key": r["a"], "label": oplog.ACTION_LABEL.get(r["a"], r["a"]),
                    "count": r["n"]})
            for opts in action_options.values():
                opts.sort(key=lambda x: -x["count"])

            cur.execute(f"SELECT DISTINCT operator_ip {_FROM} "
                        "WHERE operator_ip IS NOT NULL ORDER BY operator_ip")
            operator_ips = [r["operator_ip"] for r in cur.fetchall()]

            cur.execute(f"SELECT COUNT(*) AS n {_FROM} WHERE {cond}", args)
            total = cur.fetchone()["n"]
            cur.execute(
                f"{_SELECT_EVENTS} {_FROM} WHERE {cond} "
                "ORDER BY occurred_at DESC, l.id DESC LIMIT %s OFFSET %s",
                (*args, limit, offset),
            )
            items = [_row(r) for r in cur.fetchall()]
    return {
        "total": total,
        "items": items,
        "kpi": {
            "total": span["n"],
            "types": {t: kpi.get(t, 0) for t in EVENT_TYPES},
            "first_at": _ts(span["first_at"]),
            "last_at": _ts(span["last_at"]),
        },
        # 设计说明 §5 那一排：五格同一个时间范围、同一个口径，四档之和 == 全部
        "stats": {
            "window": {"from": _ts(lo), "to": _ts(hi)},
            "total": sum(by_cat.values()),
            "categories": [{"key": k, "label": v, "count": by_cat.get(k, 0)}
                           for k, v in CATEGORIES],
        },
        "facets": {
            "types": EVENT_TYPES, "cards": CARD_TYPES, "operators": operators,
            "operator_ips": operator_ips,
            "categories": [{"key": k, "label": v} for k, v in CATEGORIES],
            "types_by_category": type_options,
            "actions_by_category": action_options,
            "sources": [{"key": k, "label": v} for k, v in SOURCE_LABEL.items()],
            "results": [{"key": k, "label": v} for k, v in RESULT_LABEL.items()],
            "target_kinds": [{"key": k, "label": v} for k, v in TARGET_LABEL.items()],
        },
    }


@router.get("/audit/by-vm")
def group_by_vm(
    types: str | None = Query(default=None),
    categories: str | None = Query(default=None),
    q: str | None = Query(default=None),
    date_from: str | None = Query(default=None, alias="from"),
    date_to: str | None = Query(default=None, alias="to"),
    limit: int = Query(default=40, ge=1, le=PAGE_MAX),
    offset: int = Query(default=0, ge=0),
    user: dict = Depends(current_user),
):
    """按「数据源 / 节点 / VMID」聚合——VMID 会在不同集群上重复，节点名也会撞，数据源才是分界。

    筛选条件与时间线同一只 `_where`：页面上那排筛选改了什么，这一页的「共几台」就得跟着改。
    **这一页没有「操作者」这个维度**（第七十一轮）：一台机器一堆人动过，聚合行上画不出是谁，
    所以既不接受 `operator`，搜索也不去命中 `operator`——命中一栏看不见的维度是替用户做主。
    「数据源」这一栏页面也没画，但它不是筛选条件而是身份的一部分：少了它两台机器会被并成一行。
    **「不是机器的那些行在这一页整条排除」**（第八十五轮先是「任务运行」，第九十三轮的账号、
    配置、导出也跟着撞同一个坑，第九十四轮又加了登录与翻页两档）：它们数不进「共几台」。
    排除的判据就是「关联对象是不是虚拟机」那一栏本身，见 `_where` 的 `vm_only`。
    """
    picked = _split(types)
    lo, hi = _window(date_from, date_to)
    cond, args = _where(picked, None, q, lo, hi, q_operator=False, vm_only=True,
                        categories=_split(categories))
    with session() as conn:
        with conn.cursor() as cur:
            # 「共几台」要说全集而不是一页，所以单独数一次分组
            cur.execute(f"SELECT COUNT(DISTINCT {_VM_KEY_SQL}) AS n "
                        f"{_FROM} WHERE {cond}", args)
            total = cur.fetchone()["n"]
            cur.execute(
                # 三栏键先按哨兵归一再分组：NULL 进 GROUP BY 会自成一组，
                # 而下面那次「每组最近一条」的 IN 匹配不到 NULL，那一组就会静默显示成「已注销」
                f"SELECT COALESCE(vm_snapshot_source_host_id, {_SRC_NONE}) AS source_id, "
                "COALESCE(vm_snapshot_node, '') AS node, "
                f"COALESCE(vm_snapshot_vmid, {_VMID_NONE}) AS vmid, "
                "COUNT(*) AS n, MAX(occurred_at) AS last_at, "
                # 这一组里还有没有指向台账行的留痕：全无就是这台机器已注销，是"空地址"的一种成因
                "COUNT(vm_id) AS live_rows, "
                # GROUP_CONCAT 会自动跳过 NULL，取到的就是这台机器最近一次登记过的地址
                # 空串也算没登记：NULLIF 先把「登记时未填地址」摘掉，否则它排在最近一条就把地址挡住了
                "SUBSTRING_INDEX(GROUP_CONCAT(NULLIF(vm_snapshot_ip, '') "
                "ORDER BY occurred_at DESC), ',', 1) AS ip, "
                f"GROUP_CONCAT(DISTINCT {_TYPE_CASE}) AS types "
                f"{_FROM} WHERE {cond} "
                "GROUP BY source_id, node, vmid ORDER BY last_at DESC LIMIT %s OFFSET %s",
                (*args, limit, offset),
            )
            rows = cur.fetchall()
            keys = [(r["source_id"], r["node"], r["vmid"]) for r in rows]
            groups: dict[tuple, dict] = {}
            for r, key in zip(rows, keys):
                ip = r["ip"] or ""
                groups[key] = {
                    # 哨兵只活在键里，出接口一律换回 null：页面认的是「没有数据源」不是 0
                    "source_host_id": None if r["source_id"] == _SRC_NONE else r["source_id"],
                    "vmid": None if r["vmid"] == _VMID_NONE else r["vmid"],
                    "node": r["node"] or None,
                    "count": r["n"],
                    "last": _ts(r["last_at"]), "ip": ip,
                    "ip_note": None if ip else (
                        NO_IP_GONE if r["live_rows"] == 0 else NO_IP_BLANK),
                    "types": sorted({t for t in (r["types"] or "").split(",") if t},
                                    key=EVENT_TYPES.index),
                    "name": None, "last_event": None,
                }
            if rows:
                # 每组要露出"最近那一条"的内容。同一秒里可能有好几条，按 id 倒序取第一条
                # （写入顺序就是发生顺序），所以这里按组捞回候选，Python 里每组只留一条。
                cur.execute(
                    f"{_SELECT_EVENTS} {_FROM} WHERE {cond} "
                    f"AND ({_VM_KEY_SQL}) IN "
                    f"({', '.join('(%s,%s,%s)' for _ in rows)}) "
                    "ORDER BY occurred_at DESC, l.id DESC",
                    (*args, *[v for key in keys for v in key]),
                )
                seen: set[tuple] = set()
                for r in cur.fetchall():
                    key = _vm_key(r)
                    if key in seen or key not in groups:
                        continue
                    seen.add(key)
                    groups[key]["name"] = r["vm_snapshot_name"]
                    groups[key]["last_event"] = _row(r)
    return {"total": total, "groups": [
        {**groups[key], "name": groups[key]["name"] or "已注销"}
        for key in keys]}


@router.get("/audit/export")
def export_log(
    date_from: str = Query(alias="from", description="起始时刻，YYYY-MM-DD HH:MM:SS"),
    date_to: str = Query(alias="to", description="截止时刻（含这一秒），YYYY-MM-DD HH:MM:SS"),
    types: str | None = Query(default=None, description="逗号分隔的档位，不给就是全部"),
    categories: str | None = Query(default=None, description="逗号分隔的一级分类键"),
    operator: str | None = Query(default=None),
    source: str | None = Query(default=None),
    result: str | None = Query(default=None),
    target_kind: str | None = Query(default=None),
    actions: str | None = Query(default=None),
    operator_ip: str | None = Query(default=None),
    q: str | None = Query(default=None),
    format: str = Query(default="log", description="log = 原来那份纯文本；csv = 设计说明 §11.1 那十三栏"),
    user: dict = Depends(current_user),
):
    """按当前筛选条件导出一份日志。页面只画一页，导出绝不能只导画出来的那些。

    筛选维度与时间线同一只 `_where`（§11.1「导出当前一级分类下、符合当前筛选条件的记录」）：
    页面上筛出来什么，导出去的就是什么，两处不许各判一次。
    `format` 默认 `log`——那份七段纯文本是他点名定过型的（第六十六、六十七轮），一个字没动；
    CSV 是新增的第二条出口，两栏内容都由同一只 `_row` 算出，导出的分类与页面显示的分类不可能打脸。
    """
    lo, hi = _window(date_from, date_to)
    if lo is None or hi is None:
        raise HTTPException(status_code=422, detail="时间请按 年-月-日 时:分:秒 选择")
    picked = _split(types)
    picked_cat = _split(categories)
    if format not in ("log", "csv"):
        raise HTTPException(status_code=422, detail="导出格式只有纯文本和 CSV 两种")
    cond, args = _where(picked, operator, q, lo, hi, categories=picked_cat,
                        source=source, result=result, target_kind=target_kind,
                        actions=_split(actions), operator_ip=operator_ip)
    label = "全部" if not picked else " / ".join(picked)
    cat_label = "全部" if not picked_cat else " / ".join(
        CATEGORY_LABEL.get(c, c) for c in picked_cat)
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS n {_FROM} WHERE {cond}", args)
            total = cur.fetchone()["n"]
            if total > MAX_EXPORT:
                raise HTTPException(
                    status_code=422,
                    detail=f"这一段有 {total} 条，超过单次 {MAX_EXPORT} 条的上限，"
                           "请缩小时间范围或只选部分类型")
            cur.execute(
                f"{_SELECT_EVENTS} {_FROM} WHERE {cond} "
                "ORDER BY occurred_at ASC, l.id ASC", args)
            rows = [_row(r) for r in cur.fetchall()]
            # 导出是「把数据带出了平台」这一动作，设计说明 §3.2 里就挂在「用户操作」那一档。
            # 记的是结论（哪一段、多少条、什么格式），文件内容本身不在审计表里存第二份。
            oplog.log_export(cur, user=user, what="审计日志", rows=len(rows),
                             detail={"时间范围": f"{_ts(lo)} ~ {_ts(hi)}",
                                     "类型": label, "一级分类": cat_label,
                                     "格式": "CSV" if format == "csv" else "纯文本"})

    stem = (f"assetrealm_审计日志_{lo:%Y%m%dT%H%M%S}-{hi:%Y%m%dT%H%M%S}"
            f"{'全部' if not picked else '+'.join(picked)}")
    log.info("audit_log_exported window=%s~%s type=%s category=%s format=%s row_count=%s by=%s",
             _ts(lo), _ts(hi), label, cat_label, format, len(rows), user["username"])

    if format == "csv":
        buf = io.StringIO()
        # 行分隔只由 csv 自己写死成 CRLF：下面不再做 \n→\r\n 的整串替换，
        # 否则 csv 那份 \r\n 会被顶成 \r\r\n，Excel 里每行之间多一条空行
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(CSV_HEADER)
        for r in rows:
            writer.writerow(_csv_row(r))
        body = _BOM + buf.getvalue()
        fname, media = stem + ".csv", "text/csv; charset=utf-8"
    else:
        body = _BOM + "\r\n".join([
            "资界 AssetRealm 审计日志",
            f"导出时间：{_ts(datetime.now())}",
            f"时间范围：{lo:%Y-%m-%d %H:%M:%S} ~ {hi:%Y-%m-%d %H:%M:%S}",
            f"日志类型：{label}",
            *( [] if not picked_cat else [f"事件分类：{cat_label}"] ),
            f"共 {len(rows)} 条",
            "-" * 72,
            *[_line(r) for r in rows],
        ]) + "\r\n"
        fname, media = stem + ".log", "text/plain; charset=utf-8"
    return Response(
        content=body,
        media_type=media,
        headers={"Content-Disposition":
                 f"attachment; filename=\"audit.{'csv' if format == 'csv' else 'log'}\";"
                 f" filename*=UTF-8''{quote(fname)}"},
    )


# CSV 那十五栏（§11.1）。`操作者 IP` 是第九十三轮补上的：库里那一栏从 0047 起才有，
# 之前的行没记过，那一格就是空的——留一栏空列不叫缺栏，编一栏假数据才叫。
# `批次号` 挨着它：一次请求改了几栏就有几行同号的记录，Excel 里按这一栏排序就拼得回那一次操作。
CSV_HEADER = ["事件 ID", "发生时间", "事件一级分类", "事件类型", "事件名称", "事件摘要",
              "关联对象", "关联对象类型", "操作者", "操作者 IP", "操作来源", "执行结果",
              "批次号", "变更前", "变更后"]


def _csv_row(r: dict) -> list[str]:
    t = r["target"]
    return [_val(r["id"]), _val(r["time"]), _val(r["category_label"]), _val(r["type"]),
            _val(r["event_name"]), _val(r["summary"]), _val(t["title"]),
            _val(t["kind_label"]), _val(r["operator"]), _val(r["operator_ip"]),
            _val(r["source_label"]), _val(r["result_label"]),
            _val((r["batch"] or {}).get("no")), _val(r["from"]), _val(r["to"])]


def _line(r: dict) -> str:
    """一行一条。虚拟机那几行仍是第六十七轮定型的七段：时间 | 类型 | 地址 | 名称 | 节点 #VMID |
    操作者 | 内容，一个字没动。

    不是机器的那些行（用户、网段、数据源、配置、导出）没有地址也没有 VMID，硬套那七段就会得到
    一横杠加一句「已注销」——§7.5 明说不要大量横杠当空值，所以那三栏并成一段「对象类型：名字」。
    """
    who = f"{r['operator']}（{r['role']}）" if r["role"] else r["operator"]
    what = f"{r['field']}：{_val(r['from'])} → {_val(r['to'])}"
    if r["action"]:
        what = f"[{r['action']}] {what}"
    if r["target"]["kind"] != "vm":
        t = r["target"]
        subject = f"{t['kind_label']}：{_val(t['title'])}"
        return " | ".join([r["time"] or "-", r["type"], subject, who, what])
    ip = r["ip"] or (r["ip_note"] or NO_IP_BLANK)
    vmid = f"{r['node']} #{r['vmid']}" if r["vmid"] is not None else r["node"]
    return " | ".join([r["time"] or "-", r["type"], ip, r["name"], vmid, who, what])


def _val(value) -> str:
    return "-" if value in (None, "") else str(value)


def _parse_at(text: str) -> datetime:
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise HTTPException(status_code=422,
                            detail="时间请按 年-月-日 时:分:秒 选择") from None


def _window(raw_from: str | None, raw_to: str | None) -> tuple[datetime | None, datetime | None]:
    """两端都可以不给，不给就是那一侧不限。"""
    lo = _parse_at(raw_from) if raw_from else None
    hi = _parse_at(raw_to) if raw_to else None
    if lo and hi and hi < lo:
        raise HTTPException(status_code=422, detail="结束时间不能早于开始时间")
    return lo, hi

