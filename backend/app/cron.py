"""crontab 五段表达式：解析、校验，以及"接下来几次会在什么时候"。

`backend/app/scan.py` 与 `backend/app/liveness.py` 的定时配置存的就是这一串
（`scheduled_jobs.cron_expr`，第七十九轮之前扫描那份在 `scan_schedules`）。
这里负责三件事：把不合规则的写法在落库之前挡回去，给出"照这条表达式，接下来三次会是几点"
供页面显示，以及**给排程器算下一次触发**（`app/scheduler.py` 的触发器就是回头调
`next_runs`）。页面预览与真跑起来必须读同一份判据，否则界面上承诺的时刻和实际发的时刻
就是两套。

允许的写法与 Vixie cron（Linux 上 `crontab -e` 那一份）一致的范围：
`*`、单个数字、`a-b`、`*/n`、`a-b/n`，同一栏可用逗号并列。
**不支持 `JAN`/`MON` 这类英文名与 `@daily` 这类别名**——那一档在这里明确拒掉，
免得页面写"每周一"而库里的串写着没人认得的东西。

日期与星期同时限定时的取法也照 Vixie：**任一侧命中即算当天**（并集），
这是 crontab 最反直觉的一条，所以写在这里而不是藏在 if 里。

**"现在几点"只由 `wall_now()` 回答**：它按 `SCHEDULER_TZ` 取那一条时间线的墙上时钟。
生产机常是 UTC，而表达式是按东八区的作息写的（`0 2 * * *` = 凌晨两点），
两者不一致时排程会照样跑、只是跑在它自己的那个点上——错得自洽，比报错更难查。
所以这一只函数是全站唯一的"当前时刻"出处，页面预览与真跑起来的排程都读它。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import settings

# (最小值, 最大值, 页面与报错里怎么称呼这一栏, 越界时补的那半句)
FIELDS = (
    (0, 59, "分", ""),
    (0, 23, "时", ""),
    (1, 31, "日", ""),
    (1, 12, "月", ""),
    (0, 7, "周", "（周日写 0 或 7）"),
)
SHAPE = "写法：* 或 数字 或 起始-结束 或 */步进 或 起始-结束/步进，逗号可并列"
MAX_LOOKAHEAD_DAYS = 1461   # 四年：`29 2 *`（闰日）也要能在预览里排出来，别报"永不触发"
# 与库里 `scheduled_jobs.cron_expr` 的列宽同源（迁移 0038 把它从 32 放宽到 64）。
# 判据挂在这里，是为了让"存得下"与"认得了"是同一道门：超长那一句在 parse() 里就回。
CRON_MAX_LEN = 64


class CronError(ValueError):
    """读不成、或数值越界。消息即给用户看的那句中文，不复述他敲进去的整串。"""


def zone() -> ZoneInfo:
    """`SCHEDULER_TZ` 那条时间线。名字写错就直接抛，不许静默落回 UTC 按另一个作息跑。"""
    try:
        return ZoneInfo(settings.scheduler_tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise CronError(f"排程时区 `{settings.scheduler_tz}` 不可用，请检查 SCHEDULER_TZ") from exc


def wall_now() -> datetime:
    """排程眼里的"现在"：该时区的墙上时钟，去掉 tzinfo 以便直接和五段比。

    返回 naive 是有意的——`CronSpec.matches` 与 `next_runs` 全程按裸日期比较，
    带着 tzinfo 的那一份留给需要跨时区说话的地方（这里没有）。
    """
    return datetime.now(zone()).replace(tzinfo=None)


@dataclass(frozen=True)
class CronSpec:
    text: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]

    @property
    def days_star(self) -> bool:
        return self.days == frozenset(range(1, 32))

    @property
    def weekdays_star(self) -> bool:
        return self.weekdays == frozenset(range(0, 7))

    def day_matches(self, day: date) -> bool:
        """只看"这一天在不在表上"：月、日、周三段判据（时刻另算）。"""
        if day.month not in self.months:
            return False
        # Python 的 weekday() 是周一=0，crontab 的周是周日=0
        dow = (day.weekday() + 1) % 7
        by_month = day.day in self.days
        by_week = dow in self.weekdays
        if self.days_star and self.weekdays_star:
            return True
        if self.days_star:
            return by_week
        if self.weekdays_star:
            return by_month
        return by_month or by_week

    def matches(self, moment: datetime) -> bool:
        return (self.day_matches(moment.date())
                and moment.minute in self.minutes and moment.hour in self.hours)


def _parse_item(item: str, lo: int, hi: int, where: str, hint: str) -> set[int]:
    body, _, step_text = item.partition("/")
    step = 1
    if step_text:
        if not step_text.isdigit():
            raise CronError(f"{where}的步进要写成正整数")
        step = int(step_text)
        if step < 1:
            raise CronError(f"{where}的步进至少是 1")
    if body == "*":
        start, end = lo, hi
    elif "-" in body:
        head, _, tail = body.partition("-")
        if not (head.isdigit() and tail.isdigit()):
            raise CronError(f"{where}的 {SHAPE}")
        start, end = int(head), int(tail)
    elif body.isdigit():
        start = end = int(body)
    else:
        raise CronError(f"{where}的 {SHAPE}")
    for value in (start, end):
        if not lo <= value <= hi:
            raise CronError(f"{where}的数值要在 {lo}~{hi} 之间{hint}")
    if start > end:
        raise CronError(f"{where}的起始要比结束小")
    return set(range(start, end + 1, step))


def _parse_field(raw: str, index: int) -> frozenset[int]:
    lo, hi, name, hint = FIELDS[index]
    where = f"第 {index + 1} 段（{name}）"
    if not raw:
        raise CronError(f"{where}是空的")
    values: set[int] = set()
    for item in raw.split(","):
        item = item.strip()
        if not item:
            raise CronError(f"{where}的逗号前后各要有一段")
        values |= _parse_item(item, lo, hi, where, hint)
    if index == 4 and 7 in values:      # 周日的两写法归一，存进去的集合里只有 0~6
        values.discard(7)
        values.add(0)
    if not values:
        raise CronError(f"{where}没有可用的数值")
    return frozenset(values)


def parse(text: str) -> CronSpec:
    raw = (text or "").strip()
    if not raw:
        raise CronError("定时表达式不能为空")
    parts = raw.split()
    if len(parts) != 5:
        raise CronError("定时表达式要五段：分 时 日 月 周，例如 0 2 * * *")
    normalized = " ".join(parts)      # 归一化：多打几个空格不改存进去的串
    if len(normalized) > CRON_MAX_LEN:
        # 先归一化再量，判的就是真要入库的那一句；不这么排的话，"存不进"会由列宽在
        # 落库那一刻才炸，报错的人拿到的是一句 MySQL 的截断或 1406。
        raise CronError(f"定时表达式最长 {CRON_MAX_LEN} 个字符（现在 {len(normalized)} 个），"
                        f"请把并列的数值合并成区间，例如 1,2,3,4 写 1-4")
    sets = [_parse_field(part, i) for i, part in enumerate(parts)]
    return CronSpec(
        text=normalized,
        minutes=frozenset(sets[0]), hours=frozenset(sets[1]), days=frozenset(sets[2]),
        months=frozenset(sets[3]), weekdays=frozenset(sets[4]),
    )


def next_runs(spec: CronSpec, base: datetime | None = None, count: int = 3) -> list[datetime]:
    """照这条表达式，从 base 之后数下来的 count 个触发时刻（`SCHEDULER_TZ` 的墙上时钟）。

    四年里一次都不命中的写法（`0 0 30 2 *`，二月没有 30 号）返回空列表，由页面明说
    "四年之内没有一次"，不硬凑一个时刻出来。
    """
    now = base or wall_now()
    first_minute = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    runs: list[datetime] = []
    day = first_minute.date()
    for offset in range(MAX_LOOKAHEAD_DAYS):
        moment_day = day + timedelta(days=offset)
        if not spec.day_matches(moment_day):
            continue
        for hour in sorted(spec.hours):
            for minute in sorted(spec.minutes):
                candidate = datetime(moment_day.year, moment_day.month, moment_day.day, hour, minute)
                if candidate >= first_minute:
                    runs.append(candidate)
                    if len(runs) >= count:
                        return runs
    return runs
