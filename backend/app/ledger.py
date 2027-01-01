"""
虚拟机台账接口：读取台账 + 从数据源同步 + 人工登记业务字段。

口径：
  - 读取：任意登录用户；同步：仅系统管理员（一次同步要动用所有数据源凭据，且会改写技术字段）
  - 证据链：每条台账记录都钉在 (source_host_id, node, vmid) 上——同一集群内 VMID 唯一，
    不同集群的 VMID 与节点名都可能重复，所以"来自哪个数据源"是身份的一部分，不是备注
  - 技术字段（名称/CPU/内存/磁盘/电源）只由同步写，业务字段（归属/资产标签/到期日）只由人工写，
    两条路互不越界：同步永不覆盖人工填的内容，人工编辑也碰不到同步来的规格
  - 业务字段的写权限 = 系统管理员 + 资产登记人；审计查看者是只读角色，改台账直接拒
  - 每次同步逐字段比对，变了就写一条 vm_change_logs(event_type='sync_change',
    operator='asset-sync')，新增写"纳管"，消失写"数据源未再发现"，回来写"数据源重新出现"，
    被本次同步认领的历史无源记录写"数据源补齐"——台账没有静默变化
  - 人工编辑同样逐字段比对，每个变化写一条 vm_change_logs(event_type='manual_edit',
    operator=登录名)，改了什么、原来是什么，都留在同一条时间线上
  - 资产状态不给人工写：in_use/stopped 只能由 PATCH 这一条接口在两态间切，
    to_recycle/recycled 归回收流程——PUT 里没有这一栏。pending 由"九项登记齐不齐"决定：
    主IP、Root 账户、Root 密码、资产类型、归属对象、负责人、重要等级、用途、计划使用时长
    全齐才自动转 in_use，缺任一项（含事后被清掉）自动回到 pending，见 _COMPLETENESS
  - 停用的资产是冻结的：业务字段与 Root 凭据都不许再改（PUT / DELETE 直接 409），
    要动就先启用；这样"停用"才是一个可以信任的终态——下面的删除就以它为门槛
  - 删除台账记录（DELETE /vms/{id}）只允许发生在 stopped 上：附属地址与凭据随之级联删除，
    vm_change_logs 是 ON DELETE SET NULL，所以这台机器的变更史留在库里（快照名/节点/VMID 带着）
  - 一台机器最多 7 个地址：主地址在 vms.ip（页面上固定叫「主IP」，不给选标签），其余在 vm_ips
    一行一个、各自带一个地址标签（业务/管理/存储/日志/心跳/带外/其他）；整栏替换语义、
    只换顺序不算改动，但改标签算；网段占用与地址探测把两个来源一起去重后一起数
  - 建档有两条路：同步从数据源带回（record_source='sync'），和人工手动登记一台压根不在任何
    数据源里的机器（'manual'）。手动行没有数据源、VMID 恒为 0（那是 PVE 发的号，我们不给它
    编一个），也不参与同步的「节点+VMID 认领」——它说的是另一台机器，撞上号不等于同一台
  - 数据源上消失的 VM 不删行：只把 missing_since 置为该次同步时间，行留着，历史留着
  - 同步不设定时：触发方式与设置页联动，这里只提供一次点一下跑一遍的手动入口
  - PVE 调用可能几十秒，期间不占数据库连接：读凭据、外呼、写库各自开一段 session
"""
from __future__ import annotations

import ipaddress
import threading
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator, model_validator

from . import jobs, oplog, pveclient, secrets_box
from .db import session
from .deps import current_user, editor_user
from .liveness import (LIVENESS_LABEL, REASON_SQL, RECYCLED_KEY, RECYCLED_LABEL,
                       liveness_of)
from .logger import get_logger
from .segments import match_ip, plan_rows

log = get_logger("ledger")

router = APIRouter(tags=["虚拟机台账"])

SYNC_OPERATOR = "asset-sync"

# 业务字段的中文口径只在这里有一份：写入校验、审计留痕、导出对账都从这里取，
# 页面显示的映射（lib/ledger.ts）必须与这四张表逐字一致
# project（第一百一十轮，迁移 0053）不另起一份归属清单：项目建立在团队之上，
# 选「项目」时 `owner_object` 填的仍是团队名——机器归团队，只是登记时说得出它为哪个项目跑。
OWNER_TYPES = {"team": "团队", "personal": "个人", "project": "项目"}
# 列名 env 是接口契约（ENUM 列、CSV、审计的 field 都认它），页面上这一栏叫「资产标签」；
# 枚举键 dmz 已由迁移 0021 改名 demo，历史审计里的旧值由前端 lib/ledger.ts 的别名表归一
ENVS = {"prod": "生产", "test": "测试", "dev": "开发", "demo": "演示"}
IMPORTANCES = {"core": "核心", "important": "重要", "normal": "一般"}
ASSET_STATUSES = {
    "pending": "待补录", "in_use": "在用", "stopped": "停用",
    "to_recycle": "待回收", "recycled": "已回收",
}

# 计划使用时长不接受自由文本：档位固定成这几个，"随便填"在接口层就落不进来。
# 库里存的还是档位文字（vms.plan_duration 是 VARCHAR 不是 ENUM），审计与导出拿到的即可读
PLAN_DURATIONS = ("1周", "2周", "3周", "1个月", "3个月", "6个月", "1年", "2年", "3年", "长期")
# 选了长期就没有到期日，两栏互相矛盾的记录不算合法登记
LONG_TERM = "长期"

# 附加 IP 一条一行存 vm_ips，台数上限是给"手滑粘一整段"兜底，不是给规划用。
# 主 IP 也算在这 7 个里：一台机器最多 1 主 + 6 附加
MAX_IPS = 7
MAX_EXTRA_IPS = MAX_IPS - 1

# 地址标签：一块网卡干什么用的，值域有限所以不给自由文本。主地址不需要选——
# 它天然是主 IP，页面上固定显示这个标签，库里也不为它存标签（vms.ip 那一栏没这一列）
MAIN_IP_LABEL = "主IP"
IP_LABELS = ("业务IP", "管理IP", "存储IP", "日志IP", "心跳IP", "带外IP", "其他IP")

# 启停按钮能去的两个状态。to_recycle/recycled 不归人工切，属回收流程，等那套逻辑落地再由流程写。
# 能不能按下"启用"还要看 _COMPLETENESS 齐不齐：没补录完的机器不该挂著"在用"
_TOGGLED_STATUSES = {"in_use": "在用", "stopped": "停用"}

# 停用是一条冻结线：业务字段与 Root 凭据都不再可写，只剩"启用"和"删除"两个出口。
# 两处守卫（PUT 业务字段 / PUT·DELETE 凭据）共用这一句，页面与接口口径一致
STOPPED_EDIT_HINT = "停用的资产禁止编辑，请先在操作列把它启用再修改"
# 注销的前置条件只有一条：在用不许直接删（2026-10-14 用户："如果这个资产状态是在用必须先停用才能删除，
# 其他状态删除没有前置逻辑"）。其余四态直接删——它们都不是"正在跑着且登记完整"的既成事实
DELETE_IN_USE_HINT = "在用的资产要先停用才能注销，请先在操作列点「停用」"

# 待补录 ⇄ 在用 的唯一判据：这九项全登记上才算补录完了，缺任何一项都是待补录。
# 顺序就是页面"还缺什么"的提示顺序（台账字段在前，Root 凭据紧随其后）。
# 到期日期不在判据里（2026-10-14 用户："那就把到期日期从逻辑里移除，只要计划使用时长是正常登记的就可以"）：
# 它本就是从时长推算出来的下游值，选「长期」还必须是空，拿它当缺项会让长期的机器永远补不完。
# 资产标签（列名 env）、备注不在这里——它们是补充信息，登记了不等于补录完了
_COMPLETENESS = (
    ("主IP", lambda r: r["ip"]),
    ("Root 账户", lambda r: r["root_user"]),
    ("Root 密码", lambda r: r["has_pwd"]),
    ("资产类型", lambda r: r["owner_type"]),
    ("归属对象", lambda r: r["owner_object"]),
    ("负责人", lambda r: r["owner_user_id"]),
    ("重要等级", lambda r: r["importance"]),
    ("用途", lambda r: r["purpose"]),
    ("计划使用时长", lambda r: r["plan_duration"]),
)

