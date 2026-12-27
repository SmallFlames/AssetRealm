"""
存活检测：拿台账里登记的 Root 口令去 VM 上做一次 SSH 认证，把结论落成一处判据。

用户定的四条口径（第七十九轮，2026-11-03），原话为准：
  - **VM 总数** = 台账里登记的所有的虚拟机。
  - 第二张卡不用 PVE 的电源，改用**能登录**——「用我们在用的机器中登记的密码去探测，验证 ssh 登录」，
    一次验两件事：口令对不对、系统跑没跑起来。PVE 报 running 只证明虚拟机开着，guest OS 坏了照报。
  - **离线/失联** = 台账有登记、电源是 running、SSH 探测失败。按失败原因摊档（他批的②，
    第八十一轮又拆出第三档）：凭据失效（服务器明确摇头，多半是机主改了密码）、
    连通异常（连不上）、认证超时（口令发出去了但没回音）、密钥变更（没发口令就断了）。
  - 第四张卡叫**未登记口令**（他①的改名）：没有凭据、探测无从谈起的那些。

判据只有这一处（`liveness_of`）。台账那一列、回收清单那一栏、这一页的表格与卡片都调它——
三份各算各的，早晚会有一天互相打脸，这是全站反复守住的同一条件据（`recycle._count_sql`、
`audit._VM_KEY_SQL` 都是这个写法）。

探测有两条来路（第八十五轮起）：人在页面上点，或排程进程按 `system_settings` 里那个
`liveness.probe_interval_sec` 到点自己发（`app/scheduler.py`）。两条走的是同一只 `_probe_round`：
范围、超时、并发、留痕、单飞，一处判据。到点自己发的那一轮对真实 VM 动的是**认证**，
对方机器上会留 auth 日志与 last login——零操作不等于零痕迹，所以这一档只在排程进程跑着的时候
才会发生（进程起不起由运维决定，代码不替他启动）。超时那一档读的是 `jobs.probe_timeout_sec`，
就是系统设置页上那个数。

一轮探测写两处：
  - `vm_credentials` 的 `pwd_check` 与 `pwd_checked_at`（结论 + 结论的时间；`updated_at` 不碰，
    那是整行的改动时间，改密码也会碰它，当不成探测时间）
  - `liveness_checks` 每轮一行（表注释本就写着"存活探测历史，只插不改"），`signals` 里带
    失败原因、当时的 PVE 电源、上一版结论与是否基线
`unchecked → 任何值` 算**建立基线**，不算健康状态变化：库里 23 行全是 unchecked，第一轮要是
按"值变了就出问题"报，等于把"从来没探过"说成"这 23 台都出事了"。只有已有结论再翻脸
（`ok ⇄ wrong/conn_fail`）才是他说的那句"健康状态出了问题"。
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import jobs, probe, secrets_box
from .db import session
from .deps import current_user, editor_user
from .logger import get_logger

log = get_logger("liveness")

router = APIRouter(tags=["存活检测"])

WORKERS = 8    # 超时抬到 10 秒后：串行 23 台 × 10s 会顶穿 nginx 那条 60s 反代超时，8 并发最坏约 30s

# 同一轮不许有两个发包的人。第八十二轮之前这条通道压根没有锁（只有扫描那侧有），
# 两个人同时点、或者定时与手点撞上，同一台机器就会被两条连接同时认证，
# 历史里留下两条互相矛盾的结论。锁与扫描共用 `jobs` 那张登记表，判据只在一处。
_flight = jobs.slot(jobs.JOB_LIVENESS)

ROW_LIMIT = 500
DEFAULT_HISTORY_LIMIT = 200

# ---- 判据：唯一出处 -----------------------------------------------------------------

LIVENESS_LABEL = {
    "login_ok": "探测正常",
    "auth_failed": "凭据失效",
    "unreachable": "连通异常",
    "key_changed": "密钥变更",
    # 口令发出去了、服务器在预算内没回话：既没说对也没说错，不能算在"凭据失效"里
    "auth_timeout": "认证超时",
    "powered_off": "已关机",
    "unprobed": "未探测",
    "unregistered": "未登记口令",
    # 回收清单里的历史行：台账行已经注销，这一行没有对应的机器，判不出存活。
    # 只有那张页签用得上——台账与这一页的每一行都实打实是台账里的机器。
    "no_ledger": "已注销",
}

# 已回收档：只在台账那一列出现，见 `liveness_of`。划杠不是缺数据，是"这台已经不在监控范围"。
RECYCLED_KEY = "recycled"
RECYCLED_LABEL = "—"

# 还在监控范围里的台账行：既没回收，也没被同号的另一台机器取代。
# 被取代的行留着旧机器的 IP 与口令，而那个 IP 此刻多半属于新机器——拿旧口令去认证等于认错人。
_ACTIVE = "v.asset_status <> 'recycled' AND v.superseded_at IS NULL"

# 卡片分组（页面对齐用，写在这里当口径的注释）：
#   探测正常 = login_ok；离线/失联 = auth_failed + unreachable + key_changed + auth_timeout；
#   未登记口令 = unregistered；已关机与未探测挂在「可探测面」下，不单占一张卡。
# 四组互斥且覆盖全台账，所以四张卡加起来等于总数。

# 「失联」到底算哪几档。这一组以前只在这只文件的 `offline` 计数里出现过一次，
# 通知中心要按同一组挑出该提醒的机器，所以把它提成一处名字——两边数出来必须是同一个集合，
# 不能让页面那张卡说 11 台失联、收件箱里躺着 12 条告警。
# `powered_off` 不在里面：关机是登记过的状态，不是要人半夜起来看的事。
OFFLINE_KEYS = ("auth_failed", "unreachable", "key_changed", "auth_timeout")


def _conn_fail_key(reason: str | None) -> str:
    """`pwd_check='conn_fail'` 背后的三件不同的事，靠最近一行的成因分开。

    认不出成因就停在「连通异常」——认证超时与密钥变更都必须由 `reason` 实打实说出来，
    查不到就不猜（现场那台 198.51.101.34 就是这样：22 端口无响应、指纹都没拿到）。
    """
    if reason == probe.R_HOST_KEY_CHANGED:
        return "key_changed"
    if reason == probe.R_AUTH_TIMEOUT:
        return "auth_timeout"
    return "unreachable"


def liveness_of(pwd_check: str | None, power_state: str | None,
                has_credential: bool, reason: str | None = None,
                asset_status: str | None = None) -> str:
    """一台机器此刻的存活结论。台账、回收清单、这一页都走这一只函数。

    顺序是有意的：**先认"压根探不了"**，再认"关着"，最后才轮到探测结论——
    没有凭据的机器连门都摸不到，给它任何存活结论都是编造。

    `reason` 是最近一行 `liveness_checks.signals` 里的那个成因，只有它能把"连通异常"再分出
    "密钥变更"与"认证超时"两档；调用方查不到就留空，结论停在"连通异常"，不猜。

    `asset_status` 只有台账那一列传：已回收的机器探测早已停止，库里留着的是停止前的最后一次
    结论，照着显示就是一条永远不会再更新的过期读数，所以在最前面单独认成 `recycled`。
    不进 `LIVENESS_LABEL`：那张表同时是存活检测页四张卡的计数范围，已回收的机器不在那一页里。
    """
    if asset_status == RECYCLED_KEY:
        return RECYCLED_KEY
    if not has_credential:
        return "unregistered"
    if (power_state or "running") != "running":
        return "powered_off"
    if pwd_check == probe.OK:
        return "login_ok"
    if pwd_check == probe.WRONG:
        return "auth_failed"
    if pwd_check == probe.CONN_FAIL:
        return _conn_fail_key(reason)
    return "unprobed"          # unchecked，或这一栏为空——没探过就是没探过


# ---- 数据                                                                          ----

# 「这台机器最近一次探测的成因」——每台取 `liveness_checks` 里最新那一行的 `signals.reason`。
# 台账那一列与这一页读的是**这同一条表达式**（`ledger._SELECT_VMS` 直接引它），
# 不是两处各写一遍：同一个 conn_fail 背后是完全不同的两件事，分开档必须有唯一出处。
#
# **为什么写成两层 MAX，而不是 `ORDER BY checked_at DESC, id DESC LIMIT 1`**：后者语义一样，
# 但 InnoDB 的二级索引 `(checked_at)` 物理上就是 `(checked_at, id)`，那条 ORDER BY 恰好被它
# 整段满足，优化器于是挑了 `idx_live_time` 做全局倒扫——LIMIT 1 让它以为"往后找到一条就停"，
# 可现场每台机器约 240 行流水、最新的往往在很后面，138 台就是 1.3 秒（实测 1347ms）。
# 换成先 `MAX(checked_at)` 再按 `id` 决胜，两步都只能按 vm_id 定位，走的就是 `idx_live_vm_time`，
# 实测 52ms，且逐台比对 reason 与原写法完全一致。这是**计划问题不是索引缺失**：
# `(vm_id, checked_at)` 一直在那儿，是原写法把它绕过了。
REASON_SQL = (
    "(SELECT JSON_UNQUOTE(JSON_EXTRACT(l.signals, '$.reason')) "
    " FROM liveness_checks l WHERE l.vm_id = v.id "
    " AND l.checked_at = (SELECT MAX(x.checked_at) FROM liveness_checks x WHERE x.vm_id = v.id) "
    " ORDER BY l.id DESC LIMIT 1)")

# 台账里的机器 + 它的凭据状态。password_enc 不参与：这页只读结论，明文只在探测那一步才解。
# `owner_user_id` / `source_host_id` 这两栏这一页自己不画（负责人列与数据源列在台账页），
# 通知中心读同一只查询要它们：告警该发给谁，以及留痕要钉住"当时是哪台机器"的快照六栏。
# 多两栏对 `/liveness` 的响应一个字都不影响——`_row_out` 认的是列名，不是列数。
_SELECT = (
    "SELECT v.id, v.vmid, v.node, v.name, v.power_state, v.ip, v.asset_status, "
    "v.owner_user_id, v.source_host_id, "
    "h.name AS source_host, "
    "(c.id IS NOT NULL AND c.password_enc IS NOT NULL) AS has_pwd, "
    "c.pwd_check, c.pwd_checked_at, c.host_key_fp, c.root_user, "
    f"{REASON_SQL} AS probe_reason "
    "FROM vms v "
    "LEFT JOIN pve_hosts h ON h.id = v.source_host_id "
    "LEFT JOIN vm_credentials c ON c.vm_id = v.id "
)


class VmLiveness(BaseModel):
    id: int
    vmid: int
    node: str
    name: str | None
    source_host: str | None
    ip: str | None
    power_state: str
    liveness: str
    liveness_label: str
    reason: str | None = None
    pwd_checked_at: str | None


class Kpi(BaseModel):
    total: int
    login_ok: int
    offline: int
    unregistered: int
    # 离线/失联那一档按失败原因拆开（他批的② + 第八十一轮的认证超时），页面摊成一行小字
    auth_failed: int
    unreachable: int
    key_changed: int
    auth_timeout: int

    # 总数这一张的副标题靠它对齐：探测正常 + 失联 + 已关机 + 未探测 + 未登记 = 总数
    powered_off: int
    unprobed: int
    provable: int


class LivenessOut(BaseModel):
    kpi: Kpi
    rows: list[VmLiveness]
    checked_at: str | None        # 最近一次真跑过认证的时刻（PVE 电源快照不算）
    synced_at: str | None         # 台账最近一次同步：电源那一维的新鲜度由它说
    probed_at: str | None         # 本轮刚探完才有，页面据此说"刚才这轮"


class ProbeReq(BaseModel):
    vm_id: int | None = None      # 只探这一台；不给就是整批（可探测面全探一遍）


class ProbeRow(BaseModel):
    id: int
    name: str | None
    ip: str | None
    status: str
    reason: str
    message: str | None
    liveness: str
    liveness_label: str
    skipped: str | None = None    # 不连的那些给一句原因（已关机 / 无地址）


class ProbeOut(BaseModel):
    probed: int
    ok: int
    failed: int
    skipped: int
    rows: list[ProbeRow]
    elapsed_ms: int


class HistoryRow(BaseModel):
    id: int
    vm_id: int
    vm_name: str | None
    node: str | None
    vmid: int
    ip: str | None
    status: str
    reason: str | None
    message: str | None
    pve_power: str | None
    prev_check: str | None
    baseline: bool
    elapsed_ms: int | None
    checked_at: str | None


class HistoryOut(BaseModel):
    rows: list[HistoryRow]
    total: int


def _fmt(dt) -> str | None:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else None


def _fmt_s(dt) -> str | None:
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None


def _read_all(conn, where: str | None = None) -> list[dict]:
    """台账里每一台机器 + 它的凭据结论。`where` 是调用方自己的条件（不带 WHERE 关键字）。
    通知中心要的是同一份行加两段判据（还看得见、没回收），别再抄一遍 `_SELECT`。"""
    with conn.cursor() as cur:
        cur.execute(_SELECT + (f"WHERE {where} " if where else "")
                    + "ORDER BY v.name, v.node, v.vmid")
        return cur.fetchall()


def _row_out(r: dict) -> VmLiveness:
    key = liveness_of(r["pwd_check"], r["power_state"], bool(r["has_pwd"]),
                      r["probe_reason"])
    return VmLiveness(
        id=r["id"], vmid=r["vmid"], node=r["node"], name=r["name"],
        source_host=r["source_host"], ip=r["ip"] or None,
        power_state=r["power_state"], liveness=key,
        liveness_label=LIVENESS_LABEL[key],
        reason=r["probe_reason"] if key in ("key_changed", "auth_timeout") else None,
        pwd_checked_at=_fmt(r["pwd_checked_at"]),
    )


def _kpi(rows: list[dict]) -> Kpi:
    keys = [_row_out(r).liveness for r in rows]
    n = {k: keys.count(k) for k in LIVENESS_LABEL}
    return Kpi(
        total=len(rows),
        login_ok=n["login_ok"],
        offline=sum(n[k] for k in OFFLINE_KEYS),
        unregistered=n["unregistered"],
        auth_failed=n["auth_failed"],
        unreachable=n["unreachable"],
        key_changed=n["key_changed"],
        auth_timeout=n["auth_timeout"],
        powered_off=n["powered_off"],
        unprobed=n["unprobed"],
        provable=sum(1 for r in rows if r["has_pwd"]),
    )


@router.get("/liveness", response_model=LivenessOut)
def read_liveness(user: dict = Depends(current_user)):
    """四张卡的数与逐台结论，全部读 `vm_credentials.pwd_check` 那一处，不另算一份。

    表格里只列**有凭据的机器**——剩下那些压根没得探，101 行「未登记口令」铺在这儿只是噪声
    （它的人数在第四张卡上，一个字都不少）。PVE 电源是同步快照、探测结论是现读，
    两者新鲜度不同，所以 `synced_at` 与 `checked_at` 各给各的，不混成一个时间。
    """
    with session() as conn:
        rows = _read_all(conn, _ACTIVE)
        with conn.cursor() as cur:
            cur.execute("SELECT MAX(c.pwd_checked_at) AS at FROM vm_credentials c JOIN vms v ON v.id=c.vm_id WHERE " + _ACTIVE)
            checked_at = cur.fetchone()["at"]
            cur.execute("SELECT MAX(last_seen_sync_at) AS at FROM vms")
            synced_at = cur.fetchone()["at"]
    return LivenessOut(
        kpi=_kpi(rows),
        rows=[_row_out(r) for r in rows if r["has_pwd"]],
        checked_at=_fmt_s(checked_at), synced_at=_fmt_s(synced_at), probed_at=None,
    )


def _targets(cur, vm_id: int | None) -> list[dict]:
    """这一轮要看谁：有登记口令 + 台账里有地址。电源在这里不过滤——关着的也要留一行痕。

    调用方按 `power_state` 分两拨：running 的送去认证，其余一条连接都不发、直接落
    `powered_off`（连了必然失败，那条失败还会被读成"出问题了"）。没有地址的压根进不来，
    也不给它编一个结论。手动登记的机器没有数据源，`power_state` 是人填的，照同一判据走。
    """
    sql = ("SELECT v.id, v.name, v.node, v.vmid, v.ip, v.power_state, v.asset_status, "
           "c.root_user, c.password_enc, c.host_key_fp, c.pwd_check "
           "FROM vm_credentials c JOIN vms v ON v.id = c.vm_id "
           "WHERE c.password_enc IS NOT NULL AND v.ip IS NOT NULL AND v.ip <> '' "
           "AND " + _ACTIVE)
    args: tuple = ()
    if vm_id is not None:
        sql += " AND v.id = %s"
        args = (vm_id,)
    cur.execute(sql + " ORDER BY v.name, v.node, v.vmid", args)
    return cur.fetchall()


def _probe_targets(targets: list[dict], timeout: float) -> tuple[list[probe.ProbeOutcome], int]:
    """并发跑认证。口令在解出来的那一刻只存在于这一个调用栈里，返回前就丢。

    `timeout` 由调用方从 `system_settings` 里那一档取（`jobs.probe_timeout_sec`）——系统设置页
    上可编辑的那个秒数必须就是实际发出去的那个，所以这里不自己定一个。
    """
    outcomes: dict[int, probe.ProbeOutcome] = {}
    started = time.monotonic()

    def work(row: dict) -> tuple[int, probe.ProbeOutcome]:
        plain = secrets_box.decrypt_password(row["password_enc"])
        try:
            return row["id"], probe.probe_one(row["ip"], row["root_user"] or "root", plain,
                                              expected_fp=row["host_key_fp"], timeout=timeout)
        finally:
            plain = None    # 就地断开引用，不等垃圾回收

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for vm_id, outcome in pool.map(work, targets):
            outcomes[vm_id] = outcome
    return [outcomes[r["id"]] for r in targets], int((time.monotonic() - started) * 1000)


def _record(cur, row: dict, outcome: probe.ProbeOutcome | None, *, skipped: str | None) -> str:
    """一处落库：结论进 vm_credentials，每一轮都进 liveness_checks 留一行痕。

    `skipped` 那一支不碰 `pwd_check` 与 `pwd_checked_at`——没做过认证就没有认证结论，
    上一版的口令结论照原样留着，只是这一轮它关着。
    """
    prev = row["pwd_check"] or "unchecked"
    baseline = prev == "unchecked"
    if outcome is not None:
        cur.execute(
            "UPDATE vm_credentials SET pwd_check = %s, pwd_checked_at = NOW(), "
            "host_key_fp = COALESCE(host_key_fp, %s) WHERE vm_id = %s",
            (outcome.status, outcome.host_key_fp, row["id"]))
        status = ("up" if outcome.status == probe.OK else "unreachable")
        signals = {"reason": outcome.reason, "pve_power": row["power_state"],
                   "prev_check": prev, "baseline": baseline,
                   "elapsed_ms": outcome.elapsed_ms, "message": outcome.message}
    else:
        status = "powered_off"
        signals = {"reason": "pve_stopped", "pve_power": row["power_state"],
                   "prev_check": prev, "baseline": baseline, "note": skipped}
    cur.execute("INSERT INTO liveness_checks (vm_id, status, signals, checked_at) "
                "VALUES (%s, %s, CAST(%s AS JSON), NOW())",
                (row["id"], status, json.dumps(signals, ensure_ascii=False)))
    return status


def _probe_round(req: ProbeReq, user: dict, fired_by: str) -> ProbeOut:
    """点一下才探。范围、超时、并发都在这一只函数里，页面不给参数口子。

    这条通道对用户的真实虚拟机动的是**认证**，不下任何命令、不开任何 channel（`app/probe.py`
    的第一段就钉着这条）。一次登录会在对方机器上留下 auth 日志与 last login 记录——
    零操作不等于零痕迹，这一点已在讨论时向他交代并获批。**定时那一轮同样会留下这些痕迹**，
    所以它只在排程进程跑着的时候才发生：进程起不起由运维决定，代码不替他启动，
    周期就是系统设置页上那个数（`liveness.probe_interval_sec`）。

    单飞与留痕的写法和 `_scan_round` 一致：本进程一把 `slot()` 锁，跨进程一道 `GET_LOCK`，
    一轮一行流水。这一只函数在第八十三轮之前**没有任何锁**——两个人同时点，或者定时与手点撞上，
    就会出现同一台机器两条并发的 SSH 认证、两条互相矛盾的历史记录。

    `fired_by` 只进留痕，不进判据：两条来路扫哪些机器、用哪个超时、怎么写历史，全在同一处。
    """
    if not _flight.acquire(blocking=False):
        raise HTTPException(status_code=409,
                            detail="已有一轮存活探测在跑，等它跑完再点下一轮")
    guard = None
    run_id = None
    run_status, run_error, run_rows = "failed", "本轮没有跑完", 0
    try:
        # 认证包发出去之前先抢跨进程的那道锁：多 worker 或排程进程那一轮在跑时，
        # 同一台机器会被两条连接同时认证，对方机器上的 auth 日志也就分不清是谁了。
        guard = jobs.acquire_guard(jobs.JOB_LIVENESS)
        run_id = jobs.start_run(jobs.JOB_LIVENESS, fired_by, user["username"])
        with session() as conn:
            with conn.cursor() as cur:
                targets = _targets(cur, req.vm_id)
                if req.vm_id is not None and not targets:
                    cur.execute("SELECT asset_status FROM vms WHERE id=%s", (req.vm_id,))
                    vm = cur.fetchone()
                    if vm and vm["asset_status"] == "recycled":
                        raise HTTPException(status_code=409, detail="资产已回收，不再进行存活探测")
                    raise HTTPException(status_code=409, detail="这台机器没有可探测的凭据或地址")
                # 系统设置页上那个数就是这一轮真用的超时——同一只函数，不留两份
                timeout = float(jobs.probe_timeout_sec(cur))

        to_probe = [t for t in targets if t["power_state"] == "running"]
        skipped = [t for t in targets if t["power_state"] != "running"]
        results, elapsed = _probe_targets(to_probe, timeout) if to_probe else ([], 0)

        rows: list[ProbeRow] = []
        with session() as conn:
            with conn.cursor() as cur:
                for row, outcome in zip(to_probe, results):
                    _record(cur, row, outcome, skipped=None)
                    key = liveness_of(outcome.status, row["power_state"], True, outcome.reason)
                    rows.append(ProbeRow(
                        id=row["id"], name=row["name"], ip=row["ip"], status=outcome.status,
                        reason=outcome.reason, message=outcome.message, liveness=key,
                        liveness_label=LIVENESS_LABEL[key]))
                for row in skipped:
                    _record(cur, row, None, skipped="台账电源为关机，未发起连接")
                    rows.append(ProbeRow(
                        id=row["id"], name=row["name"], ip=row["ip"], status="unchecked",
                        reason="pve_stopped", message=None, liveness="powered_off",
                        liveness_label=LIVENESS_LABEL["powered_off"], skipped="台账电源为关机，未发起连接"))
                # 时间戳由库里写，回读一次再返回——接口不报一个自己猜的探测时间
                cur.execute("SELECT MAX(c.pwd_checked_at) AS at FROM vm_credentials c JOIN vms v ON v.id=c.vm_id WHERE " + _ACTIVE)
                probed_at = cur.fetchone()["at"]
            conn.commit()

        # 探测结论已提交才交给持久化通知收件箱：它只写事件和投递队列，不在这条请求里碰 SMTP。
        # 延迟一轮排程才出现存活告警会让手动探测的操作者困惑；这里复用同一份后台判据即可。
        try:
            from .notification_inbox import reconcile
            reconcile()
        except Exception as exc:  # noqa: BLE001 - 通知写失败不许把已完成的探测改成失败
            log.warning("liveness_notification_sync_failed err=%s", exc)

        ok = sum(1 for r in rows if r.status == probe.OK)
        fail = sum(1 for r in rows if r.status in (probe.WRONG, probe.CONN_FAIL))
        log.info("liveness_probe_done by=%s fired_by=%s vm_count=%s ok=%s failed=%s skipped=%s duration_ms=%d",
                 user["username"], fired_by, len(rows), ok, fail, len(skipped), elapsed)
        run_status, run_error, run_rows = "ok", None, len(rows)
        return ProbeOut(probed=len(to_probe), ok=ok, failed=fail, skipped=len(skipped),
                        rows=rows, elapsed_ms=elapsed)
    except jobs.Busy:
        # 手点撞上定时（或反过来）：这一轮一个认证包都没发，记 `skipped` 不记 `failed`。
        # 只有排程那一侧补流水——页面上那一句 409 当场就看得见，不必替他堆记录。
        if fired_by == "schedule":
            jobs.note_skip(jobs.JOB_LIVENESS, fired_by, user["username"],
                           "手动那一轮正在跑，定时这一轮没有发认证")
        raise HTTPException(status_code=409,
                            detail="已有一轮存活探测在跑（可能是定时那一轮），等它跑完再点下一轮")
    except HTTPException as exc:
        run_error = str(exc.detail)
        raise
    except Exception as exc:  # noqa: BLE001 - 留痕要把任何一档挂法记下来
        run_error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if run_id is not None:
            jobs.finish_run(run_id, jobs.JOB_LIVENESS, run_status,
                            rows_written=run_rows, error=run_error)
        if guard is not None:
            guard.release()
        _flight.release()


@router.post("/liveness/probe", response_model=ProbeOut)
def run_probe(req: ProbeReq, user: dict = Depends(editor_user)):
    """页面上那一点。判据、单飞与留痕都在 `_probe_round` 里——定时那一轮调的是同一只函数。"""
    return _probe_round(req, user, fired_by="manual")


@router.get("/liveness/history", response_model=HistoryOut)
def read_history(vm_id: int | None = None, limit: int = DEFAULT_HISTORY_LIMIT,
                 user: dict = Depends(current_user)):
    """探测历史：`liveness_checks` 按时间倒序，一台机器要看它整个变化过程都在这儿。

    这一张表只插不改，所以历史里留着"当时"的结论——机器后来改了密码、换了地址都不回头去修。
    """
    limit = max(1, min(limit, ROW_LIMIT))
    where, args = "", []
    if vm_id is not None:
        where, args = "WHERE l.vm_id = %s", [vm_id]
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM liveness_checks l " + where, args)
            total = cur.fetchone()["n"]
            cur.execute(
                "SELECT l.id, l.vm_id, l.status, l.signals, l.checked_at, "
                "v.name, v.node, v.vmid, v.ip "
                "FROM liveness_checks l JOIN vms v ON v.id = l.vm_id "
                + where + " ORDER BY l.checked_at DESC, l.id DESC LIMIT %s",
                args + [limit])
            raw = cur.fetchall()
    out = []
    for r in raw:
        sig = r["signals"]
        if isinstance(sig, str):
            try:
                sig = json.loads(sig)
            except ValueError:
                sig = {}
        sig = sig or {}
        out.append(HistoryRow(
            id=r["id"], vm_id=r["vm_id"], vm_name=r["name"], node=r["node"],
            vmid=r["vmid"], ip=r["ip"] or None, status=r["status"],
            reason=sig.get("reason"), message=sig.get("message"),
            pve_power=sig.get("pve_power"), prev_check=sig.get("prev_check"),
            baseline=bool(sig.get("baseline")), elapsed_ms=sig.get("elapsed_ms"),
            checked_at=_fmt_s(r["checked_at"])))
    return HistoryOut(rows=out, total=total)
