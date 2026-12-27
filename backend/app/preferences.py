"""
用户偏好接口：只影响本人界面的呈现方式（台账列显隐、主题与风格）。

规则：
  - 归属只认 token：user_id 一律取自当前登录账号，请求体里没有这个字段，
    传了会因 extra="forbid" 直接 422——不静默忽略，免得日后有人以为能代改
  - 维度白名单：只有 PREF_KEYS 里登记过的 key 能写，未登记的 422
  - 值只校验形状不校验语义：列的内部 id 认不认得是前端的事（它按自己的 COLUMNS 做交集），
    后端加一栏不必跟着发迁移，两边不互为发布依赖
  - 进审计，但只记"改了哪几个维度"这一句：第九十三轮这条原本写的是"不进审计"（高频低价值，
    怕淹掉真变更），第九十四轮他一句「每个用户的每个操作都要进入审计」把这条推翻了。
    一次请求改几个维度就写几行，共用请求那把批次号，页面读成一次操作；
    具体勾了哪几栏不进审计——那是一份本人界面状态，库里 `value_json` 已经是它的答案，
    抄进审计就是第二份真值（与邮件不存正文同一条理由）
  - 删除用户即清掉偏好：外键 ON DELETE CASCADE，与 notifications 同一做法
"""
from __future__ import annotations

import json
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, field_validator

from . import oplog
from .db import session
from .deps import current_user
from .logger import get_logger

log = get_logger("prefs")

router = APIRouter(tags=["用户偏好"])

# 认得的偏好维度。新增维度在这里登记一次即可，值形状跟着 _check_value 分一支
PREF_KEYS = ("ledger.columns", "ui.theme")
# 留痕里那一栏给中文看的说法。只审计用，页面不读它（界面上的名字是前端自己写的）
PREF_LABEL = {"ledger.columns": "台账列显示", "ui.theme": "界面主题"}
# 一次请求最多写几个维度、单个维度多大：这是个能写库的接口，不封顶迟早被人塞进几 MB
_MAX_KEYS_PER_REQ = 8
_MAX_VALUE_BYTES = 2048
# 一栏一个字符串，台账满打满算也没有四十栏
_MAX_LIST_ITEMS = 40
# ui.theme 单个取值的长度封顶（枚举 id 都是几个字母的短串）
_UI_VALUE_MAX = 24
# 内部 id 的口径：小写字母开头的 snake_case，长度封顶。存进库的是这个而不是中文栏名，
# 栏位显示名将来改名（本项目已有先例）不会把用户的勾选冲掉
_ITEM_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def _check_columns(value: Any) -> None:
    """ledger.columns：{"hidden": [...], "shown": [...]}，别的一律不收。

    两份清单按栏位的默认可见性分工（默认摊开的记 hidden、默认收着的记 shown），
    所以升级前只有 hidden 的老行仍是合法值。哪一栏属于哪种默认是前端的事，
    后端只认形状——它不复制一份栏位表，两边就不互为发布依赖。
    """
    if not isinstance(value, dict):
        raise HTTPException(status_code=422, detail="列显示偏好的格式不对，应为 {hidden: [...], shown: [...] }")
    if set(value) - {"hidden", "shown"}:
        raise HTTPException(status_code=422, detail="列显示偏好里有多余的字段")
    for name in ("hidden", "shown"):
        items = value.get(name)
        if items is None:
            continue
        if not isinstance(items, list):
            raise HTTPException(status_code=422, detail=f"列显示偏好里的 {name} 应为列表")
        if len(items) > _MAX_LIST_ITEMS:
            raise HTTPException(status_code=422, detail=f"列显示偏好里 {name} 最多 {_MAX_LIST_ITEMS} 项")
        for item in items:
            if not isinstance(item, str) or not _ITEM_RE.match(item):
                raise HTTPException(status_code=422, detail="列的内部名不合法")


