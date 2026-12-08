"""共享依赖：token 校验与角色门禁，供各业务路由复用。"""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import auth
from .db import session
from .logger import set_batch
from .oplog import new_batch, note_expired_session

_bearer = HTTPBearer(auto_error=False)


def fetch_user(username: str) -> dict | None:
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, username, display_name, role, status, password_hash "
                "FROM users WHERE username = %s",
                (username,),
            )
            return cur.fetchone()


def current_user(request: Request,
                 cred: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> dict:
    """这一次请求是谁、从哪儿来的。FastAPI 每请求只跑一次本函数（依赖结果按请求缓存），
    所以顺带挂上去的两栏也是**每请求一份**：

      · `ip` —— 留痕里的「操作来源 IP」，取反代头的第一跳（`client_ip`）；
      · `batch` —— 留痕里的批次号。一次请求可能写好几条留痕（改台账一次改七栏、
        改探测配置一次存三个数），这一把号把那些行串回「这是同一个人的一次操作」。
        路由里不用再传它，`oplog.insert(user=...)` 自己取。

    这两栏都不进 `fetch_user` 的那条 SELECT：它们不是账号的属性，是这次请求的属性。

    第九十四轮起这一句还有一件旁路的事：令牌**过期**（签名对、`exp` 过了）会给审计写一行
    「会话过期」。那是访问记录的一部分——谁在什么时候拿一只不再有效的凭证敲过门。
    伪造与乱码（签名都不成立）一行都不写，那种请求连"是谁"都不可信。
    """
    if not cred:
        raise HTTPException(status_code=401, detail="未登录")
    state, payload = auth.token_state(cred.credentials)
    if state != "ok":
        if state == "expired" and payload.get("sub"):
            note_expired_session(payload["sub"], request_ip(request))
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
    user = fetch_user(payload["sub"])
    if not user or not user["status"]:
        raise HTTPException(status_code=401, detail="账号不可用")
    user["ip"] = request_ip(request)
    user["batch"] = new_batch()
    set_batch(user["batch"])
    return user


def require_admin(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="仅系统管理员可维护用户与团队")
    return user


def editor_user(user: dict = Depends(current_user)) -> dict:
    """台账业务字段与 Root 凭据的写入门禁：系统管理员与资产登记人可写，审计查看者是只读角色。"""
    if user["role"] not in ("admin", "editor"):
        raise HTTPException(status_code=403, detail="审计查看者只能查看台账，不能修改登记信息")
    return user


def client_ip(request: Request) -> str:
    """生产走 Nginx 反代，socket 对端恒为 127.0.0.1，取转发头里的真实来源。"""
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    real = request.headers.get("x-real-ip")
    if real:
        return real.strip()
    return request.client.host if request.client else "?"


def request_ip(request: Request) -> str | None:
    """留痕与登录那两路要的同一只来源 IP：取不到就是 None，不是那个 `"?"`。

    `client_ip` 那句 `"?"` 是给日志行看的（一个字符也比空着好读），落到 `operator_ip`
    那一栏就成了一个看起来像地址的假值——页面会把它列进「操作者 IP」的候选里。
    归一化只在这里做一次，两处读它的地方不各写一遍判断。
    """
    ip = client_ip(request)
    return None if ip == "?" else ip
