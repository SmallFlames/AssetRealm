"""
用户档案批量导入：模板生成 + xlsx 解析 + 整批原子写入。

规则：
  - 仅系统管理员可用（editor/viewer 连模板都不给下）
  - 模板不含口令列；整批初始口令由管理员在导入弹窗里敲一次，只在预检全过后才进 bcrypt
  - 先全量预检，任一行不合格就一行都不写（同一事务）
  - 判重只判登录名：批内与库内都按小写比——表的 utf8mb4_unicode_ci 本就不分大小写，
    应用层若按原样比就会让预检放行、INSERT 撞 1062。存库仍按用户敲的原样
  - 邮箱只判格式，不判重复
  - 停用团队既不出现在模板下拉里，也不接受手敲的名字
"""
from __future__ import annotations

import base64
import datetime as dt
import io
from urllib.parse import quote

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Response
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.datavalidation import DataValidation
from pymysql.err import IntegrityError
from pydantic import BaseModel, ValidationError, field_validator

from . import oplog
from .db import session
from .auth import ROLE_LABEL
from .deps import require_admin
from .logger import get_logger
from .masterdata import ROLES, UserFields

log = get_logger("user_import")

router = APIRouter(tags=["基础数据"])

SHEET = "用户导入"
OPT_SHEET = "选项"
HEADERS = ("登录名", "姓名", "邮箱", "角色", "团队")
MAX_ROWS = 200
LAST_ROW = MAX_ROWS + 1  # 表头占第 1 行，200 条数据落到第 201 行
MAX_BYTES = 2 * 1024 * 1024
# users 表的列宽：MySQL 超长会截成 DataError，报错话术难看，这里按栏位自己挡
LIMITS = {"姓名": 64, "邮箱": 128}

# 角色两写法都收：下拉给的是中文档名，手敲 key 不该被当成错
ROLE_ALIAS: dict[str, str] = {}
for _key in ROLES:
    ROLE_ALIAS[_key.lower()] = _key
    ROLE_ALIAS[ROLE_LABEL[_key].lower()] = _key

TEMPLATE_NOTE = {
    "登录名": "例：zhangsan（字母、数字与 . _ -，2-64 位，不能与系统内已有账号重名）",
    "姓名": "例：张三",
    "邮箱": "例：zhangsan@example.com",
    "角色": "从下拉选择三档之一",
    "团队": "从下拉选择，可留空；已停用的团队不在选项里",
}
TEMPLATE_WIDTH = {"登录名": 24, "姓名": 16, "邮箱": 30, "角色": 16, "团队": 22}


class ImportFile(BaseModel):
    filename: str
    content_b64: str


