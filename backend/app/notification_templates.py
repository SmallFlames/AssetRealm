"""Render the project's HTML mail designs without treating event text as markup."""
from __future__ import annotations

import base64
import html
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "mail_templates"
if not TEMPLATES.exists():
    TEMPLATES = Path(__file__).resolve().parents[1] / "mail_templates"
LOGO = ROOT / "brand" / "AssetRealm_ZB_transparent.png"
if not LOGO.exists():
    LOGO = Path(__file__).resolve().parents[1] / "brand" / "AssetRealm_ZB_transparent.png"
VARIABLE = re.compile(r"{{\s*(\w+)\s*}}")
CONDITIONAL = re.compile(r"<!-- IF (\w+) -->(.*?)<!-- END IF \1 -->", re.S)


def render(kind: str, values: dict, examples: list[dict] | None = None) -> str:
    if kind not in {"alert", "due", "recycle", "todo"}:
        raise ValueError("未知邮件模板")
    template = (TEMPLATES / f"{kind}.html").read_text(encoding="utf-8")
    if kind == "alert":
        template = template.replace("失联告警", "存活告警").replace("服务器失联了", "{{reason_title}}")
    if kind == "todo":
        template = template.replace("这是一条平台级待办，不针对某一台机器，汇总自台账的整体核对结果。", "请核对以下待处理事项，具体资产或地址见事项详情。")
    template = template.replace("去台账页处理", "去通知中心处理").replace("去回收清单处理", "去通知中心处理")
    data = dict(values)
    if kind == "due":
        data.setdefault("expiry_heading", "服务器快到期了")
        data.setdefault("expiry_description", "下面这台机器的使用期限快到了，到期前请确认续期或处置方案。")
        data.setdefault("expiry_status", "剩余")
    data["logo_base64"] = base64.b64encode(LOGO.read_bytes()).decode("ascii")
    if not data.get("action_url"):
        template = re.sub(
            r'<a href="{{action_url}}"[^>]*>.*?</a>',
            '<span style="color:#64748b;font-size:13px;">请登录资界 AssetRealm 通知中心查看</span>',
            template, flags=re.S,
        )
    if kind == "todo":
        data["examples"] = bool(examples)
        start = "<!-- 举例卡片：下面这一整块（含8px间距行）按条数重复，最后一条可省略间距行 -->"
        end = "<!-- 举例卡片重复结束 -->"
        before, block = template.split(start, 1)
        card, after = block.split(end, 1)
        def card_text(example: dict) -> str:
            return VARIABLE.sub(lambda m: html.escape(str(example.get(m.group(1), "—")), quote=True), card)
        template = before + "".join(card_text(example) for example in (examples or [])) + after
    template = CONDITIONAL.sub(lambda m: m.group(2) if data.get(m.group(1)) else "", template)
    return VARIABLE.sub(lambda m: html.escape(str(data.get(m.group(1)) if data.get(m.group(1)) is not None else "—"), quote=True), template)
