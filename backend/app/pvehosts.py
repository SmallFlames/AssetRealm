"""
数据源接口：PVE 主机接入（只读账户）。

规则：
  - 读取：任意登录用户（台账、物理机面板、审计都要能按节点看数据）
  - 写入与测试：仅系统管理员——数据源属基础设施配置，改错一台影响一片
  - 密码：Fernet 密文入 password_enc，任何接口不回传密文也不回明文；编辑时留空即沿用原密码
  - 连接参数（地址/端口/域/账户/密码）任一变动，状态回到 unverified：过期的"已连接"不如没有结论
  - 改名与删除保护：台账按 source_host_id 认数据源（节点名是集群内的名字，和这里的展示名不是一回事），
    只要还有虚拟机记录绑着就拦住，避免台账失去数据源

第一百零九轮多出来的一栏：`ssh_host_key_fp`（迁移 0052）。物理机面板那条 SSH 通道要往主机
发口令，发之前得认得出对端是谁，比的就是这一栏——它原先只住在 `.env`，五个数据源只登记到两枚，
另外三台因为没指纹根本不开采集。现在接入数据源时握一次手就建档，规则见下面「主机密钥指纹」一节。
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException
from pymysql.err import IntegrityError
from pydantic import BaseModel, Field, field_validator

from . import hwprobe, nodes, oplog, pveclient, secrets_box
from .config import settings
from .db import session
from .deps import current_user
from .logger import get_logger

log = get_logger("pvehosts")

router = APIRouter(tags=["数据源"])

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")
_ADDR_RE = re.compile(r"^[A-Za-z0-9._:\-\[\]]{1,128}$")
_REALM_RE = re.compile(r"^[A-Za-z0-9._-]{1,31}$")
_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._-]{2,63}$")

HOST_COLS = (
    "id, name, api_addr, port, realm, account, ssh_host_key_fp, status, pve_version, "
    "last_sync_at, last_probe_at, last_error, vm_count, note"
)
# password_enc 永远不出现在 SELECT 之外，取密文走单独一条窄查询
HOST_SELECT = f"SELECT {HOST_COLS} FROM pve_hosts "

STATUS_LABEL = {
    "connected": "已连接",
    "failed": "连接失败",
    "unverified": "未验证",
    "disabled": "已停用",
}


def _fmt(dt) -> str | None:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else None


def _host_out(row: dict) -> HostOut:
    return HostOut(
        **{k: row[k] for k in (
            "id", "name", "api_addr", "port", "realm", "account", "ssh_host_key_fp",
            "status", "pve_version", "last_error", "vm_count", "note",
        )},
        last_sync_at=_fmt(row["last_sync_at"]),
        last_probe_at=_fmt(row["last_probe_at"]),
    )


def _host_admin(user: dict = Depends(current_user)) -> dict:
    """主机写操作的门禁：只有系统管理员。"""
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="仅系统管理员可维护数据源主机")
    return user


class HostIn(BaseModel):
    name: str
    api_addr: str
    port: int = 8006
    realm: str = "pam"
    account: str
    password: str = ""
    note: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("节点名称不能为空")
        if not _NAME_RE.match(v):
            raise ValueError("节点名称以字母或数字开头，只能含字母、数字、点、下划线、短横线")
        return v

    @field_validator("api_addr")
    @classmethod
    def _addr(cls, v: str) -> str:
        v = pveclient.normalize_addr(v)
        if not v:
            raise ValueError("API 地址不能为空")
        if not _ADDR_RE.match(v):
            raise ValueError("API 地址只填 IP 或主机名，不要带协议头、端口或路径")
        return v

    @field_validator("port")
    @classmethod
    def _port(cls, v: int) -> int:
        if not 1 <= v <= 65535:
            raise ValueError("端口要在 1-65535 之间")
        return v

    @field_validator("realm")
    @classmethod
    def _realm(cls, v: str) -> str:
        v = v.strip()
        if not _REALM_RE.match(v):
            raise ValueError("认证域只填名称（如 pam），不要带 @ 与账户")
        return v

    @field_validator("account")
    @classmethod
    def _account(cls, v: str) -> str:
        v = v.strip()
        if "@" in v:
            raise ValueError("账户与认证域请分开填写：账户栏不要带 @realm")
        if not _ACCOUNT_RE.match(v):
            raise ValueError("账户名只能含字母、数字、点、下划线、短横线（2-63 位）")
        return v

    @field_validator("note")
    @classmethod
    def _note(cls, v: str | None) -> str | None:
        if v is not None and len(v.strip()) > 255:
            raise ValueError("备注最多 255 字")
        return (v or "").strip() or None


class HostEnabledIn(BaseModel):
    enabled: bool


class ProbeIn(BaseModel):
    """保存前的即席测试：不落库、不写状态，只回答"这套凭据通不通"。"""
    api_addr: str
    port: int = 8006
    realm: str = "pam"
    account: str
    password: str


class ProbeOut(BaseModel):
    ok: bool
    version: str | None = None
    node_count: int = 0
    online_count: int = 0
    vm_count: int = 0
    error: str | None = None


class HostOut(BaseModel):
    id: int
    name: str
    api_addr: str
    port: int
    realm: str
    account: str
    ssh_host_key_fp: str | None
    status: str
    pve_version: str | None
    last_sync_at: str | None
    last_probe_at: str | None
    last_error: str | None
    vm_count: int
    note: str | None


class HostKeyOut(BaseModel):
    """「接受主机密钥」那一下的结论：读到的是哪把、原先记的是哪把、算不算换了。"""
    ok: bool
    host_id: int
    name: str
    ssh_addr: str
    ssh_port: int
    fingerprint: str | None
    previous: str | None
    changed: bool
    error: str | None = None


def _host_or_404(cur, host_id: int) -> dict:
    cur.execute(HOST_SELECT + "WHERE id = %s", (host_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="主机不存在")
    return row


def _password_of(cur, host_id: int) -> str:
    cur.execute("SELECT password_enc FROM pve_hosts WHERE id = %s", (host_id,))
    row = cur.fetchone()
    return secrets_box.decrypt_password(row["password_enc"])


def _name_taken(cur, name: str, exclude_id: int | None = None) -> None:
    if exclude_id is None:
        cur.execute("SELECT 1 FROM pve_hosts WHERE name = %s", (name,))
    else:
        cur.execute("SELECT 1 FROM pve_hosts WHERE name = %s AND id <> %s", (name, exclude_id))
    if cur.fetchone():
        raise HTTPException(status_code=409, detail=f"节点名称已存在：{name}")


def _vm_refs(cur, host_id: int, name: str) -> int:
    """台账里有多少行绑在这个数据源上。同步写的是集群内的节点名（如 node-01），
    和这里的展示名（如 PVE-6）不是一回事，所以两条都要查，否则删掉数据源就断了证据链。"""
    cur.execute("SELECT COUNT(*) AS c FROM vms WHERE source_host_id = %s OR node = %s",
                (host_id, name))
    return cur.fetchone()["c"]


def _reprobe_result(cur, host_id: int, err: str | None, result: pveclient.ProbeResult | None) -> dict:
    """把一次探测结论写回库；失败保留原 vm_count，因为"不知道"不等于"是 0"。"""
    if err:
        cur.execute(
            "UPDATE pve_hosts SET status='failed', last_error=%s, pve_version=NULL, "
            "last_probe_at=NOW() WHERE id=%s",
            (err[:255], host_id),
        )
    else:
        cur.execute(
            "UPDATE pve_hosts SET status='connected', last_error=NULL, pve_version=%s, "
            "vm_count=%s, last_probe_at=NOW() WHERE id=%s",
            (result.version, result.vm_count, host_id),
        )
    return _host_or_404(cur, host_id)


# ---------------------------------------------------------------- 用户操作的留痕
#
# 这一路的字段都长在 `pve_hosts` 那一行上：`object_ref` 存行 id，`object_label` 存**当时**的
# 节点名称——名称可以改、行可以删，三年后这一行仍然说得出动的是哪台（与虚拟机那六栏快照同理）。
#
# 一次 PUT 六栏全送，留痕只写真的换了的那几栏，同一把批次号（`user["batch"]`）串成一次操作。
# **口令不进审计**：换了口令那一行只写「已登记 → 已更新」，明文与密文都在进这个函数之前就丢了。
#
# 自动回退的状态不记：编辑连接参数把 `status` 顶回"未验证"是那几栏改动的后果，不是有人按了
# 启停那颗按钮——记一行「状态：已连接 → 未验证」会让人以为有人动过开关。


def _op(cur, actor: dict, action: str, field: str, ref, label: str | None,
        old=None, new=None, detail: dict | None = None) -> None:
    oplog.insert(cur, event_type="platform_op", object_type="pve_host", action=action,
                 field=field, old=old, new=new, user=actor, ref=ref, label=label,
                 detail=detail)


# 编辑弹窗里那几栏的中文，与 `HostIn` 的校验器同源（页面上叫什么的，留痕里就叫什么）。
HOST_FIELDS = (("name", "节点名称"), ("api_addr", "API 地址"), ("port", "端口"),
               ("realm", "认证域"), ("account", "账户"), ("note", "备注"))


def _log_adhoc(user: dict, req: ProbeIn, ok: bool, err: str | None) -> None:
    """即席测试的留痕：这一次没有行 id 可挂，`object_label` 就写被试的那台地址。

    表单里的口令不进这里——留痕要说的是"有人拿账户 X 试过 1.2.3.4:8006，通了"，
    不是那套凭据是什么。
    """
    detail = oplog.result_detail(ok, 账户=f"{req.account}@{req.realm}")
    if err:
        detail["错误"] = err[:200]
    with session() as conn:
        with conn.cursor() as cur:
            oplog.insert(cur, event_type="platform_op", object_type="pve_host", action="test",
                         field="连接测试", new="连接成功" if ok else "连接失败",
                         user=user, label=f"{req.api_addr}:{req.port}", detail=detail)
        conn.commit()


# ---------------------------------------------------------- 主机密钥指纹（第一百零九轮）
#
# 物理机面板那条 SSH 通道往主机发的是能登录主机的口令，发之前必须认得出对端是谁，比对的就是
# `pve_hosts.ssh_host_key_fp`（迁移 0052）。这一栏原先只住在 `.env`：五个数据源只登记到两枚，
# 另外三台因为没指纹根本不开采集，页面那两栏永远写着「该数据源未登记主机密钥指纹，未采集」。
#
# 建档走**只握手**那一条（`hwprobe.fetch_host_key`）：一次 TCP + 一次密钥交换，不认证、
# 不执行任何命令。所以数据源刚接进来、那份 PVE 口令还没验过的时候也能跑它。
#
# 为什么「测试连接通过」不能顺手刷新这一栏（用户最初的提法，讨论后改掉）：
# `pveclient.probe()` 打的是 `https://api_addr:8006` 那条 REST 链路，并且写死 `verify=False`——
# 它从头到尾没碰过 22 端口。它通过只能说明 REST 那套凭据是对的，SSH 这把密钥它连看都没看见。
# 而"换密钥"恰恰发生在 REST 看不见的地方：主机重装、sshd 重新生成 host key，PVE 的账户口令
# 照旧可用，测试连接会成功。那一刻自动刷新等于给"换了一台机器"这件事发通行证。
# 所以：新建数据源=第一次接触，握手建档（TOFU，与 VM 存活检测那一路同规矩）；
# 对不上=只能由人点「接受主机密钥」，且点这一下进审计。


def _fetch_host_key(addr: str) -> tuple[str | None, str | None]:
    """握手取指纹，失败收敛成 (None, 那句中文原因)。

    这一条是数据源保存链路上多出来的一次网络动作，不该把保存带崩：拿不到就把这一栏留着空，
    页面上写着「未登记」，由「接受主机密钥」那一下补上。
    """
    if not settings.ssh_enabled:
        return None, "SSH 通道已关闭（SSH_ENABLED=0），未读取主机密钥"
    try:
        return hwprobe.fetch_host_key(addr, settings.ssh_port), None
    except hwprobe.HwProbeError as e:
        return None, str(e)
    except Exception as e:  # noqa: BLE001 - 参数形状之外的意外只写进日志与那一栏空值
        log.exception("host_key_handshake_error addr=%s", addr)
        return None, f"握手异常：{type(e).__name__}"


def _register_host_key(host_id: int, addr: str, actor: dict, label: str) -> str | None:
    """握手并把读到的指纹登记为信任基准。返回指纹，没读到返回 None。

    只在真读到的时候写库、写审计：一次失败的握手不改任何东西，库里那一栏照旧。
    """
    fp, err = _fetch_host_key(addr)
    if err:
        log.warning("host_key_not_recorded host_id=%s addr=%s reason=%s", host_id, addr, err)
        return None
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE pve_hosts SET ssh_host_key_fp=%s WHERE id=%s", (fp, host_id))
            _op(cur, actor, "register", "主机密钥指纹", host_id, label,
                "未登记", fp, detail=oplog.result_detail(True, 地址=f"{addr}:{settings.ssh_port}"))
    nodes.invalidate_snapshot()
    return fp


@router.get("/pve/hosts", response_model=list[HostOut])
def list_hosts(user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(HOST_SELECT + "ORDER BY id")
            return [_host_out(r) for r in cur.fetchall()]


@router.post("/pve/hosts/probe", response_model=ProbeOut)
def probe_adhoc(req: ProbeIn, user: dict = Depends(_host_admin)):
    """新增/编辑弹窗里的"测试连接"：拿表单值直接试，不碰业务表。

    不写 `pve_hosts`，但写审计——有人拿一套还没入库的凭据对真实 PVE 发了一次请求，
    这件事时间线上要有。
    """
    try:
        result = pveclient.probe(req.api_addr, req.port, req.realm, req.account, req.password)
    except pveclient.PveError as e:
        _log_adhoc(user, req, False, str(e))
        return ProbeOut(ok=False, error=str(e))
    _log_adhoc(user, req, True, None)
    return ProbeOut(ok=True, version=result.version, node_count=result.node_count,
                    online_count=result.online_count, vm_count=result.vm_count)


@router.post("/pve/hosts", response_model=HostOut)
def create_host(req: HostIn, admin: dict = Depends(_host_admin)):
    if not req.password:
        raise HTTPException(status_code=422, detail="请填写只读账户的密码")
    cipher = secrets_box.encrypt_password(req.password)
    with session() as conn:
        with conn.cursor() as cur:
            _name_taken(cur, req.name)
            try:
                cur.execute(
                    "INSERT INTO pve_hosts (name, api_addr, port, realm, account, password_enc, "
                    "status, note) VALUES (%s, %s, %s, %s, %s, %s, 'unverified', %s)",
                    (req.name, req.api_addr, req.port, req.realm, req.account, cipher, req.note),
                )
            except IntegrityError:
                raise HTTPException(status_code=409, detail=f"节点名称已存在：{req.name}") from None
            cur.execute("SELECT LAST_INSERT_ID() AS id")
            host_id = cur.fetchone()["id"]
            _op(cur, admin, "create", "数据源记录", host_id, req.name, None, "已创建",
                detail={"接口": f"{req.api_addr}:{req.port}", "账户": f"{req.account}@{req.realm}"})
    # 行已经提交，握手放在事务之外：最长五秒，不该占着连接池。第一次接触不设防（TOFU），
    # 读到了就记进 `ssh_host_key_fp`，从此每轮采集都比对这一把；读不到那一栏留空。
    key = _register_host_key(host_id, pveclient.normalize_addr(req.api_addr), admin, req.name)
    with session() as conn:
        with conn.cursor() as cur:
            row = _host_or_404(cur, host_id)
    log.info("host_added id=%s name=%s addr=%s:%s account=%s@%s host_key=%s by=%s",
             host_id, req.name, req.api_addr, req.port, req.account, req.realm,
             key or "not_recorded", admin["username"])
    return _host_out(row)


@router.put("/pve/hosts/{host_id}", response_model=HostOut)
def update_host(host_id: int, req: HostIn, admin: dict = Depends(_host_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            existing = _host_or_404(cur, host_id)
            if req.name != existing["name"]:
                refs = _vm_refs(cur, host_id, existing["name"])
                if refs:
                    raise HTTPException(
                        status_code=409,
                        detail=f"「{existing['name']}」已纳管 {refs} 台虚拟机记录，"
                               "改名会断开台账关联，请先处理台账",
                    )
                _name_taken(cur, req.name, host_id)
            addr_changed = req.api_addr != existing["api_addr"]
            sets = ["name=%s", "api_addr=%s", "port=%s", "realm=%s", "account=%s", "note=%s"]
            args: list = [req.name, req.api_addr, req.port, req.realm, req.account, req.note]
            if addr_changed:
                # 换了地址就是换了机器：旧那把指纹说的是另一台，不许把上一台的信任挪过来
                sets.append("ssh_host_key_fp=NULL")
            if req.password.strip():
                sets.append("password_enc=%s")
                args.append(secrets_box.encrypt_password(req.password))
            # 停用状态不借编辑"复活"成未验证，其余一律回退到未验证
            args.append("disabled" if existing["status"] == "disabled" else "unverified")
            args.append(host_id)
            try:
                cur.execute(
                    f"UPDATE pve_hosts SET {', '.join(sets)}, status=%s, "
                    "pve_version=NULL, last_probe_at=NULL, last_error=NULL WHERE id=%s",
                    args,
                )
            except IntegrityError:
                raise HTTPException(status_code=409, detail=f"节点名称已存在：{req.name}") from None
            for col, label in HOST_FIELDS:
                old, new = existing[col], getattr(req, col)
                if old != new:
                    _op(cur, admin, "update", label, host_id, existing["name"],
                        oplog.value_text(old), oplog.value_text(new))
            if addr_changed and existing["ssh_host_key_fp"]:
                # 这一行说的是"有一把信任基准刚刚作废了"——它是改地址的后果，
                # 但信任被抹掉这件事不能让时间线只留下"地址变了"一句
                _op(cur, admin, "clear", "主机密钥指纹", host_id, existing["name"],
                    existing["ssh_host_key_fp"], "未登记")
            if req.password.strip():
                _op(cur, admin, "replace", "账户密码", host_id, existing["name"],
                    oplog.CRED_SET, oplog.CRED_CHANGED)
    # 第一百一十四轮：票据在内存里复用了，凭据一换就得把旧票清掉——旧票在剩余寿命里照样
    # 读得到，"改了口令"这件事面板上根本看不出来。址/端口/域/账号任一变了同理。
    if (req.password.strip() or addr_changed
            or (req.port, req.realm, req.account)
            != (existing["port"], existing["realm"], existing["account"])):
        dropped = pveclient.drop_tickets({existing["api_addr"], req.api_addr})
        if dropped:
            log.info("pve_tickets_dropped reason=credential_changed host_id=%s addr=%s count=%d", host_id, req.api_addr, dropped)
    # 换址=对一台新机器第一次接触，重新握手建档；址没变则一个字都不动——改口令不该顺带
    # 把"这台机器换过密钥"这件事抹平，那一句只能由人点「接受主机密钥」来说
    if addr_changed:
        _register_host_key(host_id, pveclient.normalize_addr(req.api_addr), admin, req.name)
    with session() as conn:
        with conn.cursor() as cur:
            row = _host_or_404(cur, host_id)
    log.info("host_updated id=%s name=%s addr=%s:%s password=%s by=%s",
             host_id, req.name, req.api_addr, req.port,
             "updated" if req.password.strip() else "unchanged", admin["username"])
    return _host_out(row)


@router.patch("/pve/hosts/{host_id}", response_model=HostOut)
def set_host_enabled(host_id: int, req: HostEnabledIn, admin: dict = Depends(_host_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            row = _host_or_404(cur, host_id)
            if req.enabled and row["status"] == "disabled":
                # 停用期间网络与凭据都可能已经变了，重新启用只给"未验证"
                cur.execute("UPDATE pve_hosts SET status='unverified', last_error=NULL, "
                            "pve_version=NULL, last_probe_at=NULL WHERE id=%s", (host_id,))
                _op(cur, admin, "enable", "启用状态", host_id, row["name"],
                    STATUS_LABEL["disabled"], STATUS_LABEL["unverified"])
            elif not req.enabled and row["status"] != "disabled":
                cur.execute("UPDATE pve_hosts SET status='disabled', last_error=NULL WHERE id=%s",
                            (host_id,))
                _op(cur, admin, "disable", "启用状态", host_id, row["name"],
                    STATUS_LABEL.get(row["status"], row["status"]), STATUS_LABEL["disabled"])
            row = _host_or_404(cur, host_id)
        log.info("host_enabled_toggled id=%s name=%s enabled=%s by=%s",
                 host_id, row["name"], req.enabled, admin["username"])
        return _host_out(row)


@router.delete("/pve/hosts/{host_id}")
def delete_host(host_id: int, admin: dict = Depends(_host_admin)):
    with session() as conn:
        with conn.cursor() as cur:
            row = _host_or_404(cur, host_id)
            refs = _vm_refs(cur, host_id, row["name"])
            if refs:
                raise HTTPException(
                    status_code=409,
                    detail=f"「{row['name']}」还有 {refs} 条虚拟机台账记录，请先在台账处理归属",
                )
            cur.execute("SELECT COUNT(*) AS n FROM system_templates WHERE source_host_id=%s", (host_id,))
            template_refs = cur.fetchone()["n"]
            if template_refs:
                raise HTTPException(status_code=409, detail=f"「{row['name']}」还有 {template_refs} 条系统模板，请先删除或修改模板")
            try:
                cur.execute("DELETE FROM pve_hosts WHERE id=%s", (host_id,))
            except IntegrityError as exc:
                if exc.args and exc.args[0] == 1451:
                    raise HTTPException(status_code=409, detail="该数据源仍被其他记录引用，请先处理关联记录") from None
                raise
            # 删掉之后这行没了，`object_label` 是库里唯一留下它叫什么的地方
            _op(cur, admin, "delete", "数据源记录", host_id, row["name"],
                STATUS_LABEL.get(row["status"], row["status"]), "已删除",
                detail={"接口": f"{row['api_addr']}:{row['port']}",
                        "账户": f"{row['account']}@{row['realm']}"})
        log.info("host_deleted id=%s name=%s by=%s", host_id, row["name"], admin["username"])
    # 这台已经不在了，它那张内存里的票据没有再留着的道理（第一百一十四轮）
    pveclient.drop_tickets({row["api_addr"]})
    return {"ok": True, "name": row["name"]}


@router.post("/pve/hosts/{host_id}/test", response_model=HostOut)
def test_host(host_id: int, admin: dict = Depends(_host_admin)):
    """真机探测：库里存的那套凭据走一遍完整调用链，结论写回状态列。

    走的是 PVE REST（`https://api_addr:8006`，且 `verify=False`），**不碰主机密钥指纹**：
    这条链路连 22 端口都没开过，它通过只能说明 REST 那套凭据是对的。指纹只由接入时握手建档、
    或由下面那条「接受主机密钥」显式改写——采集对不上时报的是"换过密钥"，不是一个字节的口令。
    """
    with session() as conn:
        with conn.cursor() as cur:
            row = _host_or_404(cur, host_id)
    if row["status"] == "disabled":
        raise HTTPException(status_code=409, detail=f"「{row['name']}」已停用，请先启用后再测试连接")

    # 探测最长要几十秒（超时+多节点），期间不能占着连接池：先读完再释放
    with session() as conn:
        with conn.cursor() as cur:
            password = _password_of(cur, host_id)

    try:
        result = pveclient.probe(row["api_addr"], row["port"], row["realm"], row["account"], password)
        err = None
    except pveclient.PveError as e:
        result, err = None, str(e)

    with session() as conn:
        with conn.cursor() as cur:
            fresh = _reprobe_result(cur, host_id, err, result)
            # 库里那一行状态跟着这次探测变了，但留痕说的是"有人点了一颗测试按钮，结果是…"，
            # 所以新值写结论、状态挪进 detail——与即席测试那一行同一个说法。
            detail = oplog.result_detail(err is None,
                                       数据源状态=STATUS_LABEL.get(fresh["status"],
                                                                   fresh["status"]))
            if err:
                detail["错误"] = err[:200]
            _op(cur, admin, "test", "连接测试", host_id, fresh["name"], None,
                "连接成功" if err is None else "连接失败", detail=detail)
        log.info("host_connection_tested id=%s name=%s status=%s detail=%s",
                 host_id, fresh["name"], fresh["status"], fresh["last_error"] or f"vm_count={result.vm_count}")
        return _host_out(fresh)


@router.post("/pve/hosts/{host_id}/host-key", response_model=HostKeyOut)
def accept_host_key(host_id: int, admin: dict = Depends(_host_admin)):
    """只握手不发口令，把当前主机密钥读回来登记为信任基准（第一百零九轮）。

    这是"主机换了一把密钥之后重新接受"的唯一入口。它不送任何凭据、不执行任何命令，读完就断，
    所以即便 PVE 那套口令已经不对也照样拿得到指纹——而"密钥变更"这句话恰恰最常出现在
    口令同时也被改过的时候。与新建时的自动建档不同，这里成功失败都进审计：有人按了这一下、
    按之前记的是哪把、按完是哪把。
    """
    with session() as conn:
        with conn.cursor() as cur:
            row = _host_or_404(cur, host_id)
    if row["status"] == "disabled":
        raise HTTPException(status_code=409,
                            detail=f"「{row['name']}」已停用，请先启用后再登记主机密钥")

    addr = pveclient.normalize_addr(row["api_addr"])
    previous = row["ssh_host_key_fp"]
    fp, err = _fetch_host_key(addr)
    with session() as conn:
        with conn.cursor() as cur:
            if fp:
                cur.execute("UPDATE pve_hosts SET ssh_host_key_fp=%s WHERE id=%s", (fp, host_id))
                _op(cur, admin, "replace" if previous else "register", "主机密钥指纹",
                    host_id, row["name"], previous or "未登记", fp,
                    detail=oplog.result_detail(True, 地址=f"{addr}:{settings.ssh_port}"))
            else:
                # 没读到就不改任何东西：库里那一栏照旧，页面上仍然是「未登记」或旧的那把
                _op(cur, admin, "register", "主机密钥指纹", host_id, row["name"],
                    previous or "未登记", "登记失败",
                    detail=oplog.result_detail(False, 地址=f"{addr}:{settings.ssh_port}",
                                               错误=(err or "")[:200]))
    if fp and fp != previous:
        # 60 秒旧快照会继续说"未采集 / 密钥不符"，而那句话在指纹落库这一刻已经不成立了
        nodes.invalidate_snapshot()
    log.info("host_key_registered id=%s name=%s addr=%s:%s result=%s by=%s",
             host_id, row["name"], addr, settings.ssh_port,
             fp or f"failed:{err}", admin["username"])
    return HostKeyOut(ok=fp is not None, host_id=host_id, name=row["name"],
                      ssh_addr=addr, ssh_port=settings.ssh_port, fingerprint=fp,
                      previous=previous, changed=bool(fp and previous and fp != previous),
                      error=err)
