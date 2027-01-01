"""
VM Root 凭据接口：登记、看登记状态、按需取回明文、清除。

口径：
  - 明文只进不出：写入即用 Fernet 加密进 vm_credentials.password_enc，
    接口既不回传密文，台账接口也不带这一列
  - 状态查询（GET）对任意登录用户开放，但只有"有没有登记、账户名、探测结论、时间"，
    台账列表因此能显示 Root 密码列而不必逐台外呼
  - 取回明文是一次独立的、要留痕的动作：POST /reveal 每次都在 vm_change_logs 落一条
    pwd_access 事件，谁在什么时候看过哪台机器的密码，与变更史排在同一条时间线上
  - 审计的新旧值里永不出现密码本身，只写"已登记/已更新/已查看/已删除"这类动作结论
  - 写入权限与业务字段同一档（系统管理员 + 资产登记人），审计查看者是只读角色
  - Root 账户与密码是"待补录 → 在用"九项判据里的两项，所以这里写完要回头对齐资产状态
    （ledger.apply_completion）：登记齐了自动转在用，清除后缺了就退回待补录
  - 停用的资产是冻结的：写与清除都 409（先启用再动笔），但 GET 状态与 POST 取回明文照旧——
    清理一台停用的机器正需要它当时的密码
  - 探测（拿登记的密码去 VM 上验证）不在本期：pwd_check 恒为 unchecked，
    没有真跑过的结论就不写，页面显示"未探测"
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator

from . import oplog, secrets_box
from .db import session
from .deps import current_user, editor_user
from .ledger import apply_completion, assert_not_stopped
from .logger import get_logger

log = get_logger("credentials")

router = APIRouter(tags=["Root 凭据"])

_ROOT_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# 库里 password_enc 是 TEXT，长度上限拦的是"贴进来一整份私钥"这种误操作，不是密码策略
_PWD_MAX = 128

PWD_CHECK_LABEL = {"ok": "可用", "wrong": "密码错误", "conn_fail": "连接失败", "unchecked": "未探测"}

# 审计里 Root 密码这一栏的固定名字；旧值/新值只写动作结论，绝不写密码
CRED_FIELD = "Root 密码"

# 四种动笔。左边是库里 `action` 那一栏存的档位（`oplog.ACTION_LABEL` 里的键），
# 右边是 `detail.action` 存的那句中文——第九十二轮之前时间线读的就是它，留着是为了
# 历史行与今天的行说同一句话（「登记密码」而不是光秃秃一个「登记」）。
PWD_ACTIONS = {"register": "登记密码", "replace": "替换密码",
               "copy": "复制密码", "clear": "清除密码"}


class CredOut(BaseModel):
    vm_id: int
    registered: bool
    root_user: str | None
    pwd_check: str
    pwd_check_label: str
    pwd_checked_at: str | None
    updated_at: str | None


class CredIn(BaseModel):
    root_user: str = "root"
    password: str

    @field_validator("root_user")
    @classmethod
    def _user(cls, v: str) -> str:
        v = v.strip() or "root"
        if not _ROOT_USER_RE.match(v):
            raise ValueError("Root 账户只能含字母、数字、点、下划线、短横线，且以字母或数字开头")
        return v

    @field_validator("password")
    @classmethod
    def _pwd(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("请填写要登记的 Root 密码")
        if len(v) > _PWD_MAX:
            raise ValueError(f"Root 密码过长（超过 {_PWD_MAX} 字），请确认粘贴的内容")
        return v


class RevealOut(BaseModel):
    vm_id: int
    root_user: str
    password: str


def _vm_brief(cur, vm_id: int) -> dict:
    cur.execute("SELECT id, name, node, vmid, ip, asset_status, source_host_id "
                "FROM vms WHERE id = %s", (vm_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="台账记录不存在")
    return row


def _log_access(cur, vm: dict, old: str | None, new: str | None, action: str,
                user: dict) -> None:
    """密码相关的每一次动笔都留一条 pwd_access，与同步变更、人工登记共用一条时间线。

    `action` 是 `PWD_ACTIONS` 里的那一档。库里 `action` 那一栏存档位，`detail.action` 存
    页面从第五十七轮起一直在读的那句中文——两句都在，为的是历史行的显示口径一字不改。
    新旧值写的都是"已登记/已复制到剪贴板"这类结论，密码本身从进这个函数之前就丢了。
    """
    oplog.insert(cur, event_type="pwd_access", object_type="vm", action=action,
                 field=CRED_FIELD, old=old, new=new, user=user, vm=oplog.vm_of(vm),
                 detail={"action": PWD_ACTIONS[action]})


def _cred_row(cur, vm_id: int) -> dict | None:
    cur.execute(
        "SELECT id, root_user, (password_enc IS NOT NULL) AS has_pwd, pwd_check, "
        "pwd_checked_at, updated_at FROM vm_credentials WHERE vm_id = %s",
        (vm_id,),
    )
    return cur.fetchone()


def _fmt(dt) -> str | None:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else None


def _out(vm_id: int, row: dict | None) -> CredOut:
    registered = bool(row and row["has_pwd"])
    check = (row["pwd_check"] if row else None) or "unchecked"
    return CredOut(
        vm_id=vm_id, registered=registered,
        root_user=row["root_user"] if row else None,
        pwd_check=check, pwd_check_label=PWD_CHECK_LABEL.get(check, check),
        pwd_checked_at=_fmt(row["pwd_checked_at"]) if row else None,
        updated_at=_fmt(row["updated_at"]) if row else None,
    )


@router.get("/vms/{vm_id}/credential", response_model=CredOut)
def read_credential(vm_id: int, user: dict = Depends(current_user)):
    """登记状态：任何登录用户可读，但只回账户名与结论，不含任何密码线索。"""
    with session() as conn:
        with conn.cursor() as cur:
            vm = _vm_brief(cur, vm_id)
            return _out(vm["id"], _cred_row(cur, vm["id"]))


@router.put("/vms/{vm_id}/credential", response_model=CredOut)
def write_credential(vm_id: int, body: CredIn, user: dict = Depends(editor_user)):
    """登记或替换 Root 密码：明文在本函数里加密后立即丢弃，库里只留密文。"""
    cipher = secrets_box.encrypt_password(body.password)
    with session() as conn:
        with conn.cursor() as cur:
            vm = _vm_brief(cur, vm_id)
            # 停用即冻结，登记密码也是动笔；取回明文（reveal）不算，清理机器时正要用
            assert_not_stopped(vm)
            row = _cred_row(cur, vm_id)
            if row is None:
                cur.execute(
                    "INSERT INTO vm_credentials (vm_id, root_user, password_enc, pwd_check) "
                    "VALUES (%s, %s, %s, 'unchecked')",
                    (vm_id, body.root_user, cipher),
                )
                _log_access(cur, vm, None, "已登记", "register", user)
            else:
                cur.execute(
                    "UPDATE vm_credentials SET root_user = %s, password_enc = %s, "
                    "pwd_check = 'unchecked', pwd_checked_at = NULL WHERE vm_id = %s",
                    (body.root_user, cipher, vm_id),
                )
                _log_access(cur, vm, "已登记", "已更新", "replace", user)
            # 九项判据里这两项齐了，可能正好把待补录的那台推成在用
            apply_completion(cur, vm_id, user)
            # 密码不出库：日志里只留动作，连账户名都算多余
            log.info("root_credential_registered by=%s role=%s vm=%s(%s/%s)",
                     user["username"], user["role"], vm["name"], vm["node"], vm["vmid"])
            return _out(vm_id, _cred_row(cur, vm_id))


@router.post("/vms/{vm_id}/credential/reveal", response_model=RevealOut)
def reveal_password(vm_id: int, user: dict = Depends(editor_user)):
    """取回明文：一次调用一条 pwd_access 审计，谁看过都要有据可查。"""
    with session() as conn:
        with conn.cursor() as cur:
            vm = _vm_brief(cur, vm_id)
            from .notification_inbox import _is_system_group_member
            cur.execute("SELECT t.applicant_id FROM service_instance_runs r "
                        "JOIN service_tickets t ON t.id=r.ticket_id WHERE r.vm_id=%s", (vm_id,))
            linked = cur.fetchone()
            if linked and linked["applicant_id"] != user["id"] and not _is_system_group_member(cur,user["id"]):
                raise HTTPException(403,"仅申请人和系统管理组可以查看实例密码")
            cur.execute("SELECT root_user, password_enc FROM vm_credentials WHERE vm_id = %s",
                        (vm_id,))
            row = cur.fetchone()
            if not row or not row["password_enc"]:
                raise HTTPException(status_code=409, detail="这台虚拟机还没有登记 Root 密码")
            plain = secrets_box.decrypt_password(row["password_enc"])
            # 页面上已经没有"显示明文"这个动作了，取回明文的唯一路径就是复制到剪贴板
            _log_access(cur, vm, "已登记", "已复制到剪贴板", "copy", user)
            log.info("root_credential_revealed by=%s role=%s vm=%s(%s/%s)",
                     user["username"], user["role"], vm["name"], vm["node"], vm["vmid"])
            return RevealOut(vm_id=vm_id, root_user=row["root_user"], password=plain)


@router.delete("/vms/{vm_id}/credential", response_model=CredOut)
def delete_credential(vm_id: int, user: dict = Depends(editor_user)):
    """清除已登记的凭据：整行删掉，审计留一条结论，历史时间线不跟着删。"""
    with session() as conn:
        with conn.cursor() as cur:
            vm = _vm_brief(cur, vm_id)
            # 与登记同一档：停用的资产不许动笔。真要连着台账一起清掉，走 DELETE /vms/{id}
            assert_not_stopped(vm)
            row = _cred_row(cur, vm_id)
            if row is None or not row["has_pwd"]:
                raise HTTPException(status_code=409, detail="这台虚拟机没有可清除的 Root 密码")
            cur.execute("DELETE FROM vm_credentials WHERE vm_id = %s", (vm_id,))
            _log_access(cur, vm, "已登记", "已清除", "clear", user)
            # 密码这一项没了：还挂著"在用"的记录要退回待补录，别让台账显示一条不成立的登记
            apply_completion(cur, vm_id, user)
            log.info("root_credential_cleared by=%s role=%s vm=%s(%s/%s)",
                     user["username"], user["role"], vm["name"], vm["node"], vm["vmid"])
            return _out(vm_id, None)