class ImportRun(ImportFile):
    password: str

    @field_validator("password")
    @classmethod
    def _pwd(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 6:
            raise ValueError("初始密码至少 6 位")
        return v


class ParsedRow:
    """一行 Excel。line 是表里的真实行号（表头占第 1 行）。"""

    def __init__(self, line: int, fields: UserFields, team_id: int | None):
        self.line = line
        self.fields = fields
        self.team_id = team_id


# ---------------------------------------------------------------- 模板


@router.get("/users/import/template")
def download_template(admin: dict = Depends(require_admin)):
    """空白模板：表头 + 下拉 + 悬停示例。示例只挂批注、不写示例行，免得忘了删就导入出一个假账号。"""
    with session() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM teams WHERE status = 1 ORDER BY id")
            teams = [r["name"] for r in cur.fetchall()]

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET
    opts = wb.create_sheet(OPT_SHEET)

    thin = Side(style="thin", color="D8DEE9")
    for i, name in enumerate(HEADERS, start=1):
        cell = ws.cell(row=1, column=i, value=name)
        cell.font = Font(bold=True, color="1F2937")
        cell.fill = PatternFill("solid", fgColor="EEF3FF")
        cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
        cell.alignment = Alignment(horizontal="left", vertical="center")
        cell.comment = Comment(TEMPLATE_NOTE[name], "AssetRealm")
        ws.column_dimensions[get_column_letter(i)].width = TEMPLATE_WIDTH[name]
    ws.row_dimensions[1].height = 22
    ws.freeze_panes = "A2"

    # 登录名整列锁成文本：否则 Excel 会吃掉 0012 的前导零、把像日期的串改写
    for row in range(2, LAST_ROW + 1):
        ws.cell(row=row, column=1).number_format = "@"

    opts["A1"] = "角色"
    for i, key in enumerate(ROLES, start=2):
        opts.cell(row=i, column=1, value=ROLE_LABEL[key])
    opts["B1"] = "团队"
    for i, name in enumerate(teams, start=2):
        opts.cell(row=i, column=2, value=name)
    opts.column_dimensions["A"].width = 18
    opts.column_dimensions["B"].width = 24
    opts.sheet_state = "hidden"

    wb.defined_names["导入角色选项"] = DefinedName(
        "导入角色选项", attr_text=f"'{OPT_SHEET}'!$A$2:$A${len(ROLES) + 1}"
    )
    role_dv = DataValidation(type="list", formula1="=导入角色选项", allow_blank=False)
    role_dv.errorTitle = "角色不合法"
    role_dv.error = "请从下拉里选一个角色"
    ws.add_data_validation(role_dv)
    role_dv.add(f"D2:D{LAST_ROW}")

    # 一个启用团队都没有时不挂验证：空来源会让 Excel 报"序列源无效"
    if teams:
        wb.defined_names["导入团队选项"] = DefinedName(
            "导入团队选项", attr_text=f"'{OPT_SHEET}'!$B$2:$B${len(teams) + 1}"
        )
        team_dv = DataValidation(type="list", formula1="=导入团队选项", allow_blank=True)
        team_dv.errorTitle = "团队不合法"
        team_dv.error = "请从下拉里选一个团队，或留空"
        ws.add_data_validation(team_dv)
        team_dv.add(f"E2:E{LAST_ROW}")

    buf = io.BytesIO()
    wb.save(buf)
    fname = f"AssetRealm_用户导入模板_{dt.datetime.now():%Y%m%d}.xlsx"
    # 这份文件马上就要离开平台，和导出那两只是一类事：记下"谁在什么时候取走了空白模板"，
    # 内容本身不进审计（那是空表，抄进去只是把列名再存一份）。
    # 没有业务事务可搭（这接口一行都不写库），所以走 `write()`：留痕写不上不影响文件到手。
    oplog.write(event_type="platform_op", object_type="user", action="download",
                field="导入模板", new="空白模板（用户档案）", user=admin)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"user_import_template.xlsx\"; "
                f"filename*=UTF-8''{quote(fname)}"
            )
        },
    )


# ---------------------------------------------------------------- 解析


def _load_sheet(content: bytes):
    if len(content) > MAX_BYTES:
        raise HTTPException(status_code=422, detail="文件过大（超过 2 MB），请拆分后再导入")
    try:
        wb = load_workbook(io.BytesIO(content), data_only=True)
    except Exception:
        raise HTTPException(status_code=422, detail="读不出这个文件，请用下载的模板另存为 .xlsx") from None
    if SHEET not in wb.sheetnames:
        raise HTTPException(status_code=422, detail=f"找不到「{SHEET}」工作表，请用下载的模板")
    return wb[SHEET]


def _header_columns(ws) -> dict[str, int]:
    """按表头名认列：多余列忽略，缺必需列就整份拒——静默忽略一列等于静默丢一整栏数据。"""
    cols: dict[str, int] = {}
    for idx, cell in enumerate(ws[1], start=1):
        text = str(cell.value).strip() if cell.value is not None else ""
        if text in HEADERS and text not in cols:
            cols[text] = idx
    missing = [name for name in HEADERS if name not in cols]
    if missing:
        raise HTTPException(status_code=422, detail=f"缺『{missing[0]}』这一列，请用下载的模板")
    return cols


def _text(value) -> tuple[str, bool]:
    """数值/日期格不猜：猜成字符串就是拿 45000 当生日、把 0012 存成 12。"""
    if value is None:
        return "", True
    if isinstance(value, str):
        return value.strip(), True
    return "", False


