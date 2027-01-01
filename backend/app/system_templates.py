"""虚拟机系统模板登记；仅维护平台记录，不操作 PVE。"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from pymysql.err import IntegrityError

from . import oplog
from .db import session
from .deps import current_user

router = APIRouter(tags=["系统模板"])
_SELECT = ("SELECT t.id, t.source_host_id, h.name AS source_name, t.os, t.vmid, "
           "t.size, t.enabled FROM system_templates t JOIN pve_hosts h ON h.id=t.source_host_id ")


class TemplateIn(BaseModel):
    source_host_id: int = Field(gt=0)
    os: str = Field(min_length=1, max_length=50)
    vmid: int = Field(ge=100, le=999999999)
    size: int = Field(ge=1, le=2147483647)
    enabled: bool = True

    @field_validator("os", mode="before")
    @classmethod
    def clean_os(cls, value):
        return value.strip() if isinstance(value, str) else value


class TemplateEnabledIn(BaseModel):
    enabled: bool


class TemplateOut(TemplateIn):
    id: int
    source_name: str


def _get(cur, template_id: int, *, lock: bool = False) -> dict:
    cur.execute(_SELECT + "WHERE t.id=%s" + (" FOR UPDATE" if lock else ""), (template_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="系统模板不存在")
    return row


def _host(cur, host_id: int) -> None:
    # 与删除数据源互斥，避免校验之后来源被并发删除。
    cur.execute("SELECT id FROM pve_hosts WHERE id=%s FOR UPDATE", (host_id,))
    if not cur.fetchone():
        raise HTTPException(status_code=422, detail="所选数据源不存在")


def _conflict(exc: IntegrityError) -> HTTPException:
    if exc.args and exc.args[0] == 1062:
        return HTTPException(status_code=409, detail="该数据源已有相同操作系统或模板 VMID")
    raise exc


def _audit(cur, user: dict, action: str, row: dict, old=None, new=None) -> None:
    def fmt(value):
        return json.dumps(value, ensure_ascii=False, default=str) if value is not None else None
    oplog.insert(cur, event_type="platform_op", object_type="platform", action=action,
                 field="系统模板", ref=row["id"], label=f"{row['source_name']} / {row['os']}",
                 old=fmt(old), new=fmt(new), user=user)


@router.get("/system-templates", response_model=list[TemplateOut])
def list_templates(user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute(_SELECT + "ORDER BY t.id")
            return cur.fetchall()


@router.post("/system-templates", response_model=TemplateOut)
def create_template(req: TemplateIn, user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            _host(cur, req.source_host_id)
            try:
                cur.execute("INSERT INTO system_templates (source_host_id, os, vmid, size, enabled) "
                            "VALUES (%s,%s,%s,%s,%s)",
                            (req.source_host_id, req.os, req.vmid, req.size, req.enabled))
            except IntegrityError as exc:
                raise _conflict(exc) from None
            row = _get(cur, cur.lastrowid)
            _audit(cur, user, "create", row, new=row)
            return row


@router.put("/system-templates/{template_id}", response_model=TemplateOut)
def update_template(template_id: int, req: TemplateIn, user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            before = _get(cur, template_id, lock=True)
            _host(cur, req.source_host_id)
            try:
                cur.execute("UPDATE system_templates SET source_host_id=%s, os=%s, vmid=%s, "
                            "size=%s, enabled=%s WHERE id=%s",
                            (req.source_host_id, req.os, req.vmid, req.size, req.enabled, template_id))
            except IntegrityError as exc:
                raise _conflict(exc) from None
            row = _get(cur, template_id)
            if before != row:
                _audit(cur, user, "update", row, old=before, new=row)
            return row


@router.patch("/system-templates/{template_id}", response_model=TemplateOut)
def toggle_template(template_id: int, req: TemplateEnabledIn, user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            before = _get(cur, template_id, lock=True)
            cur.execute("UPDATE system_templates SET enabled=%s WHERE id=%s", (req.enabled, template_id))
            row = _get(cur, template_id)
            if bool(before["enabled"]) != req.enabled:
                _audit(cur, user, "update", row, old=before, new=row)
            return row


@router.delete("/system-templates/{template_id}")
def delete_template(template_id: int, user: dict = Depends(current_user)):
    with session() as conn:
        with conn.cursor() as cur:
            before = _get(cur, template_id, lock=True)
            try:
                cur.execute("DELETE FROM system_templates WHERE id=%s", (template_id,))
            except IntegrityError as exc:
                if exc.args and exc.args[0] == 1451:
                    raise HTTPException(status_code=409, detail="该系统模板仍被其他记录引用，请先停用") from None
                raise
            _audit(cur, user, "delete", before, old=before)
            return {"ok": True}
