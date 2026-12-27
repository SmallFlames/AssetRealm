"""主机凭据的对称加解密：Fernet，密钥只认 PVE_ENC_KEY。

口径：
  - 库里的 password_enc 只有密文；接口既不回密文也不回明文
  - 密钥缺失只影响主机凭据相关功能，其余模块照常启动
  - 换密钥必须重加密存量密文，这里不做旧密钥兼容
  - 邮件发件人凭证走同一把钥匙，所以要能把报错换成邮件的说法（no_key / mismatch 两个入参）
"""
from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

from .config import settings

# 报错文案要能直接展示，又不能泄露密钥本身
NO_KEY = "服务端未配置 PVE_ENC_KEY，无法保存或校验主机密码"
BAD_KEY = "PVE_ENC_KEY 不是合法的 Fernet 密钥，请检查配置"
KEY_MISMATCH = "主机密码解密失败，当前 PVE_ENC_KEY 与库中密文不匹配"


def _box(no_key: str = NO_KEY) -> Fernet:
    key = (settings.pve_enc_key or "").strip()
    if not key:
        raise HTTPException(status_code=503, detail=no_key)
    try:
        return Fernet(key.encode())
    except (ValueError, TypeError):
        raise HTTPException(status_code=500, detail=BAD_KEY) from None


def encrypt_password(plain: str, *, no_key: str = NO_KEY) -> str:
    return _box(no_key).encrypt(plain.encode()).decode()


def decrypt_password(cipher: str, *, no_key: str = NO_KEY,
                     mismatch: str = KEY_MISMATCH) -> str:
    try:
        return _box(no_key).decrypt(cipher.encode()).decode()
    except InvalidToken:
        raise HTTPException(status_code=500, detail=mismatch) from None