# 判据只读这几栏，别复用 _SELECT_VMS：那条查询要带联表人名与附加地址，为一行状态判定不划算
_COMPLETENESS_COLS = (
    "v.id, v.name, v.node, v.vmid, v.source_host_id, v.asset_status, v.ip, v.owner_type, "
    "v.owner_object, "
    "v.owner_user_id, v.importance, v.purpose, v.plan_duration, "
    "c.root_user, (c.id IS NOT NULL AND c.password_enc IS NOT NULL) AS has_pwd"
)
# 这两张表就是判据的全部取材处。通知中心要按状态整批改着读（挑几台待补录的机器出来点名），
# 所以 FROM 单独一份：列名抄第二遍就会有一处与 `_COMPLETENESS` 那九项对不上，
# 而那种错只会在"页面说还缺用途、判据却说齐了"那天暴露。
_COMPLETENESS_FROM = "FROM vms v LEFT JOIN vm_credentials c ON c.vm_id = v.id"
_COMPLETENESS_ONE = f"SELECT {_COMPLETENESS_COLS} {_COMPLETENESS_FROM} WHERE v.id = %s"


def _missing_items(row: dict) -> list[str]:
    """按 _COMPLETENESS 返回还缺哪些项，空列表就是登记齐了。"""
    return [label for label, filled in _COMPLETENESS if not filled(row)]


def assert_not_stopped(row: dict) -> None:
    """停用即冻结：业务字段与 Root 凭据的所有写路径共用这一条守卫。

    留着的两个出口是 启用（PATCH）与 删除（DELETE），都不算"编辑"。
    """
    if row["asset_status"] == "stopped":
        raise HTTPException(status_code=409, detail=STOPPED_EDIT_HINT)


def apply_completion(cur, vm_id: int, user: dict) -> tuple[str, str] | None:
    """把 pending/in_use 对齐到九项判据，状态变了就写一条审计并返回（旧, 新）。

    只动这两态：停用是人工按下去的事实，不被判据改回去；待回收/已回收归回收流程。
    反过来也一样——补齐了不会把停用中的机器自动拉成在用，要人自己点"启用"。
    """
    cur.execute(_COMPLETENESS_ONE, (vm_id,))
    row = cur.fetchone()
    if not row:
        return None
    current = row["asset_status"]
    if current not in ("pending", "in_use"):
        return None
    target = "in_use" if not _missing_items(row) else "pending"
    if target == current:
        return None
    cur.execute("UPDATE vms SET asset_status = %s WHERE id = %s", (target, vm_id))
    _log_manual(cur, row, "资产状态", ASSET_STATUSES[current], ASSET_STATUSES[target], user)
    log.info("asset_status_pending_fields by=%s role=%s vm=%s(%s/%s) from=%s to=%s missing=%s",
             user["username"], user["role"], row["name"], row["node"], row["vmid"],
             ASSET_STATUSES[current], ASSET_STATUSES[target],
             "、".join(_missing_items(row)) or "无")
    return (ASSET_STATUSES[current], ASSET_STATUSES[target])

# 人工登记表单能碰的字段：技术字段（名称/CPU/内存/磁盘/电源）不在其中，同步也不碰业务字段
# (列名, 中文标签, 值→展示值)；负责人与录入责任人的标签要在写入时现查人名，见 _edit_vm
# asset_status 不在这张表里：它由数据源的可见性 + 回收流程 + 启停按钮决定，不给自由编辑
_BIZ_FIELDS = (
    ("ip", "IP 地址", lambda v: v),
    ("owner_type", "资产类型", lambda v: OWNER_TYPES.get(v)),
    ("owner_object", "归属对象", lambda v: v),
    ("owner_user_id", "负责人", lambda v: v),
    ("env", "资产标签", lambda v: ENVS.get(v)),
    ("importance", "重要等级", lambda v: IMPORTANCES.get(v)),
    ("purpose", "用途", lambda v: v),
    ("remark", "备注", lambda v: v),
    ("plan_duration", "计划使用时长", lambda v: v),
    ("expiry_date", "到期日期", lambda v: str(v) if v else None),
)

# 同一条台账行改了什么，就按这张表写成中文事件；值格式化也在这里，审计页直接可读
_TECH_FIELDS = (
    ("name", "名称", lambda v: str(v)),
    ("cpu", "CPU 核数", lambda v: f"{v} 核"),
    ("memory_mb", "内存", lambda v: f"{v} MB"),
    ("disk_gb", "磁盘", lambda v: f"{v} GB"),
    ("power_state", "电源状态", lambda v: "运行中" if v == "running" else "已关机"),
)

# 逐台读虚拟机配置才得到的那几栏：配置请求失败时值是 None，而 None 只代表"这次没读到"，
# 不代表数据源说这里应该空着，所以读不到时一律不动已有值。
# 两栏的后续口径不同：mac 跟数据源走（换网卡是真事，要跟着改）；created_at_pve 只补空，
# 有值就是既成事实，不在后面的同步里重写。
# (列名, 中文标签, 值→展示值, 是否允许覆盖已有值)
_SOFT_TECH_FIELDS = (
    ("mac", "MAC 地址", lambda v: v, True),
    ("created_at_pve", "PVE 创建时间", lambda v: _fmt(v), False),
)

def _sync_admin(user: dict = Depends(current_user)) -> dict:
    """同步是"用库里存的只读账户把每个数据源走一遍"并改写技术字段，只允许系统管理员发起。"""
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="仅系统管理员可执行台账同步")
    return user


def _fmt(dt) -> str | None:
    if not dt:
        return None
    return dt.strftime("%Y-%m-%d %H:%M") if isinstance(dt, datetime) else str(dt)


def _date(v) -> str | None:
    return v.strftime("%Y-%m-%d") if v else None


class ExtraIp(BaseModel):
    """一条附加地址：地址本身 + 它是干什么用的。主 IP 不走这个模型（它固定是「主IP」）。"""
    ip: str = ""
    label: str | None = None


class VmOut(BaseModel):
    id: int
    vmid: int
    node: str
    source_host_id: int | None
    source_host: str | None
    # 建档来源：sync=同步从数据源带回，manual=人工手动登记一台不在任何数据源里的机器。
    # 界面拿它决定「数据源可见性」那一格说什么——手动行没有数据源，说「在册」就是谎
    record_source: str
    name: str
    cpu: int
    memory_mb: int
    disk_gb: int
    power_state: str
    ip: str | None
    # 主网卡 MAC：同步逐台读虚拟机配置得到，不是人工填的；没读到就是空
    mac: str | None
    # 网络归属：拿主 IP 与网段规划现算出来的，不入库（改了 IP 归属就该跟着变，
    # 存一份等于多一个会过期的真相）。net_kind 分五档，前端按 net_label 有没有值决定画签还是划杠：
    #   pool    命中某条规划的可分配范围，label 就是那条的标签分类（彩签）
    #   cidr    在某个已登记网段里，却没落在任何一条的可分配范围（网关、静态保留、手工填的地址）
    #   outside 不在任何已登记网段内
    #           —— 这两档都不去猜是哪个网络，label 统一给"未知网络"（灰签），成因在 net_note
    #   empty   压根没登记主 IP（invalid = 填了但解析不出），这两种没有地址可判，label 留空 → 一个杠
    net_kind: str = "empty"
    net_label: str | None = None
    net_color: str | None = None
    net_note: str | None = None
    # 附加地址（vm_ips 表，一行一个，带地址标签）；主 IP 始终在 ip 那一栏
    extra_ips: list[ExtraIp] = []
    ip_source: str | None
    created_at_pve: str | None
    owner_type: str | None
    owner_object: str | None
    owner_user_id: int | None
    owner_user: str | None
    env: str | None
    importance: str | None
    purpose: str | None
    remark: str | None
    plan_duration: str | None
    expiry_date: str | None
    asset_status: str
    # 待补录还缺哪几项：九项判据里没登记上的那些，空数组就是齐了。页面据此提示，不让人猜
    missing_fields: list[str] = []
    registrar_id: int | None
    registrar: str | None
    # Root 凭据只带"有没有登记 + 账户名 + 存活结论"：密文与明文都不出现在台账接口里。
    # 存活结论是派生值，判据在 `app/liveness.py::liveness_of` 一处——台账这一列与存活检测页
    # 读的是同一条结论，不会一台机器在两个页面说是两种状态。探测结论本身（pwd_check）不外泄，
    # 它已经并进 liveness 里。
    has_credential: bool
    root_user: str | None
    liveness: str
    liveness_label: str
    pwd_checked_at: str | None
    first_seen_sync_at: str | None
    missing_since: str | None
    # 同 VMID 出现了另一台机器、这行被封存的时间；非空就是"原机器异常"，界面单独标出
    superseded_at: str | None = None
    recycled_at: str | None = None
    recycle_ticket: str | None = None
    archive_origin: str | None = None
    had_credential: bool = False
    can_apply_recycle: bool = False
    last_seen_sync_at: str | None
    created_at: str | None
    updated_at: str | None


