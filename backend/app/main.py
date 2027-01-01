"""FastAPI 应用入口：/api/auth/login、/api/auth/me、/api/menus、基础数据。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import __version__, auth, oplog
from .updates import VersionInfo, check_version
from .audit import router as audit_router
from .config import settings
from .credentials import router as credentials_router
from .db import session, start_keepalive, warm_pool
from .auth import ROLE_LABEL
from .deps import current_user, fetch_user, request_ip
from .init_db import ensure_ready
from .ledger import router as ledger_router
from .liveness import router as liveness_router
from .logger import get_logger
from .mail import router as mail_router
from .masterdata import router as masterdata_router
from .pvehosts import router as pvehosts_router
from .pvetasks import router as pvetasks_router
from .preferences import router as preferences_router
from .recycle import router as recycle_router
from .scan import router as scan_router
from .segments import router as segments_router
from .settings import router as settings_router
from .user_import import router as user_import_router
from .menus import MenuGroup, load_menus
from .nodes import router as nodes_router
from .notification_inbox import bootstrap_cutover, router as notify_router
from .overview import router as overview_router
from .resource_metrics import router as resource_metrics_router
from .system_templates import router as system_templates_router
from .service_workflows import router as service_workflows_router
from .instance_workflow import router as instance_router
from .service_tickets import router as service_tickets_router
from .recycle_tickets import router as recycle_tickets_router

log = get_logger("api")


class LoginReq(BaseModel):
    account: str
    password: str


class UserOut(BaseModel):
    username: str
    display_name: str
    role: str
    role_label: str


class LoginResp(BaseModel):
    user: UserOut
    token: str


def _touch_login(user_id: int, ip: str | None) -> None:
    """记录最近一次成功登录的时间与来源 IP；失败不影响登录本身。"""
    try:
        with session() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE users SET last_login_at = NOW(), last_login_ip = %s "
                    "WHERE id = %s",
                    (ip, user_id),
                )
    except Exception:  # noqa: BLE001 - 审计写入失败不应阻断登录
        log.exception("last_login_write_failed user_id=%s", user_id)


def _out(user: dict) -> UserOut:
    return UserOut(
        username=user["username"],
        display_name=user["display_name"],
        role=user["role"],
        role_label=ROLE_LABEL.get(user["role"], user["role"]),
    )


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_ready()
    warm_pool()
    start_keepalive()
    # 只在新的事件收件箱第一次启用时建立切换基线；失败不阻止 API 起服务，下一次启动会重试。
    try:
        bootstrap_cutover()
    except Exception:  # noqa: BLE001 - 不能用一条历史基线写入把整套 API 顶停
        log.exception("notification_cutover_bootstrap_failed")
    yield


app = FastAPI(title="AssetRealm API", version=__version__, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(masterdata_router, prefix="/api")
app.include_router(user_import_router, prefix="/api")
app.include_router(pvehosts_router, prefix="/api")
app.include_router(nodes_router, prefix="/api")
app.include_router(segments_router, prefix="/api")
app.include_router(ledger_router, prefix="/api")
app.include_router(credentials_router, prefix="/api")
app.include_router(preferences_router, prefix="/api")
app.include_router(scan_router, prefix="/api")
app.include_router(audit_router, prefix="/api")
app.include_router(pvetasks_router, prefix="/api")
app.include_router(recycle_router, prefix="/api")
app.include_router(liveness_router, prefix="/api")
app.include_router(settings_router, prefix="/api")
app.include_router(mail_router, prefix="/api")
app.include_router(notify_router, prefix="/api")
app.include_router(overview_router, prefix="/api")
app.include_router(resource_metrics_router, prefix="/api")
app.include_router(system_templates_router, prefix="/api")
app.include_router(service_workflows_router, prefix="/api")
app.include_router(instance_router, prefix="/api")
app.include_router(recycle_tickets_router, prefix="/api")
app.include_router(service_tickets_router, prefix="/api")


@app.exception_handler(RequestValidationError)
async def validation_detail(_: Request, exc: RequestValidationError):
    """把 Pydantic 的嵌套校验错误压成一句可直接展示的提示，前端不必再解析结构。"""
    first = exc.errors()[0] if exc.errors() else {}
    msg = str(first.get("msg", "请求参数不合法")).replace("Value error, ", "")
    return JSONResponse(status_code=422, content={"detail": msg})


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/version", response_model=VersionInfo)
async def version(user: dict = Depends(current_user)):
    return await check_version()


def _deny_reason(user: dict | None, password: str) -> str | None:
    """这一趟登录为什么没放行；None 就是可以进门。判据只在这里一份。

    三种原因分开写清楚是给审计看的，不是给响应看的——外面那句话仍旧是「账号或密码错误」，
    一个字都不多透露（账号不存在与口令不符同一种说法，不给人探有哪些账号）。
    """
    if not user:
        return "账号不存在"
    if not user["status"]:
        return "账号已停用"
    if not auth.verify_password(password, user["password_hash"]):
        return "口令不符"
    return None


def _note_login(account: str, ip: str | None, user: dict | None,
                reason: str | None) -> None:
    """登录这一行的留痕：成功与失败都写，写成两行不同的结果。

    写在 `raise` **之前**而不是挂在 `background` 上——FastAPI 在抛异常时根本不跑后台任务，
    挂上去的那个版本只会留下成功的那一半，而失败那一半恰恰是访问记录要的。
    `oplog.write` 自己吞异常：留痕写不上不许把登录本身带崩。

    `operator` 用的是**敲进来的那串**，不是库里的账号：登录失败时"谁试的"就只有这一串，
    空串（前端不会发，直接打接口的人会）落 `"-"`，不留一行没有操作者的账。
    """
    detail = oplog.result_detail(reason is None)
    if reason:
        detail["原因"] = reason
    oplog.write(
        event_type="auth_event", object_type="user", action="login",
        field="登录会话", new=oplog.LOGIN_OK if reason is None else oplog.LOGIN_BAD,
        operator=account or "-", ref=(user or {}).get("id"),
        label=(user or {}).get("display_name"), ip=ip, detail=detail)


@app.post("/api/auth/login", response_model=LoginResp)
def login(req: LoginReq, request: Request, background: BackgroundTasks):
    account = req.account.strip()
    user = fetch_user(account)
    ip = request_ip(request)
    reason = _deny_reason(user, req.password)
    if reason:
        _note_login(account, ip, user, reason)
        log.warning("login_failed account=%s ip=%s reason=%s", account, ip, reason)
        raise HTTPException(status_code=401, detail="账号或密码错误")
    token, _ = auth.create_token(user["username"], user["role"])
    _note_login(account, ip, user, None)
    # 登录时间/IP 属旁路审计，响应发出后再写，不占登录耗时
    background.add_task(_touch_login, user["id"], ip)
    log.info("login_ok user=%s role=%s ip=%s", user["username"], user["role"], ip)
    return LoginResp(user=_out(user), token=token)


@app.post("/api/auth/logout")
def logout(user: dict = Depends(current_user)) -> dict[str, bool]:
    """退出登录：记一行「谁结束了这次会话」。

    要说清的是它**只记不做**：JWT 无状态，服务端没有一份会话记录可以销毁，所以这一行
    记下之后那只令牌到 `exp` 之前技术上仍能用（前端清掉本地 token 就是这一按部的全部效果）。
    真要即时作废得加一张黑名单表——那是另一件事，等它进需求再说。
    """
    oplog.write(event_type="auth_event", object_type="user", action="logout",
                field="登录会话", new=oplog.LOGOUT, user=user)
    log.info("logout user=%s ip=%s", user["username"], user.get("ip"))
    return {"ok": True}


@app.get("/api/auth/me", response_model=UserOut)
def me(user: dict = Depends(current_user)):
    return _out(user)


@app.get("/api/menus", response_model=list[MenuGroup])
def menus(user: dict = Depends(current_user)):
    return load_menus(user["role"])


def run() -> None:
    import uvicorn

    uvicorn.run("app.main:app", host=settings.api_host, port=settings.api_port, log_level="info")


if __name__ == "__main__":
    run()