def _data_rows(ws, cols: dict[str, int]) -> list[tuple[int, dict[str, str], set[str]]]:
    """返回 (行号, 各列文本, 非文本格的栏名)。表尾连续空行忽略，中间空行算错——那通常是删行没删干净。"""
    raw: list[tuple[int, dict[str, str], set[str]]] = []
    for line in range(2, ws.max_row + 1):
        values: dict[str, str] = {}
        bad: set[str] = set()
        for header, idx in cols.items():
            text, ok = _text(ws.cell(row=line, column=idx).value)
            values[header] = text
            if not ok:
                bad.add(header)
        raw.append((line, values, bad))
    while raw and not any(raw[-1][1].values()) and not raw[-1][2]:
        raw.pop()
    if not raw:
        raise HTTPException(status_code=422, detail="模板为空，请确认表格数据")
    if len(raw) > MAX_ROWS:
        raise HTTPException(status_code=422, detail=f"一次最多导入 {MAX_ROWS} 人，当前 {len(raw)} 行")
    return raw


def _cell_errors(bad: set[str]) -> list[str]:
    return [f"『{header}』这一格不是文本（像是数字或日期），请改成文本格式" for header in HEADERS if header in bad]


def _row_fields(values: dict[str, str], bad: set[str]) -> tuple[UserFields | None, list[str]]:
    """四项判据复用 masterdata.UserFields：同一只裁判，导入页不会和新建页说两套话。
    空格单独先挡——空着的登录名不该收到一句"仅允许字母数字"。
    有非文本格时整行不猜：那一格读出来是空的，叠加一堆判据只会误导。"""
    if bad:
        return None, []
    errors: list[str] = []
    for header, label in (("登录名", "登录名不能为空"), ("姓名", "姓名不能为空"), ("邮箱", "邮箱不能为空")):
        if not values[header]:
            errors.append(label)
    role_text = values["角色"]
    if not role_text:
        errors.append("角色不能为空")
    elif role_text.lower() not in ROLE_ALIAS:
        errors.append(f"角色『{role_text}』认不出来，请从下拉里选")
    if errors:
        return None, errors
    try:
        fields = UserFields(
            username=values["登录名"],
            display_name=values["姓名"],
            email=values["邮箱"],
            role=ROLE_ALIAS[role_text.lower()],
        )
    except ValidationError as exc:
        errors.extend(str(e["msg"]).removeprefix("Value error, ") for e in exc.errors())
        return None, errors
    for header, value in (("姓名", fields.display_name), ("邮箱", fields.email)):
        if len(value) > LIMITS[header]:
            errors.append(f"{header}过长（最多 {LIMITS[header]} 字符）")
    if not errors:
        return fields, []
    return None, errors


def _parse(content: bytes) -> list[tuple[int, dict[str, str], set[str]]]:
    ws = _load_sheet(content)
    return _data_rows(ws, _header_columns(ws))


def _check_database(cur, parsed) -> tuple[list[ParsedRow], list[dict]]:
    """库内判重 + 团队核对。只判登录名，邮箱不判重——两账号共用信箱时告警两边都发。"""
    cur.execute("SELECT id, name, status FROM teams")
    teams: dict[str, dict] = {}
    for row in cur.fetchall():
        teams[str(row["name"]).lower()] = row
    cur.execute("SELECT LOWER(username) AS u FROM users")
    taken = {row["u"] for row in cur.fetchall()}

    rows: list[ParsedRow] = []
    errors: list[dict] = []
    seen: dict[str, int] = {}
    for line, values, bad in parsed:
        if not any(values.values()) and not bad:
            errors.append({"line": line, "message": "整行为空"})
            continue
        fields, field_errors = _row_fields(values, bad)
        row_errors = _cell_errors(bad) + field_errors
        if fields is not None:
            key = fields.username.lower()
            if key in seen:
                row_errors.append(f"登录名与第 {seen[key]} 行重复")
            elif key in taken:
                row_errors.append("登录名已存在于系统")
            else:
                seen[key] = line
        team_text = values["团队"]
        team_id: int | None = None
        if team_text:
            hit = teams.get(team_text.lower())
            if hit is None:
                row_errors.append(f"团队「{team_text}」不存在")
            elif not hit["status"]:
                row_errors.append(f"团队「{team_text}」已停用，请先启用或换一条")
            else:
                team_id = hit["id"]
        if row_errors:
            errors.append({"line": line, "message": "；".join(row_errors)})
        elif fields is not None:
            rows.append(ParsedRow(line, fields, team_id))
    return rows, errors


