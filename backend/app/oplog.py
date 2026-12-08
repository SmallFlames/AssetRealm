"""
审计日志的写侧：**全站只有这一处往 `vm_change_logs` 插行**。

原来有四条各自写 SQL 的 `INSERT`（`ledger` 两条、`credentials` 一条、`jobs` 一条），字段口径
靠注释维持。新增「谁对什么东西干了什么」这三维之后，四份 INSERT 会变成三十份，每份都要重新
记一遍"快照六栏不能漏、role 要写进 detail、密码明文不许落库"——那正是要避免的那类腐化。
所以这里收口成一只 `insert()`，四旧新二十九处留痕全部走它。

**只插不改**：这张表的纪律是仅插入（`sql/01_schema.sql` 表注释里写着），修一行的入口不存在。

留痕有两条下落，分开是因为"写不上该怎么办"不一样：
  · `insert()`——调用方握着与业务写入同一个 `cur`，留痕与那次改动同事务。这里不吞异常：
    台账那些行写不下就该整次回滚，不能出现"改成了、审计里没有"。
  · `write()`——旁路留痕（登录、下载模板、页面访问）。那一路没有业务事务可搭，结果已经
    发给用户了，留痕这一步再失败不许把这次动作退回、也不许让接口 500，所以自己开连接、
    吞异常并记进日志。与 `main._touch_login` 同一口径。

三栏身份的含义（列本身见迁移 0047）：
  · `object_type` + `object_ref` + `object_label` 说"对谁"。虚拟机那些行**不填 ref/label**：
    它的身份已经在快照六栏里（数据源/节点/VMID/名称/IP），再抄一份就是第二份真值，
    机器改名之后同一台机器在库里会有两个名字。其余对象今天没有快照列，就记这一对。
  · `action` 是有限档位（`ACTION_LABEL`），中文只写这一处，读侧 `audit.py` 取同一张表。
  · `batch_no` 把"一次操作改了好几栏"串回一件事：台账一次提交改七栏是七行留痕，
    页面上要能读成一次。**同一只 `current_user` 出来的请求天然共用一个批次号**（它就挂在
    `user["batch"]` 上，一次请求只造一个），非 HTTP 那条路（排程进程、同步整轮）自己现造一个传进来。

`old_value` / `new_value` 里**永远不许出现口令、密文、SMTP 凭据的明文**。这不是本节操：
`credentials` 与 `mail` 从今天第一天起就只写「已登记 / 已更新」这类结论，这一条沿用到所有新写入点。
"""
from __future__ import annotations

import json
from uuid import uuid4

from .auth import ROLE_LABEL
from .db import session
from .logger import get_logger

log = get_logger("oplog")

# 关联对象类型。键进库、值只给人看，读侧 `audit.TARGET_LABEL` 与本表逐字一致（它 import 这里，
# 不抄第二份）。`vm` / `job` / `platform` 三档是第九十二轮页面上已有的那三档，键名与中文都没改。
# `page` 是第九十四轮随「访问记录」那一路一起加的：那一行的对象就是菜单上的那一页，
# 不是某台机器、也不是某个账号——挂到 `platform` 上就和「谁打开了哪一页」这句话无关了。
OBJECT_LABEL = {
    "vm": "虚拟机",
    "user": "用户账号",
    "team": "团队",
    # 第一百一十一轮：项目清单这一路的留痕。中文与库里的 ENUM 档位同名，读侧的筛选下拉直接跟着长
    "project": "项目",
    "pve_host": "数据源",
    "segment": "网段",
    "setting": "系统设置",
    "job": "平台任务",
    "platform": "平台级事件",
    "page": "页面",
}

