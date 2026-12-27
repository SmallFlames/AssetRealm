"""统一日志：控制台 + 滚动文件（backend/logs/assetrealm.log）。

日志格式固定为 `时间 | 级别 | 模块 | batch=xxx | 消息`。`batch` 取自请求级/任务级关联 ID
（见 `oplog.new_batch()`），用来把同一次 HTTP 请求或同一轮调度触发的多条日志行串回一起；
不在请求/任务上下文里的日志（模块加载期、CLI 工具）该字段固定输出 `-`。

写消息时统一用英文 key=value 列关键字段（如 `job=sync node=pve01`），不写因果解释句——
解释放进代码注释或函数 docstring，日志只记"发生了什么"。
"""
import logging
import sys
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
LOG_DIR.mkdir(exist_ok=True)
LOG_FILE = LOG_DIR / "assetrealm.log"

_FMT = "%(asctime)s | %(levelname)-7s | %(name)-16s | batch=%(batch)s | %(message)s"
_configured = False

# 当前请求/任务的批次号。HTTP 路径由 `deps.current_user` 在请求开始时写入；
# 非 HTTP 路径（排程 tick、迁移脚本等）按需自行调用 `set_batch()`。
_batch_ctx: ContextVar[str] = ContextVar("log_batch", default="-")


def set_batch(batch: str | None) -> None:
    """把当前上下文的批次号写进去，之后同一上下文里的所有日志行都会带上它。"""
    _batch_ctx.set(batch or "-")


def current_batch() -> str:
    return _batch_ctx.get()


class _BatchFilter(logging.Filter):
    """把 contextvar 里的批次号搬进每条 LogRecord，供 `_FMT` 里的 %(batch)s 取用。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.batch = _batch_ctx.get()
        return True


def setup_logging(level: int = logging.INFO) -> None:
    global _configured
    if _configured:
        return
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    batch_filter = _BatchFilter()

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter(_FMT))
    console.addFilter(batch_filter)
    root.addHandler(console)

    fileh = RotatingFileHandler(
        LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    fileh.setFormatter(logging.Formatter(_FMT))
    fileh.addFilter(batch_filter)
    root.addHandler(fileh)

    _configured = True


def get_logger(name: str) -> logging.Logger:
    setup_logging()
    return logging.getLogger(name)