def _check_ui_theme(value: Any) -> None:
    """ui.theme：{"mode": "system", "accent": "blue", "font": "auto", ...}，键值只认形状不认语义。

    哪些键存在、每个键有哪些取值是前端那份 ACCENTS/FONTS/RADII 清单的事——
    后端不复制枚举表，前端加一档颜色/一档密度就不用等这边发版，与 ledger.columns 同一口径。
    """
    if not isinstance(value, dict):
        raise HTTPException(status_code=422, detail="主题偏好的格式不对，应为键值对象")
    if len(value) > 6:
        raise HTTPException(status_code=422, detail="主题偏好的键太多")
    for k, v in value.items():
        if not isinstance(k, str) or not _ITEM_RE.match(k):
            raise HTTPException(status_code=422, detail="主题偏好的键名不合法")
        if not isinstance(v, str) or not v or len(v) > _UI_VALUE_MAX:
            raise HTTPException(status_code=422, detail=f"主题偏好里 {k} 的取值不合法")


def _check_value(key: str, value: Any) -> None:
    if key == "ledger.columns":
        _check_columns(value)
        return
    if key == "ui.theme":
        _check_ui_theme(value)
        return
    raise HTTPException(status_code=422, detail=f"暂不支持的偏好维度：{key}")


class PrefsIn(BaseModel):
    """整体覆盖请求里出现的那些维度；没出现的维度不动。"""
    model_config = ConfigDict(extra="forbid")

    prefs: dict[str, Any]

    @field_validator("prefs")
    @classmethod
    def _cap(cls, v: dict[str, Any]) -> dict[str, Any]:
        if len(v) > _MAX_KEYS_PER_REQ:
            raise ValueError(f"一次最多提交 {_MAX_KEYS_PER_REQ} 个偏好维度")
        return v


@router.get("/me/preferences")
def get_preferences(user: dict = Depends(current_user)) -> dict[str, Any]:
    """返回该用户已存过的维度；从没配过的维度不在结果里，前端按默认全显示处理。"""
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pref_key, value_json FROM user_preferences WHERE user_id = %s",
                        (user["id"],))
            rows = cur.fetchall()
    out: dict[str, Any] = {}
    for row in rows:
        raw = row["value_json"]
        try:
            # JSON 列经 PyMySQL 取回来是字符串；坏行不该让整个偏好接口 500，
            # 认不出的就当没配过（前端回退全显示），也不去动库里的历史值
            out[row["pref_key"]] = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
        except (ValueError, TypeError):
            log.warning("preference_row_parse_failed user=%s key=%s", user["username"], row["pref_key"])
    return out


@router.put("/me/preferences")
def put_preferences(req: PrefsIn, user: dict = Depends(current_user)) -> dict[str, Any]:
    with session() as conn:
        with conn.cursor() as cur:
            for key, value in req.prefs.items():
                if key not in PREF_KEYS:
                    raise HTTPException(status_code=422, detail=f"暂不支持的偏好维度：{key}")
                if len(json.dumps(value, ensure_ascii=False).encode()) > _MAX_VALUE_BYTES:
                    raise HTTPException(status_code=422, detail=f"偏好内容过大（{key}）")
                _check_value(key, value)
                cur.execute(
                    "INSERT INTO user_preferences (user_id, pref_key, value_json) "
                    "VALUES (%s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE value_json = VALUES(value_json)",
                    (user["id"], key, json.dumps(value, ensure_ascii=False)),
                )
                # 一个维度一行，同一次保存共用请求那把批次号（第九十三轮那条规矩）：
                # 同时改「台账列显示 + 界面主题」在页面上读成一个人的一次操作。
                # 留痕与那次 upsert 同事务——不许出现"偏好改了、审计里没有"。
                # 值本身不进审计：库里那一行 `value_json` 就是它的答案，抄一份是第二份真值。
                oplog.insert(cur, event_type="platform_op", object_type="user",
                             action="update", field="个人偏好",
                             new=PREF_LABEL.get(key, key), user=user,
                             ref=user["id"], label=user["username"])
        log.info("preferences_saved user=%s keys=%s", user["username"], ",".join(req.prefs))
    return get_preferences(user)