class LogOut(BaseModel):
    event_type: str
    field: str
    old_value: str | None
    new_value: str | None
    operator: str
    occurred_at: str | None


class VmDetail(BaseModel):
    vm: VmOut
    logs: list[LogOut]


# 人工登记这几栏的长度上限 = vms 表的列宽，前端 Input 的 maxLength 用同一组数字
# plan_duration 不在这里：它不收自由文本，见 PLAN_DURATIONS
_TEXT_CAPS = {"owner_object": ("归属对象", 64), "purpose": ("用途", 500), "remark": ("备注", 255)}
_ENUMS = {"owner_type": (OWNER_TYPES, "资产类型"), "env": (ENVS, "资产标签"),
          "importance": (IMPORTANCES, "重要等级")}
# 这两栏库里存的是用户外键，审计要写人名；行数据里的人名来自 _SELECT_VMS 的联表列
_PERSON_KEYS = {"owner_user_id": "owner_user", "registrar_id": "registrar"}


class VmEdit(BaseModel):
    """人工登记的业务字段。技术字段（名称/CPU/内存/磁盘/电源）不在这张表单里——那是数据源说了算的。

    asset_status 也不在这里：待补录/在用 由九项登记齐没齐自动对齐（见 _COMPLETENESS），
    待回收/已回收 各由自己的流程写，人工只能通过 toggle_vm_status 在 在用↔停用 之间切。
    """
    ip: str | None = None
    # 主 IP 之外的附加地址，一条一个，存 vm_ips；与 ip 的重复由 _not_the_main_ip 判
    extra_ips: list[ExtraIp] = []
    owner_type: str | None = None
    owner_object: str | None = None
    owner_user_id: int | None = None
    env: str | None = None
    importance: str | None = None
    purpose: str | None = None
    remark: str | None = None
    plan_duration: str | None = None
    expiry_date: str | None = None

    @field_validator("ip")
    @classmethod
    def _ip(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        if not v:
            return None
        try:
            return str(ipaddress.ip_address(v))
        except ValueError:
            raise ValueError(f"IP 地址「{v}」不是合法的 IPv4 或 IPv6 地址") from None

    @field_validator("extra_ips")
    @classmethod
    def _extra(cls, v: list[ExtraIp]) -> list[ExtraIp]:
        """一条一条验，报错时点名是哪个地址，免得前端只看到"IP 不合法"却不知道改哪个。"""
        seen: list[str] = []
        for item in v:
            raw = (item.ip or "").strip()
            label = (item.label or "").strip() or None
            if not raw:
                # 空地址配了标签也是半成品：要么填地址，要么把这一行删掉
                if label:
                    raise ValueError("附加 IP 有空地址却带了标签，请填写地址或移除该行")
                continue
            try:
                addr = str(ipaddress.ip_address(raw))
            except ValueError:
                raise ValueError(f"附加 IP「{raw}」不是合法的 IPv4 或 IPv6 地址") from None
            if label and label not in IP_LABELS:
                raise ValueError(
                    f"附加 IP「{addr}」的地址标签只能是：{'、'.join(IP_LABELS)}")
            item.ip, item.label = addr, label
            if addr not in seen:
                seen.append(addr)
        if len(seen) > MAX_EXTRA_IPS:
            raise ValueError(
                f"一台机器最多登记 {MAX_IPS} 个 IP（含主 IP），现在有 {len(seen) + 1} 个")
        return [i for i in v if (i.ip or "").strip()]

    @model_validator(mode="after")
    def _not_the_main_ip(self) -> "VmEdit":
        # 同一个地址登记两遍，网段占用统计去重后只算一个，页面却显示两处，看着像漏了
        if self.ip and self.ip in [e.ip for e in self.extra_ips]:
            raise ValueError(f"附加 IP 里有地址与主 IP 重复：{self.ip}")
        return self

    @field_validator("expiry_date")
    @classmethod
    def _expiry(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        if not v:
            return None
        try:
            return str(date.fromisoformat(v))
        except ValueError:
            raise ValueError("到期日期要写成 2026-12-31 这样的日期") from None

    @field_validator("plan_duration")
    @classmethod
    def _duration(cls, v: str | None) -> str | None:
        """只收档位；顺手把"3 个月"这类带空格的旧写法归一化，其余自由文本一律拒。"""
        v = (v or "").strip()
        if not v:
            return None
        fixed = v.replace(" ", "")
        # 服务工单的使用期限精确到天，保留原值供后续编辑。
        if fixed.endswith("天") and fixed[:-1].isascii() and fixed[:-1].isdigit() and len(fixed) <= 6 and 1 <= int(fixed[:-1]) <= 36500:
            return fixed
        if fixed not in PLAN_DURATIONS:
            raise ValueError(f"计划使用时长只能选：{'、'.join(PLAN_DURATIONS)}")
        return fixed

    @field_validator(*(name for name in _TEXT_CAPS))
    @classmethod
    def _text(cls, v: str | None, info) -> str | None:
        v = (v or "").strip() or None
        label, cap = _TEXT_CAPS[info.field_name]
        if v and len(v) > cap:
            raise ValueError(f"{label}最多 {cap} 字，现在有 {len(v)} 字")
        return v

    @field_validator(*(name for name in _ENUMS))
    @classmethod
    def _enum(cls, v: str | None, info) -> str | None:
        v = (v or "").strip() or None
        if v is None:
            return None
        allowed, label = _ENUMS[info.field_name]
        if v not in allowed:
            raise ValueError(f"{label}只能选：{'、'.join(allowed.values())}")
        return v


# 手动登记的两栏身份：库里 NOT NULL，又没有档位可查，只能由登记者自己写，所以只封列宽
_CREATE_CAPS = {"name": ("名称", 128), "node": ("节点", 64)}
# 电源状态没有"未知"这一档（ENUM 只有两态）：手动行的这一栏由登记者断言，不给静默默认值
_POWERS = {"running": "运行中", "stopped": "已关机"}
# 规格三栏填不了就留空（存 0），页面那一格本来就把 0 读作"没这个数"；
# 上限只用来拦"粘进来一整段文字"这种误操作，内存按 MB 存，2 TB 够到任何真实机器
_CREATE_SPECS = {"cpu": ("CPU 核数", 4096), "memory_mb": ("内存 MB", 2_097_152),
                 "disk_gb": ("磁盘 GB", 2_097_152)}


class VmCreate(VmEdit):
    """手动登记一台不在任何数据源里的机器：业务字段沿用 VmEdit 的全部校验，这里只加身份与规格。

    VMID 不在表单里：那个号是 PVE 发的，手动登记的机器没有这个号，库里恒为 0，
    页面按「手动录入」呈现。MAC、PVE 创建时间、数据源可见性也不在这里——
    那三栏是数据源的事实，人工填等于拿猜测冒充读数。
    """
    name: str | None = None
    node: str | None = None
    power_state: str | None = None
    cpu: int = 0
    memory_mb: int = 0
    disk_gb: int = 0

    @field_validator("name", "node")
    @classmethod
    def _identity(cls, v: str | None, info) -> str:
        label, cap = _CREATE_CAPS[info.field_name]
        v = (v or "").strip()
        if not v:
            raise ValueError(f"请填写{label}")
        if len(v) > cap:
            raise ValueError(f"{label}最多 {cap} 字，现在有 {len(v)} 字")
        return v

    @field_validator("power_state")
    @classmethod
    def _power(cls, v: str | None) -> str:
        if v not in _POWERS:
            raise ValueError(f"电源状态只能选：{'、'.join(_POWERS.values())}")
        return v

    # 空着没填与"0 核"在库里是同一个 0，所以先把空串收成 0，再统一比上限
    @field_validator("cpu", "memory_mb", "disk_gb", mode="before")
    @classmethod
    def _blank(cls, v, info) -> int:
        if v is None or (isinstance(v, str) and not v.strip()):
            return 0
        if isinstance(v, str):
            try:
                return int(v.strip())
            except ValueError:
                raise ValueError(f"{_CREATE_SPECS[info.field_name][0]}要填整数") from None
        return v

    @field_validator(*(name for name in _CREATE_SPECS))
    @classmethod
    def _spec(cls, v: int, info) -> int:
        label, cap = _CREATE_SPECS[info.field_name]
        if v > cap:
            raise ValueError(f"{label}最多 {cap}")
        if v < 0:
            raise ValueError(f"{label}不能是负数")
        return v


def _person_label(cur, user_id: int | None) -> str | None:
    """外键 → 人名，顺便当校验用：库里查不到这个人就是脏请求。"""
    if user_id is None:
        return None
    cur.execute("SELECT COALESCE(NULLIF(display_name, ''), username) AS n FROM users "
                "WHERE id = %s", (user_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=422, detail="所选人员不存在，请重新选择")
    return row["n"]


def _log_manual(cur, vm: dict, field: str, old: str | None, new: str | None,
                user: dict, action: str = "update") -> None:
    """人工登记一栏一条审计，与同步变更排在同一条时间线上，操作人就是登录名。

    source_host_id 是必填的键：手动登记的机器这一栏本来就是 None，同步行才带得出数据源——
    少了它审计里就没有「这台机器钉在哪个集群」这一维，按机器聚合会把撞名的两台并成一台。

    `action` 默认「修改」：`edit_vm` 一次 PUT 改七栏，七行都是修改，同一只批次号
    （`user["batch"]`，一次请求一把）把它们串回"这一个人的一次操作"。
    建档（create）与注销（delete）那两条路各自显式传自己的档位。
    """
    oplog.insert(cur, event_type="manual_edit", object_type="vm", action=action,
                 field=field, old=old, new=new, user=user, vm=oplog.vm_of(vm))


class HostSyncOut(BaseModel):
    host_id: int
    host_name: str
    ok: bool
    pve_version: str | None = None
    vm_count: int = 0
    created: int = 0
    changed: int = 0
    missing: int = 0
    error: str | None = None


class SyncReport(BaseModel):
    at: str
    hosts: list[HostSyncOut]
    created: int
    changed: int
    missing: int
    ledger_rows: int


# 手动同步可能被连点两次；两条并发的 upsert 会在唯一键上互相打架，直接拒掉后来者
_sync_lock = threading.Lock()


def _parse_extra(text: str | None) -> list[ExtraIp]:
    """_SELECT_VMS 把附加地址拼成 `ip#标签` 用空格分隔带回，这里拆回结构体（无标签时 # 后为空）。"""
    out: list[ExtraIp] = []
    for token in (text or "").split(" "):
        if not token:
            continue
        ip, _, label = token.partition("#")
        out.append(ExtraIp(ip=ip, label=label or None))
    return out


def _net_fields(row: dict, plan: list[dict]) -> dict:
    """拿主 IP 去网段规划里对号，返回 `VmOut` 的那四栏。

    判档一律交给 `segments.match_ip`，池子算术只写在那一处；这里只负责把各档翻成界面措辞，
    免得上面多一套下面多一套口径。**判不出就是判不出**：`cidr`（在某个段里却没占任何一条
    可分配范围）与 `outside`（不在任何已登记网段）统一说"未知网络"，2026-10-16 用户点名
    "不要自行推断"——不拿段名、也不拿候选标签去凑；两档各自的原因挂在 `net_note` 上。
    `empty`/`invalid` 是"压根没有可判的地址"，与"有地址但判不出"不同成因，所以仍是 `-` + 各自的措辞。
    """
    hit = match_ip(row["ip"], plan)
    kind = hit["kind"]
    if kind == "pool":
        return {"net_kind": kind, "net_label": hit["label"],
                "net_color": hit["color"], "net_note": hit["note"]}
    if kind in ("cidr", "outside"):
        return {"net_kind": kind, "net_label": "未知网络",
                "net_color": None, "net_note": hit["note"]}
    if kind == "invalid":
        return {"net_kind": kind, "net_label": None, "net_color": None,
                "net_note": f"主 IP「{hit['ip']}」不是可解析的地址"}
    return {"net_kind": "empty", "net_label": None, "net_color": None,
            "net_note": "未登记主 IP，无从判断归属"}


def _vm_out(row: dict, plan: list[dict]) -> VmOut:
    live = liveness_of(row["pwd_check"], row["power_state"], bool(row["has_pwd"]),
                       row["probe_reason"], row["asset_status"])
    return VmOut(
        id=row["id"], vmid=row["vmid"], node=row["node"],
        source_host_id=row["source_host_id"], source_host=row["source_host"],
        record_source=row["record_source"],
        name=row["name"], cpu=row["cpu"], memory_mb=row["memory_mb"],
        disk_gb=row["disk_gb"], power_state=row["power_state"],
        ip=row["ip"], mac=row["mac"], ip_source=row["ip_source"],
        extra_ips=_parse_extra(row["extra_ips"]),
        created_at_pve=_fmt(row["created_at_pve"]),
        owner_type=row["owner_type"], owner_object=row["owner_object"],
        owner_user_id=row["owner_user_id"], owner_user=row["owner_user"],
        env=row["env"], importance=row["importance"],
        purpose=row["purpose"], remark=row["remark"],
        plan_duration=row["plan_duration"], expiry_date=_date(row["expiry_date"]),
        asset_status=row["asset_status"],
        missing_fields=_missing_items(row),
        registrar_id=row["registrar_id"], registrar=row["registrar"],
        has_credential=bool(row["has_pwd"]), root_user=row["root_user"],
        liveness=live, liveness_label=RECYCLED_LABEL if live == RECYCLED_KEY else LIVENESS_LABEL[live],
        pwd_checked_at=_fmt(row["pwd_checked_at"]),
        first_seen_sync_at=_fmt(row["first_seen_sync_at"]),
        missing_since=_fmt(row["missing_since"]),
        superseded_at=_fmt(row["superseded_at"]),
        last_seen_sync_at=_fmt(row["last_seen_sync_at"]),
        created_at=_fmt(row["created_at"]), updated_at=_fmt(row["updated_at"]),
        **_net_fields(row, plan),
    )


_SELECT_VMS = (
    "SELECT v.id, v.vmid, v.node, v.source_host_id, v.record_source, h.name AS source_host, v.name, "
    "v.cpu, v.memory_mb, v.disk_gb, v.power_state, v.ip, v.mac, v.ip_source, v.created_at_pve, "
    "v.owner_type, v.owner_object, v.owner_user_id, "
    "COALESCE(NULLIF(o.display_name, ''), o.username) AS owner_user, "
    "v.env, v.importance, "
    "v.purpose, v.remark, v.plan_duration, v.expiry_date, v.asset_status, "
    # 附加地址拼成一串带回（每台最多 MAX_EXTRA_IPS 个，相关子查询比再开一次全表查询便宜）；
    # '#' 不是 IPv6 的合法字符，所以拿它当地址与标签的分隔符不会撞车
    "(SELECT GROUP_CONCAT(CONCAT(i.ip, '#', IFNULL(i.label, '')) ORDER BY i.id "
    " SEPARATOR ' ') FROM vm_ips i "
    " WHERE i.vm_id = v.id) AS extra_ips, "
    "v.registrar_id, COALESCE(NULLIF(r.display_name, ''), r.username) AS registrar, "
    # 凭据只带"有没有登记 + 账户名 + 存活判据的输入"，password_enc 不参与台账查询。
    # pwd_check 与最近一次探测成因都在 `app/liveness.py::liveness_of` 一处换算成结论：
    # 台账这一列与存活检测页读的是同一条表达式与同一只函数，不会一台机器两个页面两种说法
    "(c.id IS NOT NULL AND c.password_enc IS NOT NULL) AS has_pwd, c.root_user, c.pwd_check, "
    "c.pwd_checked_at, "
    f"{REASON_SQL} AS probe_reason, "
    "v.first_seen_sync_at, v.missing_since, v.superseded_at, v.last_seen_sync_at, "
    "v.created_at, v.updated_at "
    "FROM vms v "
    "LEFT JOIN pve_hosts h ON h.id = v.source_host_id "
    "LEFT JOIN users o ON o.id = v.owner_user_id "
    "LEFT JOIN users r ON r.id = v.registrar_id "
    "LEFT JOIN vm_credentials c ON c.vm_id = v.id "
)


def _vm_or_404(cur, vm_id: int) -> dict:
    cur.execute(_SELECT_VMS + "WHERE v.id = %s", (vm_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="台账记录不存在")
    return row


def _log_event(cur, vm_id: int, name: str, node: str, vmid: int, field: str,
               old: str | None, new: str | None, source: dict, *, ip: str | None,
               batch: str) -> None:
    """写一条同步审计。detail 里固定带上数据源身份，脱离台账行也能追溯回来源。

    ip 是必填的关键字参数：这台机器此刻的地址要跟着这条留痕一起落库，
    日后注销或改地址都不能把它带走——少传就当漏了一栏，宁可报错也不静默写空。
    数据源同时进快照列（不只 detail）：按机器聚合要的是 SQL 里比较得出的那一栏。
    batch 同样是必填的关键字：一轮同步动了几十台机器、上百个字段，那全然是**一件事**
    （同一只批次号），页面上才说得出"这一轮改了什么"。人在页面上点的那一轮与排程进程
    到点发的那一轮各有一把号，由 `run_sync` 现造，不在这里猜。
    """
    oplog.insert(cur, event_type="sync_change", object_type="vm", action="collect",
                 field=field, old=old, new=new, operator=SYNC_OPERATOR, batch=batch,
                 vm=oplog.vm_snapshot(vm_id=vm_id, name=name, node=node, vmid=vmid,
                                      source_host_id=source["id"], ip=ip),
                 detail={"source_host_id": source["id"], "source_host": source["name"],
                         "api_addr": source["api_addr"],
                         "pve_version": source["pve_version"]})


def _insert_vm(cur, source: dict, vm: pveclient.VmInfo, batch: str) -> int:
    cur.execute(
        "INSERT INTO vms (vmid, node, source_host_id, name, cpu, memory_mb, disk_gb, "
        "power_state, mac, created_at_pve, asset_status, first_seen_sync_at, last_seen_sync_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', NOW(), NOW())",
        (vm.vmid, vm.node, source["id"], vm.name[:128], vm.cpu, vm.memory_mb,
         vm.disk_gb, vm.power_state, vm.mac, vm.created_at_pve),
    )
    cur.execute("SELECT LAST_INSERT_ID() AS id")
    vm_id = cur.fetchone()["id"]
    # 刚建档这台机器库里还没有任何人工登记，地址栏本来就是空——这条留痕就照实留空
    _log_event(cur, vm_id, vm.name, vm.node, vm.vmid, "纳管", None,
               f"{source['name']} / {vm.node} / VMID {vm.vmid}", source, ip=None,
               batch=batch)
    return vm_id


def _update_vm(cur, source: dict, old_row: dict, vm: pveclient.VmInfo,
               batch: str) -> int:
    """只写真正变化的技术字段，同时把"这次还在"记下来；返回变更字段数。

    磁盘、创建时间、MAC 都可能这一轮读不到（逐台那次 config 请求失败），读到 None 时
    一律不写——已有值抹掉是假信息，留着旧值才是对台账最诚实的做法。
    """
    sets, args = ["last_seen_sync_at=NOW()", "missing_since=NULL"], []
    if old_row["source_host_id"] is None:
        # 历史遗留的无源记录被本次同步认领，来源同样要留痕
        sets.append("source_host_id=%s")
        args.append(source["id"])
        _log_event(cur, old_row["id"], vm.name, vm.node, vm.vmid, "数据源补齐", None,
                   source["name"], source, ip=old_row["ip"], batch=batch)
    if old_row["missing_since"] is not None:
        # 上次没看见、这次又看见了：不写这条，审计里就只留"消失"、没有"回来"，链子断一半
        _log_event(cur, old_row["id"], vm.name, vm.node, vm.vmid, "数据源重新出现",
                   "上次同步未见", "本次同步可见", source, ip=old_row["ip"], batch=batch)
    changed = 0
    for column, label, fmt in _TECH_FIELDS:
        new_value = getattr(vm, column)
        if old_row[column] == new_value:
            continue
        changed += 1
        sets.append(f"{column}=%s")
        args.append(new_value)
        _log_event(cur, old_row["id"], vm.name, vm.node, vm.vmid, label,
                   fmt(old_row[column]), fmt(new_value), source, ip=old_row["ip"],
                   batch=batch)
    for column, label, fmt, overwrite in _SOFT_TECH_FIELDS:
        new_value = getattr(vm, column)
        old_value = old_row[column]
        # 这一栏本轮没读到（None）就当没这回事：不能把"请求失败"写成"数据源说它是空的"
        if new_value is None or old_value == new_value:
            continue
        # 补录型的字段（创建时间）只在空着的时候补，有值就是既成事实，不再重写
        if not overwrite and old_value is not None:
            continue
        changed += 1
        sets.append(f"{column}=%s")
        args.append(new_value)
        _log_event(cur, old_row["id"], vm.name, vm.node, vm.vmid, label,
                   fmt(old_value) or "未记录", fmt(new_value), source, ip=old_row["ip"],
                   batch=batch)
    args.append(old_row["id"])
    cur.execute(f"UPDATE vms SET {', '.join(sets)} WHERE id=%s", args)
    return changed


def _identity_conflicts(old_row: dict, vm: pveclient.VmInfo) -> list[tuple[str, str, str]]:
    """同一个 VMID 下，两边都读到了值、而且对不上的那几栏：[(栏名, 台账值, 数据源值)]。

    判据只用 PVE 创建时间与主网卡 MAC。VMID 在机器删除后会被 PVE 重新分配，名字更是可以
    随便重名，这两样才是"同一台"的凭据。任何一边读不到（逐台 config 请求失败时是 None）
    就不拿这一栏下结论：读不到不等于对不上，返回空表示没有证据说它们不是同一台。
    """
    found: list[tuple[str, str, str]] = []
    old_created, new_created = old_row["created_at_pve"], vm.created_at_pve
    if old_created is not None and new_created is not None and old_created != new_created:
        found.append(("PVE 创建时间", old_created.strftime("%Y-%m-%d %H:%M:%S"),
                      new_created.strftime("%Y-%m-%d %H:%M:%S")))
    old_mac, new_mac = old_row["mac"], vm.mac
    if old_mac and new_mac and old_mac.upper() != new_mac.upper():
        found.append(("MAC 地址", old_mac, new_mac))
    return found


def _supersede_vm(cur, source: dict, old_row: dict, conflicts: list[tuple[str, str, str]],
                  batch: str) -> None:
    """同号又来了另一台机器：原记录封存，不再参与同步，唯一键随之让出这个 VMID。

    原记录不删、不改技术字段：它说的是已经不在了的那一台，台账上留着它的归属与历史。
    missing_since 也不清——它在数据源上确实没再出现过。
    """
    cur.execute("UPDATE vms SET superseded_at = NOW() WHERE id = %s", (old_row["id"],))
    detail = "；".join(f"{label}：台账 {old} / 数据源 {new}" for label, old, new in conflicts)
    _log_event(cur, old_row["id"], old_row["name"], old_row["node"], old_row["vmid"],
               "身份核对", "原机器未再出现",
               f"同 VMID 出现另一台机器，原记录标记为已被取代（{detail}）",
               source, ip=old_row["ip"], batch=batch)
    log.warning("vm_superseded vm=%s(%s/%s) source=%s conflicts=%s",
                old_row["name"], old_row["node"], old_row["vmid"], source["name"], detail)


def _sync_one_host(cur, source: dict, inventory: pveclient.Inventory,
                   batch: str) -> HostSyncOut:
    """把一个数据源的清单并进台账：新增建档、已有比对、未见标 missing。

    已回收与已被取代的行是历史记录，整行不参与同步：不比对、不标未见、不被认领。
    否则 PVE 上回收后复用的同号机器会被写进旧行，旧行的归属与到期信息也会被新机器继承。
    """
    fetched = {vm.vmid: vm for vm in inventory.vms}
    # 丢弃采集途中已归档的旧快照。下一轮正常认领同号新机。
    frozen = set()
    if source.get("fetched_after"):
        # 在途工单依赖申请时的身份。同步不能用后来复用的 VMID 覆写待核验的原资产。
        cur.execute("SELECT active_vm_id FROM service_recycle_runs WHERE source_host_id=%s "
                    "AND active_vm_id IS NOT NULL", (source["id"],))
        frozen = {r["active_vm_id"] for r in cur.fetchall()}
        cur.execute("SELECT vmid FROM vm_archive WHERE source_host_id=%s AND archived_at>=%s",
                    (source["id"],source["fetched_after"]))
        for archived in cur.fetchall():
            fetched.pop(archived["vmid"],None)
    cur.execute(
        "SELECT id, vmid, node, name, cpu, memory_mb, disk_gb, power_state, ip, "
        "created_at_pve, mac, source_host_id, missing_since FROM vms "
        # 无源的历史行（迁移 0016 之前塞进来的）在这里按 节点+VMID 被认领，见 _update_vm；
        # 手动登记的行不参与认领：它说的是另一台机器，节点名撞上 PVE 也不等于同一台
        "WHERE (source_host_id = %s "
        "OR (source_host_id IS NULL AND record_source = 'sync')) "
        "AND asset_status <> 'recycled' AND superseded_at IS NULL",
        (source["id"],),
    )
    rows = cur.fetchall()
    nodes = {vm.node for vm in inventory.vms}
    existing = {r["vmid"]: r for r in rows if r["source_host_id"] == source["id"]}
    unclaimed = {(r["node"], r["vmid"]): r for r in rows
                 if r["source_host_id"] is None and r["node"] in nodes}

    created = changed = missing = 0
    for vmid, vm in fetched.items():
        row = existing.get(vmid) or unclaimed.pop((vm.node, vmid), None)
        if row is None:
            _insert_vm(cur, source, vm, batch)
            created += 1
            continue
        if row["id"] in frozen:
            continue
        # 只有"曾经消失、现在同号又出现"才需要核对是不是同一台：一路都看得见的行，
        # 同号就是它自己。核对不出矛盾（含读不到值）按原逻辑认回，清掉 missing_since
        if row["missing_since"] is not None:
            conflicts = _identity_conflicts(row, vm)
            if conflicts:
                # 先封存旧行再建新行：旧行不让出唯一键，新行的 INSERT 会撞键
                _supersede_vm(cur, source, row, conflicts, batch)
                _insert_vm(cur, source, vm, batch)
                created += 1
                continue
        if _update_vm(cur, source, row, vm, batch):
            changed += 1

    for vmid, row in existing.items():
        if vmid in fetched or row["id"] in frozen:
            continue
        # 只在第一次没看见时落时间：之后每轮都没看见，起始时间不能跟着刷新，
        # 否则"数据源未见起始"永远是最近一次同步的时间，而不是真正消失的那一刻
        if row["missing_since"] is None:
            missing += 1
            _log_event(cur, row["id"], row["name"], row["node"], vmid,
                       "数据源未再发现", "本次同步可见", "本次同步未见", source,
                       ip=row["ip"], batch=batch)
            cur.execute("UPDATE vms SET missing_since = NOW() WHERE id = %s", (row["id"],))

    cur.execute(
        "UPDATE pve_hosts SET status='connected', pve_version=%s, vm_count=%s, "
        "last_sync_at=NOW(), last_error=NULL WHERE id=%s",
        (inventory.version, len(fetched), source["id"]),
    )
    return HostSyncOut(host_id=source["id"], host_name=source["name"], ok=True,
                       pve_version=inventory.version, vm_count=len(fetched),
                       created=created, changed=changed, missing=missing)


def _mark_host_failed(cur, host_id: int, error: str) -> None:
    """同步失败与连接测试失败同一口径：状态、错误写回，旧的 vm_count 不动。"""
    cur.execute("UPDATE pve_hosts SET status='failed', last_error=%s, pve_version=NULL, "
                "last_sync_at=NOW() WHERE id=%s", (error[:255], host_id))


def _hosts_to_sync() -> list[dict]:
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, name, api_addr, port, realm, account, password_enc "
                "FROM pve_hosts WHERE status <> 'disabled' ORDER BY id"
            )
            return list(cur.fetchall())


@router.get("/vms", response_model=list[VmOut])
def list_vms(user: dict = Depends(current_user), archived: bool = False):
    """全量台账，按数据源 → 节点 → VMID 排；筛选交给前端，台数量级不需要分页。"""
    with session() as conn:
        with conn.cursor() as cur:
            if archived:
                from .vm_archive import archived_rows
                return archived_rows(cur)
            cur.execute(_SELECT_VMS + "WHERE v.asset_status<>'recycled' ORDER BY h.name, v.node, v.vmid")
            rows = cur.fetchall()
            # 规划一次读全，逐台拿去对号；规划是个位数级别的表，比一台查一次便宜
            plan = plan_rows(cur)
            from .instance_workflow import builtin
            admin = builtin(cur,user)
            return [_vm_out(r,plan).model_copy(update={"can_apply_recycle":bool(
                (admin or r["owner_user_id"]==user["id"]) and r["source_host_id"] and
                r["record_source"]=="sync" and not r["superseded_at"])}) for r in rows]


@router.post("/vms", response_model=VmOut)
def create_vm(body: VmCreate, user: dict = Depends(editor_user)):
    """手动登记一台不在数据源里的机器：建档、逐栏留痕、按九项判据对齐状态，一次事务里做完。

    身份是 (无数据源, 节点, VMID 0)，靠 record_source 与同步行区分开；唯一键里有
    source_host_id，而 NULL 在 MySQL 唯一索引里互不相等，所以手动行不会跟任何同步行打架。
    Root 凭据不在这里写：它有自己的接口与留痕（pwd_access），前端登记完紧接着调它，
    台账这条就不越界去碰密文。
    """
    with session() as conn:
        with conn.cursor() as cur:
            # 长期与到期日不能同时成立，这条与 PUT 同一句措辞
            if body.plan_duration == LONG_TERM and body.expiry_date:
                raise HTTPException(status_code=422,
                                    detail="计划使用时长选「长期」时不应登记到期日期")
            _person_label(cur, body.owner_user_id)
            cur.execute(
                "INSERT INTO vms (vmid, node, source_host_id, record_source, name, cpu, "
                "memory_mb, disk_gb, power_state, asset_status, registrar_id, ip, ip_source, "
                "owner_type, owner_object, owner_user_id, env, importance, purpose, remark, "
                "plan_duration, expiry_date) "
                "VALUES (0, %s, NULL, 'manual', %s, %s, %s, %s, %s, 'pending', %s, %s, %s, "
                "%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (body.node, body.name, body.cpu, body.memory_mb, body.disk_gb,
                 body.power_state, user["id"], body.ip, "manual" if body.ip else None,
                 body.owner_type, body.owner_object, body.owner_user_id, body.env,
                 body.importance, body.purpose, body.remark, body.plan_duration,
                 date.fromisoformat(body.expiry_date) if body.expiry_date else None),
            )
            cur.execute("SELECT LAST_INSERT_ID() AS id")
            vm_id = cur.fetchone()["id"]
            row = _vm_or_404(cur, vm_id)
            # 建档一条，他填进来的每一栏再各留一条：与人工编辑同一套措辞，
            # 变更史里"这台机器是谁、什么时候登记上的"和"上面写了什么"是同一条时间线。
            # 这一批全部记「新建」——旧值一律为空，说"修改"就成了假账。
            _log_manual(cur, row, "台账记录", None, "手动录入", user, action="create")
            for column, label, fmt in _BIZ_FIELDS:
                new_value = getattr(body, column)
                if new_value is None:
                    continue
                # 负责人存的是外键，留痕要写人名；人名就在刚读回的那一行里
                shown = (row[_PERSON_KEYS[column]] if column in _PERSON_KEYS
                         else fmt(new_value))
                _log_manual(cur, row, label, None, shown, user, action="create")
            if body.extra_ips:
                _write_extra_ips(cur, vm_id, [], body.extra_ips)
                _log_manual(cur, row, "附加 IP", None, _ips_text(body.extra_ips),
                            user, action="create")
            # 手动行也一样过九项判据：Root 密码这一项此刻还不存在，
            # 所以刚登记上的机器先落在待补录，补完凭据由凭据接口把它推成在用
            flipped = apply_completion(cur, vm_id, user)
            filled = "、".join(label for column, label, _f in _BIZ_FIELDS
                             if getattr(body, column) is not None) or "无"
            log.info("ledger_manual_entry by=%s role=%s vm=%s(%s) fields=%s status=%s",
                     user["username"], user["role"], body.name, body.node, filled,
                     flipped[1] if flipped else ASSET_STATUSES[row["asset_status"]])
            return _vm_out(_vm_or_404(cur, vm_id), plan_rows(cur))


@router.get("/vms/{vm_id}", response_model=VmDetail)
def get_vm(vm_id: int, user: dict = Depends(current_user), archived: bool = False):
    with session() as conn:
        with conn.cursor() as cur:
            if archived:
                from .vm_archive import archived_rows
                records = archived_rows(cur,vm_id)
                if not records:
                    raise HTTPException(404, "已回收资产不存在")
                vm = records[0]
            else:
                vm = _vm_out(_vm_or_404(cur, vm_id), plan_rows(cur))
            link = "archive_vm_id" if archived else "vm_id"
            cur.execute(
                "SELECT event_type, field, old_value, new_value, operator, occurred_at "
                f"FROM vm_change_logs WHERE {link} = %s ORDER BY occurred_at DESC, id DESC LIMIT 100",
                (vm_id,),
            )
            logs = [LogOut(event_type=r["event_type"], field=r["field"],
                           old_value=r["old_value"], new_value=r["new_value"],
                           operator=r["operator"], occurred_at=_fmt(r["occurred_at"]))
                    for r in cur.fetchall()]
        return VmDetail(vm=vm, logs=logs)


def _ips_text(entries: list[ExtraIp]) -> str | None:
    """附加 IP 在审计里写成一条，而不是每个地址一条：改的是"这台机器有哪几个地址、各干什么"这件事。"""
    return " ".join(f"{i.ip}({i.label})" if i.label else i.ip for i in entries) or None


def _ip_pairs(entries: list[ExtraIp]) -> list[tuple[str, str | None]]:
    """按 (地址, 标签) 比较：只换顺序不算改动，但只改标签算——它是这条地址的用途说明。"""
    return [(i.ip, i.label or None) for i in entries]


def _write_extra_ips(cur, vm_id: int, old: list[ExtraIp], new: list[ExtraIp]) -> None:
    """按差量写 vm_ips：只删去掉的、只补新增的，留下的地址不动主键与登记时间；标签变了就地 UPDATE。"""
    old_map = {i.ip: i.label for i in old}
    new_map = {i.ip: i.label for i in new}
    removed = [ip for ip in old_map if ip not in set(new_map)]
    if removed:
        marks = ", ".join(["%s"] * len(removed))
        cur.execute(f"DELETE FROM vm_ips WHERE vm_id = %s AND ip IN ({marks})",
                    [vm_id, *removed])
    for ip, label in new_map.items():
        if ip not in old_map:
            cur.execute("INSERT INTO vm_ips (vm_id, ip, label) VALUES (%s, %s, %s)",
                        (vm_id, ip, label))
        elif old_map[ip] != label:
            cur.execute("UPDATE vm_ips SET label = %s WHERE vm_id = %s AND ip = %s",
                        (label, vm_id, ip))


@router.put("/vms/{vm_id}", response_model=VmOut)
def edit_vm(vm_id: int, body: VmEdit, user: dict = Depends(editor_user)):
    """人工登记业务字段：逐栏比对，只写真正改过的栏，每改一栏留一条 manual_edit 审计。"""
    with session() as conn:
        with conn.cursor() as cur:
            row = _vm_or_404(cur, vm_id)
            # 这一栏是现算的，不进 UPDATE 的字段表；改完回读的行也拿同一份规划去对号
            plan = plan_rows(cur)
            # 停用 = 冻结。允许改就等于允许"停在停用态却一路改下去"，那这条线拦不住任何东西；
            # 要改先启用，启用要过判据，所以改完的机器一定是登记齐的
            assert_not_stopped(row)
            # 长期与到期日不能同时成立。只在两栏任一动过时判这条，
            # 否则历史里的矛盾记录会让这台机器任何一栏都改不动
            if body.plan_duration != row["plan_duration"] or (
                (body.expiry_date or None) != _date(row["expiry_date"])
            ):
                if body.plan_duration == LONG_TERM and body.expiry_date:
                    raise HTTPException(status_code=422,
                                        detail="计划使用时长选「长期」时不应登记到期日期")
            new_owner = _person_label(cur, body.owner_user_id)
            updates: list[tuple[str, object, str, str | None, str | None]] = []
            for column, label, fmt in _BIZ_FIELDS:
                new_value = getattr(body, column)
                old_value = row[column]
                if column == "expiry_date" and new_value:
                    new_value = date.fromisoformat(new_value)
                if old_value == new_value:
                    continue
                if column in _PERSON_KEYS:
                    updates.append((column, new_value, label, row[_PERSON_KEYS[column]],
                                    new_owner))
                else:
                    updates.append((column, new_value, label, fmt(old_value), fmt(new_value)))
            old_extras = _parse_extra(row["extra_ips"])
            # 只调顺序不算改动：地址与标签的集合没变，删了重建只会让登记时间凭空刷新
            extras_changed = set(_ip_pairs(old_extras)) != set(_ip_pairs(body.extra_ips))
            if not updates and not extras_changed:
                return _vm_out(row, plan)
            # 同步建起来的行没有录入责任人；第一次有人替它补齐登记，就记在谁头上
            if row["registrar_id"] is None:
                who = _person_label(cur, user["id"])
                updates.append(("registrar_id", user["id"], "录入责任人", None, who))
            sets, args = [], []
            for column, value, label, old_text, new_text in updates:
                sets.append(f"{column}=%s")
                args.append(value)
                _log_manual(cur, row, label, old_text, new_text, user)
            if any(u[0] == "ip" for u in updates):
                # 手工填的地址要标成 manual，将来同步带回 agent/dhcp 的来源才有依据可比
                sets.append("ip_source=%s")
                args.append("manual" if body.ip else None)
            if sets:
                args.append(vm_id)
                cur.execute(f"UPDATE vms SET {', '.join(sets)} WHERE id=%s", args)
            if extras_changed:
                _write_extra_ips(cur, vm_id, old_extras, body.extra_ips)
                _log_manual(cur, row, "附加 IP", _ips_text(old_extras),
                            _ips_text(body.extra_ips), user)
            changed = [u[2] for u in updates] + (["附加 IP"] if extras_changed else [])
            # 资产状态跟着九项判据走：这一栏不在表单里，齐了自动转在用、缺了自动回到待补录，
            # 页面因此不需要"标记为在用"的按钮，人也没法把没登记完的机器标成在用
            flipped = apply_completion(cur, vm_id, user)
            if flipped:
                changed.append("资产状态")
            log.info("ledger_manual_update by=%s role=%s vm=%s(%s/%s) changed=%s",
                     user["username"], user["role"], row["name"], row["node"], row["vmid"],
                     "、".join(changed))
            return _vm_out(_vm_or_404(cur, vm_id), plan)


class VmStatusEdit(BaseModel):
    """启停按钮的请求体：只有在用与停用两值可写，其余状态由各自的流程负责。"""
    asset_status: str

    @field_validator("asset_status")
    @classmethod
    def _toggled(cls, v: str) -> str:
        if v not in _TOGGLED_STATUSES:
            raise ValueError(f"启停只能在{'、'.join(_TOGGLED_STATUSES.values())}之间切换")
        return v


@router.patch("/vms/{vm_id}", response_model=VmOut)
def toggle_vm_status(vm_id: int, body: VmStatusEdit, user: dict = Depends(editor_user)):
    """把一台机器切成在用或停用。同值直接返回，不产生审计，前端重复点也不会刷出空记录。"""
    with session() as conn:
        with conn.cursor() as cur:
            from .vm_archive import assert_idle
            cur.execute("SELECT id FROM vms WHERE id=%s FOR UPDATE", (vm_id,))
            cur.fetchone()
            assert_idle(cur,vm_id)
            row = _vm_or_404(cur, vm_id)
            plan = plan_rows(cur)
            current = row["asset_status"]
            if current not in _TOGGLED_STATUSES:
                raise HTTPException(
                    status_code=409,
                    detail=f"这台机器现在是「{ASSET_STATUSES.get(current, current)}」，"
                           "启停按钮只切换在用与停用")
            if current == body.asset_status:
                return _vm_out(row, plan)
            if body.asset_status == "in_use":
                cur.execute("SELECT id FROM recycle_items WHERE vm_id=%s AND dispose_state='pending' LIMIT 1", (vm_id,))
                if cur.fetchone():
                    raise HTTPException(status_code=409, detail="资产存在待处置的回收申请，请先取消申请")
                # 没补录完的机器不能标成在用：待补录是"记录还不成立"，在用是"记录已经成立"
                cur.execute(_COMPLETENESS_ONE, (vm_id,))
                gap = _missing_items(cur.fetchone())
                if gap:
                    raise HTTPException(
                        status_code=422,
                        detail=f"还有 {len(gap)} 项未登记：{'、'.join(gap)}")
            cur.execute("UPDATE vms SET asset_status = %s WHERE id = %s",
                        (body.asset_status, vm_id))
            # 这一档的动词跟着按钮走：页面上那两颗就叫「启用」「停用」，不自造第三种说法
            _log_manual(cur, row, "资产状态", ASSET_STATUSES[current],
                        ASSET_STATUSES[body.asset_status], user,
                        action="enable" if body.asset_status == "in_use" else "disable")
            log.info("asset_status_toggled by=%s role=%s vm=%s(%s/%s) from=%s to=%s",
                     user["username"], user["role"], row["name"], row["node"], row["vmid"],
                     ASSET_STATUSES[current], ASSET_STATUSES[body.asset_status])
            return _vm_out(_vm_or_404(cur, vm_id), plan)


class VmDeletedOut(BaseModel):
    deleted_id: int
    name: str
    node: str
    vmid: int
    logs_kept: int


@router.delete("/vms/{vm_id}", response_model=VmDeletedOut)
def delete_vm(vm_id: int, user: dict = Depends(editor_user)):
    """删除一条台账记录：除了"在用必须先停用"，其余状态没有前置条件（2026-10-14 用户口径）。

    删除是级联的：vm_ips、vm_credentials、liveness_checks 跟着走，所以地址占用、密文、存活
    结论一起清掉。变更史 vm_change_logs 的外键是 ON DELETE SET NULL，行留着、靠快照列
    （名称/节点/VMID）仍然认得出是哪台机器——台账可以注销，已经发生过的事不能被注销。
    """
    with session() as conn:
        with conn.cursor() as cur:
            from .vm_archive import assert_idle
            cur.execute("SELECT id FROM vms WHERE id=%s FOR UPDATE", (vm_id,))
            cur.fetchone()
            assert_idle(cur,vm_id)
            row = _vm_or_404(cur, vm_id)
            if row["asset_status"] == "in_use":
                raise HTTPException(status_code=409, detail=DELETE_IN_USE_HINT)
            cur.execute("SELECT id FROM recycle_items WHERE vm_id=%s AND dispose_state='pending' LIMIT 1", (vm_id,))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail="资产存在待处置的回收申请，请先完成或取消申请")
            cur.execute("SELECT COUNT(*) AS n FROM vm_change_logs WHERE vm_id = %s",
                        (vm_id,))
            kept = cur.fetchone()["n"]
            # 先落一条删除事件再动手：删完这一条也一起 SET NULL 到无源历史里，时间线断不了
            _log_manual(cur, row, "台账记录", ASSET_STATUSES[row["asset_status"]],
                        "已删除", user, action="delete")
            cur.execute("DELETE FROM vms WHERE id = %s", (vm_id,))
            log.info("ledger_record_deleted by=%s role=%s vm=%s(%s/%s) history_kept=%s",
                     user["username"], user["role"], row["name"], row["node"],
                     row["vmid"], kept)
            return VmDeletedOut(deleted_id=vm_id, name=row["name"], node=row["node"],
                                vmid=row["vmid"], logs_kept=kept)


@router.post("/vms/sync", response_model=SyncReport)
def sync_vms(admin: dict = Depends(_sync_admin)):
    """手动同步：页面上那一次点击。判据、单飞与留痕都在 `run_sync` 里——排程进程到点调的是它。"""
    return run_sync(admin["username"], "manual")


def run_sync(actor: str, fired_by: str) -> SyncReport:
    """跑一轮台账同步。人在页面上点的与排程进程到点发的，走的是这一只函数。

    对 PVE 只做 GET（加换票据那一次 POST），写的是自己的库——第八十五轮起它会到点自己动，
    周期是系统设置里那个 `sync.pve_interval_minutes`，进程读的与实际用的同一只数（`jobs`）。
    两道锁：`_sync_lock` 挡同一进程里两个人同时点，`jobs.acquire_guard` 挡 API worker 与
    排程进程撞上（那时同一批数据源会被拉两遍，写进台账的就是两份时间线交织的快照）。
    流水与审计那一头全在 `jobs.start_run`/`finish_run`，这里只负责把行数递过去。
    """
    if not _sync_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="已有一次同步正在执行，请等它结束")
    guard = None
    run_id = None
    run_status, run_error, run_rows = "failed", "这一轮没有跑完", 0
    try:
        guard = jobs.acquire_guard(jobs.JOB_SYNC)
        run_id = jobs.start_run(jobs.JOB_SYNC, fired_by, actor)
        # 这一轮的所有留痕共用流水行号算出来的那把批次号：页面上「这一轮改了什么」
        # 数的就是它——触发那一行、几十条采集变更、收尾那一行，同一次动作。
        report = _sync_all(jobs.run_batch(run_id))
        run_rows = report.created + report.changed + report.missing
        run_status, run_error = "ok", None
        log.info("ledger_sync_done by=%s fired_by=%s source_count=%d created=%d changed=%d "
                 "missing=%d ledger_rows=%d failed=%s",
                 actor, fired_by, len(report.hosts), report.created, report.changed,
                 report.missing, report.ledger_rows,
                 [h.host_name for h in report.hosts if not h.ok] or "无")
        return report
    except jobs.Busy:
        # 定时这一轮撞上手动那一次：一个 PVE 请求都没发，记 `skipped` 不记 `failed`。
        # 只有排程那一侧补流水——页面上那一句 409 当场就看得见。
        if fired_by == "schedule":
            jobs.note_skip(jobs.JOB_SYNC, fired_by, actor, "手动那一次正在跑，定时这一轮没有发请求")
        raise HTTPException(status_code=409,
                            detail="已有一次同步正在执行（可能是定时那一次），请等它结束")
    except HTTPException as exc:
        run_error = str(exc.detail)
        raise
    except Exception as exc:  # noqa: BLE001 - 留痕要把任何一档挂法记下来
        run_error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if run_id is not None:
            jobs.finish_run(run_id, jobs.JOB_SYNC, run_status,
                            rows_written=run_rows, error=run_error)
        if guard is not None:
            guard.release()
        _sync_lock.release()