# 动作档位。有限集合所以不给自由文本（页面那一栏是下拉，不是输入框）。
# 任务那两行用 `trigger`/`finish`：它们说的是"平台自己动了一次"，不是谁改了配置。
# 这张表**只列今天真有写入者的那一手数**——回收那三下（标记/续期/处置）走的是台账那条
# `manual_edit` 路子，不另开一行平台操作，所以这里不给它们留空档位。
# 最后那七档是第九十四轮补的：`login`…`session_expired` 那一组是登录会话，`view` 是页面访问，
# `download`/`validate` 是导入模板那两下，`mark_read` 是把一条到期提醒按掉。
ACTION_LABEL = {
    "create": "新建", "update": "修改", "delete": "删除",
    "enable": "启用", "disable": "停用",
    "add_member": "添加成员", "remove_member": "移出成员",
    "reset_password": "重置口令",
    "register": "登记", "replace": "替换", "copy": "复制", "clear": "清除",
    "import": "批量导入", "export": "导出",
    "test": "连通测试", "send": "投递",
    "trigger": "触发", "finish": "结束",
    "collect": "采集",
    "login": "登录", "logout": "登出", "session_expired": "会话过期",
    "view": "访问", "download": "下载", "validate": "预检", "mark_read": "标记已读",
}

# 各栏列宽。`field` 与 `old/new_value` 比的是库里那一列，超了 pymysql 直接报错，
# 所以这里先按列宽截断：留痕宁可少几个字，也不许把业务那次写入一起带崩。
FIELD_MAX, REF_MAX, LABEL_MAX, OPERATOR_MAX, IP_MAX = 64, 64, 255, 64, 45

# 库里那一行没有值时的说法（与回收清单期限栏同一措辞，页面不再自写第二份）。
UNSET = "未配置"


def new_batch() -> str:
    """造一把留痕批次号：32 位十六进制，正好是 `vm_change_logs.batch_no` 那一只 CHAR(32)。

    它是**请求级**的概念（一次请求写下的几条留痕是同一次操作），所以原来造它的地方与
    `current_user` 挨着。第九十四轮搬到写侧这一处：`deps` 现在要用这只模块（令牌过期那一行
    从这里出去），两个模块都在顶层 import 对方就成环了——批次号本来就是这张表的栏位，
    它的构造跟着表走更顺。`deps.current_user` 每请求取一只挂到 `user["batch"]` 上。
    """
    return uuid4().hex


def value_text(v) -> str:
    """把新旧值写成留痕里的那一句：整数就是数字，开关就是「开/关」，读不出就是「未配置」。

    各写入点自己拼这三种措辞会拼出四五种样子（`None`、`空`、`-`、`false`），审计时间线里
    同一个意思有几种写法，人就不能一眼扫过去。所以只在这里写一次。
    """
    if v is None or v == "":
        return UNSET
    if isinstance(v, bool):
        return "开" if v else "关"
    return str(v)


# 凭证那一栏（登录口令 / Root 密码 / SMTP 发件凭证）新旧值的说法：库里那一列有没有值、换过没有。
# **明文与密文都不进审计**——时间线要说的是"这个人的凭证在几点被换过"，不是换成了什么。
CRED_SET = "已登记"
CRED_CHANGED = "已更新"

# 库里存 1/0 的那一栏写给人看的两个字。账号、团队、网段、数据源四条路共用这一份，
# 否则同一次"停用"在时间线上会出现「停用 / 已停用 / 关」三种样子。
STATUS_TEXT = {1: "启用", 0: "停用"}

# 登录会话那一行的第二层（写进 `new_value`）。**结果不在这里**——那一栏读的是
# `detail.result`（`result_detail` 那把键），这四句只说"这一下是怎么回事"。
# 为什么四句要在这处写死而不是各路由现拼：时间线上「登录」那一档只有这一种说法，
# 拼在两处就会拼出两种样子（第九十三轮那句「已登记 / 已更新」同一条理由）。
LOGIN_OK = "口令校验通过"
LOGIN_BAD = "账号或密码错误"
LOGOUT = "本人退出登录"
SESSION_EXPIRED = "令牌已过有效期"


def result_detail(ok: bool, **extra) -> dict:
    """凡是"这一次成没成"那一路的留痕：往 `detail` 里放一把机读的 `result`。

    连通测试、测试发信、登录口令校验、导入预检都用它。为什么不在读侧猜 `new_value` 那几个字：
    那一栏写的是「连接成功」这句给人看的话，文案哪天改一个字，结果列就跟着翻脸——
    判据不许长在文案上。`detail->>'$.result'` 与任务那两行的 `fired_by` 是同一把机制。
    """
    return {"result": "ok" if ok else "failed", **extra}


