"""按需检查公开仓库的最新正式版。每个 API 进程共享检查结果。"""
import asyncio
import math
import os
import re
import time
from typing import Literal

import httpx
from pydantic import BaseModel

from . import __version__
from .logger import get_logger

log = get_logger("updates")
RELEASE_API = "https://api.github.com/repos/SmallFlames/AssetRealm/releases/latest"
CHECK_INTERVAL = 6 * 3600
RETRY_INTERVAL = 15 * 60
_STABLE = re.compile(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


class VersionInfo(BaseModel):
    current: str = __version__
    latest_tag: str | None = None
    update_available: bool = False
    status: Literal["ok", "no_release", "unavailable", "disabled"]
    check_after_seconds: int | None = None


def _number(tag: str) -> tuple[int, ...]:
    match = _STABLE.fullmatch(tag)
    if not match:
        raise ValueError("Invalid stable release tag")
    return tuple(map(int, match.groups()))


async def _fetch() -> VersionInfo:
    # 代理配置、证书加载和外部网络请求都不能阻塞 API 的事件循环。
    response = await asyncio.to_thread(
        httpx.get, RELEASE_API, headers={"Accept": "application/vnd.github+json"}, timeout=4.0
    )
    if response.status_code == 404:
        return VersionInfo(status="no_release")
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or not isinstance(data.get("tag_name"), str):
        raise ValueError("Invalid release response")
    tag = data["tag_name"]
    if data.get("draft") or data.get("prerelease") or not _STABLE.fullmatch(tag):
        return VersionInfo(status="no_release")
    return VersionInfo(status="ok", latest_tag=tag, update_available=_number(tag) > _number(__version__))


_lock = asyncio.Lock()
_cached: VersionInfo | None = None
_expires = 0.0


async def check_version() -> VersionInfo:
    global _cached, _expires
    if os.getenv("ASSETREALM_UPDATE_CHECK", "1").strip().lower() in {"0", "false", "off", "no"}:
        return VersionInfo(status="disabled")
    async with _lock:
        now = time.monotonic()
        if _cached is None or now >= _expires:
            try:
                _cached = await asyncio.wait_for(_fetch(), timeout=10)
            except (httpx.HTTPError, asyncio.TimeoutError, ValueError) as exc:
                log.warning("release_check_failed error=%s", type(exc).__name__)
                _cached = VersionInfo(status="unavailable")
            remaining = RETRY_INTERVAL if _cached.status == "unavailable" else CHECK_INTERVAL
            _expires = time.monotonic() + remaining
        else:
            remaining = max(1, math.ceil(_expires - now))
        return _cached.model_copy(update={"check_after_seconds": remaining})
