"""
VM 存活探测：只把登记的 Root 口令送去认证，连上就断开——一条命令都不执行。

用户的口径（第七十九轮）：「用我们在用的机器中登记的密码去探测，验证 ssh 登录，因为这样可以验证两
件事情，第一登记的密码是否正确，第二系统运行是否正常」，并明确「你只需要验证密码能否登录即可，
暂时不允许做任何操作」。所以这里连 `exec_command` 都没有：paramiko 完成 userauth 后直接 close，
一次 channel 都不开。

为什么这条路比 PVE 的电源栏强：PVE 报 running 只证明**虚拟机这台机器开着**，guest OS 坏了它照报
running。能认证进去才同时证明"开着"与"里面的系统在跑"。反过来 PVE 报 stopped 就不必连——连了必然
失败，那条失败还会被读成"出问题了"。所以关机由调用方直接落 `powered_off`，不经这个模块。

主机密钥（与 hwprobe 那条通道不同，这里是 TOFU）：
  - `.env` 的 SSH_HOST_KEYS 钉的是 4 台 PVE 主机，一台 VM 都没有；要挨个补 23 台指纹不现实。
  - 但"完全不校验"和"永远记住第一次见到的那把"都留着"这台机器被人换过"这个信号不谈。
  - 所以库里 `vm_credentials.host_key_fp` 为空 → 接受并记下指纹（由调用方落库）；非空且对不上 →
    在发出口令之前断开，判 `host_key_changed`。第一次接触不设防（这与堡垒机的做法一致），
    之后每次都比对。

口令只在这一条调用链的内存里存在：从 `vm_credentials.password_enc` 解出来、交给 paramiko、随即丢弃。
不进日志、不进返回值、不进审计 detail——失败原因里也只写"认证未通过"，绝不回显账户与口令。
"""
from __future__ import annotations

import socket
import time
from dataclasses import dataclass

import paramiko

from .logger import get_logger

log = get_logger("probe")

# 一台 VM 的整条预算就是这几秒：连接 + 认证。没有后续命令，所以没有总预算那一层。
# 这里只是 `probe_one` 没被传参时的兜底，一轮真探测用的是系统设置里那个数
# （`jobs.probe_timeout_sec`，第八十一轮把默认档从 5 抬到 10）。现场那台 198.51.101.167 在 5 秒与 10 秒两档都撞到
# 预算墙（5327ms / 10281ms）——所以这里不写"量出来的应答时间"，只写当下用的这一档。
_CONNECT_TIMEOUT = 10.0

# status 只有三档，与 vm_credentials.pwd_check 的枚举对齐（unchecked 不在这里产生）
OK = "ok"
WRONG = "wrong"
CONN_FAIL = "conn_fail"

# reason 是给页面拆分档用的：同一个 conn_fail 背后是完全不同的两件事
R_AUTH_OK = "auth_ok"                 # 口令对，系统进得去
R_AUTH_FAILED = "auth_failed"         # 口令不对（多半是机主改了密码）
R_CONNECT_FAILED = "connect_failed"   # 22 端口连不上：OS 挂了 / 网络不通 / 没装 sshd
R_HOST_KEY_CHANGED = "host_key_changed"  # 与记下的指纹不符：在发口令之前就把连接掐了
R_AUTH_TIMEOUT = "auth_timeout"       # 口令发出去了、服务器一直没回话：没结论，不是结论


class ProbeAuthError(Exception):
    """paramiko 的主机密钥策略用来中断连接用的一行异常，不往外抛。"""


def _is_auth_timeout(exc: BaseException) -> bool:
    """这一下到底是"服务器摇头"还是"服务器没答"——paramiko 把两者塞进了同一只异常。

    `paramiko.AuthenticationException` 没有超时专用的子类，超时那句写的是
    `Authentication timeout.`，而握手后掉线那句写的是
    `Authentication failed: transport shut down or saw EOF`。判"密码不对"要的是**服务器明确
    拒绝**这一种，所以这里只认第一句；认不出 timeout 的一律照旧走 `auth_failed`。
    """
    msg = str(exc).lower()
    return "timeout" in msg and "failed:" not in msg