def log_export(cur, *, user: dict, what: str, rows: int, detail: dict | None = None) -> None:
    """导出这一动作的留痕——两只导出接口共用一句，措辞不在各页写第二份。

    留的是**结论**（导出了什么、多少条），不是内容本身：那份文件已经离开平台了，再往审计表
    里抄一遍等于同一份数据存两处，还顺带把审计表撑大。
    """
    insert(cur, event_type="platform_op", object_type="platform", action="export",
           field="导出数据", new=f"{what}（{rows} 条）", user=user, label=what, detail=detail)


# 快照六栏 + 新增六栏。列名顺序与 `sql/01_schema.sql` 里那张表一致，读起来对得上。
_COLUMNS = (
    "vm_id", "vm_snapshot_name", "vm_snapshot_source_host_id", "vm_snapshot_node",
    "vm_snapshot_vmid", "vm_snapshot_ip", "event_type", "object_type", "object_ref",
    "object_label", "action", "field", "old_value", "new_value", "operator",
    "operator_ip", "detail", "batch_no", "occurred_at",
)

# 占位符比列数少一个：末栏 `occurred_at` 由库里的 `NOW()` 落，不占调用方那份参数位。
_SQL = (f"INSERT INTO vm_change_logs ({', '.join(_COLUMNS)}) "
        f"VALUES ({', '.join(['%s'] * (len(_COLUMNS) - 1))}, NOW())")


def vm_snapshot(*, vm_id: int | None, name: str | None, node: str | None,
                vmid: int | None, source_host_id: int | None = None,
                ip: str | None = None) -> dict:
    """把"这台机器此刻是什么样"归成一只字典，`insert()` 认的就是这一只形状。

    参数全是关键字且必填（`ip` 除外，它可以是"当时就没登记地址"），因为漏一栏就等于
    审计里少了「这台机器钉在哪个集群」这一维——第七十五轮那次聚合打脸就是这么来的。
    """
    return {"id": vm_id, "name": name, "node": node, "vmid": vmid,
            "source_host_id": source_host_id, "ip": ip}


def vm_of(row: dict) -> dict:
    """从一条台账行现成取出快照六栏。

    写留痕的那些地方本来就已经握着这一行（`_SELECT_VMS` 的整行、`_vm_brief` 的精简行、
    `_COMPLETENESS_COLS` 那几栏），这六栏的名字在库里与代码里都一致，所以不再逐个参数抄一遍。
    `id` 必须在，其余五栏缺了就当"当时没登记"留空。
    """
    return vm_snapshot(vm_id=row["id"], name=row.get("name"), node=row.get("node"),
                       vmid=row.get("vmid"), source_host_id=row.get("source_host_id"),
                       ip=row.get("ip"))


def _text(value, cap: int, column: str) -> str | None:
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    return text[:cap] if len(text) > cap else text


