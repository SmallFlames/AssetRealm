"""鉴权与角色契约：口令哈希、JWT 签发与校验、角色显示名。

`ROLE_LABEL` 放在这一只最底层的模块里是有原因的：写侧 `oplog` 要把角色中文写进留痕，
`deps` 要用它做门禁提示，`main` 与 `masterdata` 要把它发给前端。原来它长在 `deps`，
而 `deps` 现在要能写留痕（令牌过期那一行）——两处都在顶层 import 就成环了。
角色枚举属于"鉴权说什么"，不属于"谁可以进门"，所以它搬到这里，三个读点各改一句 import。
"""
from __future__ import annotations

import datetime as dt
import secrets

import bcrypt
import jwt

from .config import settings
from .logger import get_logger

log = get_logger("auth")

# 枚举值（admin/editor/viewer）是接口契约，中文显示名可随口径调整
ROLE_LABEL = {"admin": "系统管理员", "editor": "资产登记人", "viewer": "审计查看者"}

# 未配置密钥时用进程级随机密钥（重启后旧 token 失效，仅限开发）
_SECRET = settings.jwt_secret or secrets.token_hex(32)
_ALG = "HS256"
if not settings.jwt_secret:
    log.warning("jwt_secret_not_set action=generated_temporary_key note=invalidates_tokens_on_restart "
               "hint=set_JWT_SECRET_in_production")


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode(), hashed.encode())
    except (ValueError, TypeError):
        return False


def create_token(username: str, role: str) -> tuple[str, dt.datetime]:
    now = dt.datetime.now(dt.timezone.utc)
    exp = now + dt.timedelta(minutes=settings.jwt_expire_minutes)
    payload = {"sub": username, "role": role, "iat": now, "exp": exp}
    token = jwt.encode(payload, _SECRET, algorithm=_ALG)
    return token, exp


def token_state(token: str) -> tuple[str, dict]:
    """这只令牌还能不能用、是谁的：`(state, payload)`，state 三档。

    · `ok`——签名与有效期都过，payload 就是授权用的那本。
    · `expired`——签名对、只是过期了。payload 里 `sub` 仍然可信（签名验过了），
      留痕那一行认的就是这个 `sub`。
    · `invalid`——签名都不成立（伪造、换了密钥、乱码）。payload 给空字典：
      没验签的那本 payload 说"这是 admin"一个字都不该信，也不该往库里写——
      那种请求一行留痕都没有，前端拿到的还是原来那一句 401。

    这一只与第九十四轮之前那只 `decode_token` 的分别只有"把过期单独分出来"这一件事：
    旧的那只把 `ExpiredSignatureError` 与其它 `PyJWTError` 收进同一支 except，
    过期与伪造就成了同一句话——那样令牌过期这一路连"是谁的会话断了"都说不出来。
    """
    try:
        return "ok", jwt.decode(token, _SECRET, algorithms=[_ALG])
    except jwt.ExpiredSignatureError:
        # 签名其实是验过的，只是 exp 不过。重新解一次拿 payload：这一次关掉验签与验期，
        # 只是为了取回 `sub` 去写那一行留痕——绝不当它是有权限的。
        payload = jwt.decode(token, options={"verify_signature": False, "verify_exp": False})
        return "expired", payload
    except jwt.PyJWTError as e:
        log.debug("token_invalid err=%s", e)
        return "invalid", {}