def _report(content: bytes) -> tuple[list[ParsedRow], dict]:
    parsed = _parse(content)
    with session() as conn:
        with conn.cursor() as cur:
            rows, errors = _check_database(cur, parsed)
    return rows, {"ok": not errors, "count": len(rows), "errors": errors}


# ---------------------------------------------------------------- 接口


@router.post("/users/import/validate")
def validate_import(req: ImportFile, admin: dict = Depends(require_admin)):
    """选完文件就调这一只：只预检，一行都不写。"""
    content = _decode(req)
    _, report = _report(content)
    # 预检不动库里一行，但它是一次真的用户动作，动的还是**一份要进库的名单**：
    # 时间线要能说出"某人拿一张表来问过行不行、问出来的结论是什么"。
    # 成没成走 `detail.result`（`oplog.result_detail`），不靠「通过 / 未通过」那两个字；
    # 错在哪几行不进审计——那是页面当场给完就丢的临时清单，抄一份就是第二份真值。
    oplog.write(event_type="platform_op", object_type="user", action="validate",
                field="导入预检", user=admin,
                new=(f"可导入 {report['count']} 行" if report["ok"]
                     else f"未通过，{len(report['errors'])} 行有问题"),
                detail=oplog.result_detail(report["ok"]))
    return report


@router.post("/users/import")
def run_import(req: ImportRun, admin: dict = Depends(require_admin)):
    """确认批量新建：重跑预检（可能有人刚建了同名），全过才落库，一整批同一事务。"""
    content = _decode(req)
    rows, report = _report(content)
    if not report["ok"]:
        return report

    password = req.password
    with session() as conn:
        with conn.cursor() as cur:
            try:
                for row in rows:
                    pwd_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
                    cur.execute(
                        "INSERT INTO users (username, display_name, email, password_hash, role, team_id, status) "
                        "VALUES (%s, %s, %s, %s, %s, %s, 1)",
                        (
                            row.fields.username,
                            row.fields.display_name,
                            row.fields.email,
                            pwd_hash,
                            row.fields.role,
                            row.team_id,
                        ),
                    )
                    # 一人一行，整批共用请求那把批次号：时间线读成"某人在 14:02 导入了这 12 个账号"，
                    # 逐行的动作档位是「批量导入」，与新单建的那档分开。口令不进审计。
                    oplog.insert(cur, event_type="platform_op", object_type="user",
                                 action="import", field="账号记录", new="已创建",
                                 user=admin, ref=cur.lastrowid, label=row.fields.username,
                                 detail={"姓名": row.fields.display_name,
                                         "角色": ROLE_LABEL.get(row.fields.role, row.fields.role)})
            except IntegrityError:
                # 预检与写入之间被人抢了同名：整批回滚，一行都不留
                raise HTTPException(status_code=409, detail="登录名已被占用，整批未写入，请重新校验") from None
    log.info("users_batch_imported count=%s by=%s", len(rows), admin["username"])
    return {"ok": True, "count": len(rows), "errors": []}


def _decode(req: ImportFile) -> bytes:
    if not req.filename.strip().lower().endswith(".xlsx"):
        raise HTTPException(status_code=422, detail="请选 .xlsx 的 Excel 文件，模板下载下来就是这个格式")
    try:
        return base64.b64decode(req.content_b64, validate=True)
    except Exception:
        raise HTTPException(status_code=422, detail="文件内容读不出来，请重新选择") from None