def insert(cur, *, event_type: str, object_type: str, action: str, field: str,
           old=None, new=None, user: dict | None = None, operator: str | None = None,
           ip: str | None = None,
           vm: dict | None = None, ref=None, label: str | None = None,
           batch: str | None = None, detail: dict | None = None) -> None:
    """写一条留痕。调用方必须已经握着与业务写入同一个 `cur`（同事务）。

    `user` 是 `deps.current_user` 那本字典——操作者、角色、来源 IP、批次号全从它取，
    所以路由里不要把这四个数各传一遍。`operator` 给没有登录态的那两条路用
    （`asset-sync`、排程进程），那时 `user` 传 None、批次号显式传进来。
    `ip` 同理，但那是**第九十四轮才有的第三类**：登录失败与令牌过期这两行没有 `user` 那本
    字典可取，而来源 IP 恰恰是它们最该记下的那一栏，所以由调用方从请求里现取传进来。
    """
    if object_type not in OBJECT_LABEL:
        raise ValueError(f"未知的关联对象类型：{object_type}")
    if action not in ACTION_LABEL:
        raise ValueError(f"未知的操作动作：{action}")
    actor = operator or (user or {}).get("username")
    if not actor:
        raise ValueError("留痕必须有操作者：要么传 user，要么传 operator")

    extra = dict(detail or {})
    role = (user or {}).get("role")
    if role and "role" not in extra:
        extra["role"] = ROLE_LABEL.get(role, role)

    cur.execute(_SQL, (
        vm["id"] if vm else None,
        _text(vm["name"], 128, "vm_snapshot_name") if vm else None,
        vm["source_host_id"] if vm else None,
        _text(vm["node"], 64, "vm_snapshot_node") if vm else None,
        vm["vmid"] if vm else None,
        _text(vm["ip"], 45, "vm_snapshot_ip") if vm else None,
        event_type, object_type,
        _text(ref, REF_MAX, "object_ref"),
        _text(label, LABEL_MAX, "object_label"),
        action,
        _text(field, FIELD_MAX, "field"),
        _text(old, 65535, "old_value"),
        _text(new, 65535, "new_value"),
        _text(actor, OPERATOR_MAX, "operator"),
        _text(ip or (user or {}).get("ip"), IP_MAX, "operator_ip"),
        json.dumps(extra, ensure_ascii=False) if extra else None,
        batch or (user or {}).get("batch") or new_batch(),
    ))


def write(**kwargs) -> None:
    """旁路留痕：自己开一事务，写不上只记日志、不改这次动作的结论。

    参数与 `insert()` 完全一致（少一个 `cur`）。用在"没有业务事务可搭"的那几路：登录已经
    放行了、模板已经发出去了、页面已经打开了——那一刻结果属于用户，留痕这一步再炸也不该
    把 HTTP 变成 500，更不该把已经成功的登录退回去。代价说清楚：这几路的留痕可能与事实少一条，
    所以只用于"少了这一行，审计页仍然说得出别的"的动作；台账那种"改了就必须有记号"的一律走 `insert()`。
    """
    try:
        with session() as conn:
            with conn.cursor() as cur:
                insert(cur, **kwargs)
    except Exception:  # noqa: BLE001 - 旁路留痕失败不许影响已经发给用户的结果
        log.exception("oplog_sideband_write_failed event_type=%s action=%s",
                      kwargs.get("event_type"), kwargs.get("action"))


# 令牌过期那一行的静默窗口（秒）。一个人挂着旧令牌每个请求都撞 401 是常态——前端不做
# 单飞刷新就会一次点出五只接口五行"会话过期"，把真事件淹了。同一账号 60 秒记一次，
# 说的是"这段时间里这个人的会话确实不在了"，一句就够。
EXPIRED_QUIET_SECONDS = 60

_QUIET_SQL = ("SELECT 1 FROM vm_change_logs "
              "WHERE event_type = 'auth_event' AND action = 'session_expired' "
              "AND operator = %s AND occurred_at >= NOW() - INTERVAL %s SECOND LIMIT 1")


def note_expired_session(account: str, ip: str | None) -> None:
    """谁拿着过期的令牌来敲门：记一行，同一个人 60 秒内只记一次。

    调用方是 `deps.current_user`——只有 `auth.token_state` 认成 `expired` 的那一路才走到这里，
    伪造与乱码（`invalid`）一行都不写：那种请求连"是谁"都不可信，写下去就是一行没有操作者的账。

    这一句自己不抛异常（`write()` 那一路），查询那一句也包在里面：留痕读不到最多是这一行少了，
    401 该发还是得发。
    """
    try:
        with session() as conn:
            with conn.cursor() as cur:
                cur.execute(_QUIET_SQL, (account, EXPIRED_QUIET_SECONDS))
                if cur.fetchone():
                    return
    except Exception:  # noqa: BLE001 - 静默窗口判不出来就当没写过，不拦 401
        log.exception("session_expired_dedup_check_failed account=%s", account)
    write(event_type="auth_event", object_type="user", action="session_expired",
          field="会话", new=SESSION_EXPIRED, operator=account, ip=ip,
          detail=result_detail(False))
