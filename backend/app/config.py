"""应用配置：从 .env / 环境变量读取。"""
import os
import re
from dataclasses import dataclass, field

os.environ.setdefault("PYTHONUTF8", "1")

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# SET time_zone 只接受 '+HH:MM' / '-HH:MM' / 名称形式，拼进 SQL 前先校验
_TZ_PATTERN = re.compile(r"^[+-]\d{1,2}:\d{2}$|^[A-Za-z][A-Za-z0-9_/+-]*$")


def _safe_tz(raw: str) -> str:
    return raw if _TZ_PATTERN.match(raw) else "+08:00"


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Settings:
    db_host: str = field(default_factory=lambda: os.getenv("DB_HOST", "127.0.0.1"))
    db_port: int = field(default_factory=lambda: _int("DB_PORT", 3306))
    db_user: str = field(default_factory=lambda: os.getenv("DB_USER", "root"))
    db_password: str = field(default_factory=lambda: os.getenv("DB_PASSWORD", ""))
    db_name: str = field(default_factory=lambda: os.getenv("DB_NAME", "assetrealm"))
    # MySQL 服务器 system_time_zone 通常是 UTC，DATETIME DEFAULT CURRENT_TIMESTAMP
    # 会写成 UTC；连接层强制会话时区，保证落库时间就是本地时间。
    db_tz: str = field(default_factory=lambda: _safe_tz(os.getenv("DB_TZ", "+08:00")))
    # 握手一次要几百毫秒，连接必须复用；这是进程内的连接上限
    db_pool_size: int = field(default_factory=lambda: _int("DB_POOL_SIZE", 8))

    api_host: str = field(default_factory=lambda: os.getenv("API_HOST", "127.0.0.1"))
    api_port: int = field(default_factory=lambda: _int("API_PORT", 8000))

    admin_user: str = field(default_factory=lambda: os.getenv("ADMIN_USER", "admin"))
    admin_password: str = field(default_factory=lambda: os.getenv("ADMIN_PASSWORD", "change-me-admin"))
    admin_display_name: str = field(default_factory=lambda: os.getenv("ADMIN_DISPLAY", "系统管理员"))
    admin_email: str = field(default_factory=lambda: os.getenv("ADMIN_EMAIL", "admin@example.invalid"))
    # 内置团队：固定在团队清单第一行，VM 数量统计为全量，不可停用/删除
    builtin_team: str = field(default_factory=lambda: os.getenv("BUILTIN_TEAM", "系统管理组"))

    pve_enc_key: str = field(default_factory=lambda: os.getenv("PVE_ENC_KEY", ""))

    # 硬件采集（SSH）：型号与网口速率不在 PVE 只读 API 里，只能登录主机读 sysfs。
    # 这是一条会连真实生产机的通道，所以留一个总开关，出事时不用改代码就能关掉。
    ssh_enabled: bool = field(
        default_factory=lambda: os.getenv("SSH_ENABLED", "1").strip().lower()
        not in ("0", "false", "off", "no"))
    # 主机密钥指纹，格式 "地址=指纹,地址=指纹"（指纹的冒号与大小写都无所谓）。
    # 第一百零九轮起这一份只喂给迁移 0052 的种子：把老库里已经信了的那几枚原样搬进
    # `pve_hosts.ssh_host_key_fp`，此后采集读的是那一栏，不是这里。新库没有它也无妨——
    # 接入数据源时会握手建档。
    ssh_host_keys_raw: str = field(default_factory=lambda: os.getenv("SSH_HOST_KEYS", ""))
    ssh_port: int = field(default_factory=lambda: _int("SSH_PORT", 22))

    # 排程按哪个时区的墙上时钟走。`app/cron.py` 的"接下来几次"预览与排程进程发的时刻都读这一处。
    # 生产机常是 UTC：那时库里写 `0 2 * * *` 会在北京 10 点发，而页面那句预览是同一台机器算的，
    # 会跟着一起错得自洽——所以时区必须在这里钉死，不跟操作系统走。
    scheduler_tz: str = field(default_factory=lambda: os.getenv("SCHEDULER_TZ", "Asia/Shanghai"))

    @property
    def ssh_host_keys(self) -> dict[str, str]:
        """`SSH_HOST_KEYS` → {地址: 归一化后的十六进制指纹}。写歪了的条目直接丢掉。"""
        out: dict[str, str] = {}
        for pair in self.ssh_host_keys_raw.split(","):
            addr, _, fp = pair.partition("=")
            addr, fp = addr.strip(), fp.strip().lower().replace(":", "")
            if addr and fp:
                out[addr] = fp
        return out

    jwt_secret: str = field(default_factory=lambda: os.getenv("JWT_SECRET", ""))
    jwt_expire_minutes: int = field(default_factory=lambda: _int("JWT_EXPIRE_MINUTES", 720))

    @property
    def db_connect_args(self) -> dict:
        """PyMySQL 连接参数（不指定库，用于建库自检）。"""
        return dict(
            host=self.db_host,
            port=self.db_port,
            user=self.db_user,
            password=self.db_password,
            charset="utf8mb4",
            autocommit=False,
            init_command=f"SET time_zone = '{self.db_tz}'",
        )

    @property
    def db_name_arg(self) -> dict:
        return dict(self.db_connect_args, database=self.db_name)


settings = Settings()