def _sync_all(batch: str) -> SyncReport:
    """逐个数据源拉清单并入台账。锁与留痕由调用方 `run_sync` 管，这里只管这一批数据。

    `batch` 是这一轮的批次号（`jobs.run_batch(run_id)`）：几十个数据源、上百条变更同属一轮，
    用同一把号才在页面上数得出「这一轮改了什么」。
    """
    started = datetime.now()
    results: list[HostSyncOut] = []
    hosts = _hosts_to_sync()
    if not hosts:
        raise HTTPException(status_code=409, detail="没有可用的数据源，请先在「主机接入」添加并启用")
    for host in hosts:
        source = {"id": host["id"], "name": host["name"], "api_addr": host["api_addr"],
                  "pve_version": None}
        try:
            password = secrets_box.decrypt_password(host["password_enc"])
        except HTTPException as e:
            results.append(HostSyncOut(host_id=host["id"], host_name=host["name"],
                                       ok=False, error=str(e.detail)))
            continue
        try:
            with session() as conn, conn.cursor() as cur:
                cur.execute("SELECT NOW(6) AS started")
                source["fetched_after"] = cur.fetchone()["started"]
            inventory = pveclient.fetch_inventory(
                host["api_addr"], host["port"], host["realm"], host["account"], password)
        except pveclient.PveError as e:
            with session() as conn:
                with conn.cursor() as cur:
                    _mark_host_failed(cur, host["id"], str(e))
            results.append(HostSyncOut(host_id=host["id"], host_name=host["name"],
                                       ok=False, error=str(e)))
            continue
        source["pve_version"] = inventory.version
        with session() as conn:
            with conn.cursor() as cur:
                try:
                    results.append(_sync_one_host(cur, source, inventory, batch))
                except pveclient.PveError as e:
                    conn.rollback()
                    _mark_host_failed(cur, host["id"], str(e))
                    results.append(HostSyncOut(host_id=host["id"], host_name=host["name"],
                                               ok=False, error=str(e)))
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM vms")
            total = cur.fetchone()["c"]
    return SyncReport(
        at=started.strftime("%Y-%m-%d %H:%M:%S"),
        hosts=results,
        created=sum(r.created for r in results),
        changed=sum(r.changed for r in results),
        missing=sum(r.missing for r in results),
        ledger_rows=total,
    )