@dataclass(frozen=True)
class ProbeOutcome:
    """一台机器一次探测的结论。`message` 是能直接展示的那句中文，不含口令与账户。"""
    status: str
    reason: str
    message: str | None
    host_key_fp: str | None      # 这次实际看到的指纹，由调用方决定要不要记下
    elapsed_ms: int


class _TofuPolicy(paramiko.MissingHostKeyPolicy):
    """不认识就记下，认识但变了就断开——断开发生在发出口令之前。"""

    def __init__(self, expected_hex: str | None):
        self.expected = (expected_hex or "").lower().replace(":", "") or None
        self.seen: str | None = None
        self.mismatch = False

    def missing_host_key(self, client, hostname, key):  # noqa: ANN001
        got = key.get_fingerprint().hex()
        self.seen = got
        if self.expected is not None and got != self.expected:
            log.warning("vm_host_key_mismatch host=%s expected=%s actual=%s",
                        hostname, self.expected, got)
            self.mismatch = True
            raise ProbeAuthError("主机密钥与记录的不一致")


def probe_one(addr: str, account: str, password: str, expected_fp: str | None = None,
              port: int = 22, timeout: float = _CONNECT_TIMEOUT) -> ProbeOutcome:
    """对 `addr` 做一次 SSH 认证。成功=口令可用且系统进得去；失败按原因分档，绝不下命令。

    `timeout` 由调用方从 `scheduled_jobs` 那份配置里取——页面上可编辑的那个数必须就是
    实际发出去的那个数，所以这里不自己定一个。
    """
    policy = _TofuPolicy(expected_fp)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(policy)
    started = time.monotonic()
    try:
        client.connect(
            hostname=addr, port=port, username=account, password=password,
            timeout=timeout, banner_timeout=timeout, auth_timeout=timeout,
            # 只认这一次送进去的口令：不去翻 ~/.ssh，也不问 agent
            look_for_keys=False, allow_agent=False,
        )
    except ProbeAuthError:
        return _done(started, CONN_FAIL, R_HOST_KEY_CHANGED,
                     f"主机密钥与记录的不一致（{addr}），未发送口令", policy.seen)
    except paramiko.AuthenticationException as e:
        if _is_auth_timeout(e):
            return _done(started, CONN_FAIL, R_AUTH_TIMEOUT,
                         f"{addr} 在 {int(timeout)} 秒内没有回应认证请求"
                         "（连接是通的、口令也发出去了，服务器没答——不算密码错）",
                         policy.seen)
        return _done(started, WRONG, R_AUTH_FAILED,
                     "认证未通过：登记的 Root 密码与机器上的不一致", policy.seen)
    except (socket.timeout, TimeoutError):
        return _done(started, CONN_FAIL, R_CONNECT_FAILED,
                     f"{addr} 的 {port} 端口无响应", policy.seen)
    except paramiko.SSHException as e:
        return _done(started, CONN_FAIL, R_CONNECT_FAILED,
                     f"SSH 握手失败：{type(e).__name__}", policy.seen)
    except OSError as e:
        return _done(started, CONN_FAIL, R_CONNECT_FAILED,
                     f"无法连接 {addr}:{port}：{e.strerror or type(e).__name__}", policy.seen)
    finally:
        client.close()   # 认证过了就断开——不留会话，更不开 channel

    return _done(started, OK, R_AUTH_OK, None, policy.seen)


def _done(started: float, status: str, reason: str, message: str | None,
          seen_fp: str | None) -> ProbeOutcome:
    ms = int((time.monotonic() - started) * 1000)
    # 日志里只留结论、原因与耗时：账户名都算多余，口令更不可能出现在这里
    log.info("vm_liveness_probe_done status=%s reason=%s duration_ms=%d", status, reason, ms)
    return ProbeOutcome(status=status, reason=reason, message=message,
                        host_key_fp=seen_fp, elapsed_ms=ms)
