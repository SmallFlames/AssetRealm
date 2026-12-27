"""
硬件事实采集：SSH 登录物理机读 sysfs，补 PVE 只读 API 里没有的那两栏（整机型号、网卡速率）。

来由：物理机面板接库后，整机型号与网卡速率这两栏一直空着——PVE 的只读接口根本不给。
用户的口径是「我允许你拿不到指标的情况下使用 ssh」，并指定「就用数据源里登记的那个用户」，
现场实测 `asset-sync`（uid 1000 / 1001，pam realm）在两台机器上都登得进、且不用 root。
后来 RAID 与内存类型两栏被直接砍掉，所以这里只剩两条命令，都不需要提权。

边界（这是真实生产环境，四条不许放开）：
  1. **只读**：命令白名单硬编码在本模块，全是 `cat` 与一段固定 shell 循环，三条合一次往返发出
     （第一百一十六轮），不含任何外部输入，不拼字符串、不 `eval`，也不给前端留参数口子。
  2. **不提权**：不 sudo、不要 root。要 root 的 `dmidecode -t memory` 对应的栏位已经不做了。
  3. **先验身份再发口令**：主机密钥指纹必须与库里 `pve_hosts.ssh_host_key_fp` 记下的那把
     对得上，否则一个字节都不发。paramiko 默认的 `AutoAddPolicy` 等于"第一次连谁就信谁"，
     而这条链路上要发的是能登录主机的口令，不能这么省。没登记指纹的数据源直接不采。
     指纹本身由 `fetch_host_key()` 在接入数据源时握手建档，变更之后要人显式接受（第一百零九轮）。
  4. **只连登记过的地址**：目标地址取自 `pve_hosts.api_addr`，不接受调用方或前端传入的主机名。

口令从哪来：与 PVE 接口同一条口令（`pve_hosts.password_enc`，Fernet 密文），只在内存里存在，
不落任何文件、不进日志、不进审计 detail。realm=pam 说明这个账号本来就是主机上的本地账号，
所以拿来登 SSH 是天生的，不必再造第二个账号。

一次采集落一条 `hw_probe_logs` 留痕（谁、哪个数据源、读到还是失败、失败为什么），
由调用方 `nodes.py` 写——这一条通道确实动了库，是物理机面板"零写入"纪律唯一的例外。

现场实测（2026-10-16，两个数据源各一次）：连接+认证约 1.3s/台，读到的原文是
`Inspur` + `SA5212M5`、`Dell Inc.` + `PowerEdge R730`；`/sys/class/net` 会把 `tap*`、
`fw*`、`vmbr0`、`lo` 一并列出来，并且**那些虚拟口成片报 speed=10000**——那不是线速，
是 PVE 给桥/虚拟设备画的假值。所以物理口只认 PVE `/network` 里 `type=eth`（现场 8.4.0
的写法，旧版叫 `nic`）的那几个名字，本模块把 `/sys/class/net` 的全量原样交回去，
由调用方按那份清单筛，这里不做判断。
另外 down 着的口 `speed` 读不出内容（内核返回 Invalid argument），空串就是空串，不补 0。
"""
from __future__ import annotations

import socket
import time
from dataclasses import dataclass

import paramiko

from .logger import get_logger

log = get_logger("hwprobe")

# 三条读取都是常量：网口名来自 shell 自己的通配展开，不经过任何外部输入
_CMD_VENDOR = "cat /sys/class/dmi/id/sys_vendor"
_CMD_PRODUCT = "cat /sys/class/dmi/id/product_name"
# 一次往返取回全部网口的 (名字, 链路状态, 速率)，第三列读不到时是空串
_CMD_LINKS = (
    "for d in /sys/class/net/*; do "
    "printf '%s\\t%s\\t%s\\n' \"${d##*/}\" \"$(cat $d/operstate 2>/dev/null)\" "
    "\"$(cat $d/speed 2>/dev/null)\"; done"
)
# 第一百一十六轮：三条合进一条通道。每一次 exec_command 都要另开一路 channel，
# 现场实测第一段就要 0.42~0.61s，三段串下来比一次往返多出 0.55~0.67s——而这正是快轮里整轮的地板。
# 每段前打一枚哨兵，读回来按哨兵切开，三段各自读不读得到仍互不影响。
_MARKS = ("@@V@@", "@@P@@", "@@L@@")
_CMD_ALL = "; ".join(f"echo {mark}; {cmd}" for mark, cmd in zip(
    _MARKS, (_CMD_VENDOR, _CMD_PRODUCT, _CMD_LINKS)))

_CONNECT_TIMEOUT = 6.0
# 整条 SSH 通道的预算：连接 6s，三条读取合在一次往返里，剩下这一栏全给它。
# 比老写法「每只命令各掐 5s、最坏串到 15s」更宽，也不会让一轮拖出预算还压着调用方等。
_TOTAL_BUDGET = 14.0
# 只握手那一条的预算：没有认证、没有命令，一次 TCP + 一次 KEX 就完事
_KEY_TIMEOUT = 5.0


class HwProbeError(Exception):
    """一句能直接展示给用户的失败原因，不带堆栈、不带口令。"""


@dataclass(frozen=True)
class LinkSpeed:
    """一个网口的链路结论。speed_mbps 为 None = 读不出速率（多为 down）。"""
    iface: str
    operstate: str
    speed_mbps: int | None


@dataclass(frozen=True)
class HwFacts:
    vendor: str | None
    product: str | None
    links: tuple[LinkSpeed, ...]

    @property
    def model(self) -> str | None:
        """厂商 + 机型名；两边都有才拼，只有一边就显那一边，都读不到给 None。"""
        if self.vendor and self.product:
            return f"{self.vendor} {self.product}"
        return self.vendor or self.product


class _PinnedKeyPolicy(paramiko.MissingHostKeyPolicy):
    """只认这次调用送进来的那把指纹；对不上就断，口令一个字节都不发。"""

    def __init__(self, expected_hex: str):
        self._expected = expected_hex.lower().replace(":", "")

    def missing_host_key(self, client, hostname, key):  # noqa: ANN001
        got = key.get_fingerprint().hex()
        if got != self._expected:
            log.warning("host_key_mismatch host=%s expected=%s actual=%s",
                        hostname, self._expected, got)
            raise HwProbeError(
                f"主机密钥与登记的指纹不符（{hostname}），未采集——节点重装或换过密钥需要重新登记")


def _read_all(client: paramiko.SSHClient, deadline: float) -> str | None:
    """跑那一条合并命令，拿 stdout 原文；窗口就是这一轮剩下的预算。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HwProbeError("SSH 采集超出预算，未完成全部命令")
    stdin, stdout, stderr = client.exec_command(_CMD_ALL, timeout=remaining)
    del stdin, stderr
    text = stdout.read().decode("utf-8", "replace")
    return text or None


def _split_sections(raw: str | None) -> tuple[str | None, str | None, str | None]:
    """按哨兵把一次往返的原文切成 (厂商, 机型, 网口原文)。

    哨兵一律从头往后找，找到一枚就把指针推到它后面再找下一枚，所以顺序认死 V→P→L：
    现场读到的 `Dell Inc.` / `Inspur` 这类值里不含 `@`，真撞上了也是把多出来的那半截留在上一段里，
    不会把两段对调。缺任何一枚就当这一轮没有对齐——三段全按读不到处理，
    由调用方那句「连上了但没读出内容」收场，不拿半截结果凑数。
    """
    if not raw:
        return None, None, None
    marks = []
    cursor = 0
    for mark in _MARKS:
        i = raw.find(mark, cursor)
        if i < 0:
            return None, None, None
        if marks:
            marks[-1][1] = i          # 上一段读到这一枚哨兵为止
        marks.append([i + len(mark), len(raw)])
        cursor = i + len(mark)
    segs = [raw[s:e].strip() or None for s, e in marks]
    return segs[0], segs[1], segs[2]


def _parse_links(raw: str | None) -> tuple[LinkSpeed, ...]:
    if not raw:
        return ()
    out = []
    for line in raw.splitlines():
        cols = (line.split("\t") + ["", ""])[:3]
        iface = cols[0].strip()
        if not iface:
            continue
        state = cols[1].strip().lower() or "unknown"
        try:
            speed = int(cols[2].strip())
        except ValueError:
            speed = None  # down 的口读不出速率，-1 之类也不算速率
        out.append(LinkSpeed(iface=iface, operstate=state,
                             speed_mbps=speed if speed and speed > 0 else None))
    return tuple(out)


def fetch_host_key(addr: str, port: int = 22,
                   timeout: float = _KEY_TIMEOUT) -> str:
    """只握手、不发口令、不下命令：把对端交出的主机密钥指纹（MD5 十六进制）带回来。

    第一百零九轮。与 `probe()` 的区别是这条通道一个字节凭据都不送——它建立的是"这台机器
    是哪台"这个信任基准，不是"能不能进得去"，所以数据源刚接进来、PVE 口令还没验过的时候
    也能跑它。握手走完密钥交换就断开。

    为什么不能拿"测试连接通过"当指纹的依据：`pveclient.probe()` 走的是
    `https://api_addr:8006` 那条 REST 链路，并且 `verify=False`，从头到尾没碰过 22 端口。
    它通过只能说明 REST 那套凭据是对的，SSH 这把密钥它连看都没看见。
    """
    try:
        sock = socket.create_connection((addr, port), timeout=timeout)
    except (socket.timeout, TimeoutError):
        raise HwProbeError(f"主机密钥读取超时：{addr} 的 {port} 端口无响应") from None
    except OSError as e:
        raise HwProbeError(f"无法连接 {addr}:{port}：{e.strerror or type(e).__name__}") from e

    sock.settimeout(timeout)
    transport = None
    try:
        transport = paramiko.Transport(sock)
        transport.start_client(timeout=timeout)
        key = transport.get_remote_server_key()
        if key is None:
            raise HwProbeError(f"握手完成但对端没有交出主机密钥（{addr}）")
        fp = key.get_fingerprint().hex()
        log.info("host_key_fetched host=%s type=%s fingerprint=%s", addr, key.get_name(), fp)
        return fp
    except (socket.timeout, TimeoutError):
        raise HwProbeError(f"SSH 握手超时：{addr}:{port} 交换密钥没有走完") from None
    except paramiko.SSHException as e:
        raise HwProbeError(f"SSH 握手失败：{type(e).__name__}") from e
    except OSError as e:
        raise HwProbeError(f"主机密钥读取失败：{e.strerror or type(e).__name__}") from e
    finally:
        if transport is not None:
            transport.close()


def probe(addr: str, account: str, password: str, fingerprint: str,
          port: int = 22) -> HwFacts:
    """SSH 到 `addr` 读整机型号与逐网口链路。任何失败都抛 HwProbeError，原因可直接上界面。"""
    if not fingerprint:
        raise HwProbeError("该数据源未登记主机密钥指纹，未采集")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(_PinnedKeyPolicy(fingerprint))
    started = time.monotonic()
    try:
        client.connect(
            hostname=addr, port=port, username=account, password=password,
            timeout=_CONNECT_TIMEOUT, banner_timeout=_CONNECT_TIMEOUT,
            auth_timeout=_CONNECT_TIMEOUT,
            # 口令登录：不去翻 ~/.ssh 里的 key，也不问 agent，免得连接目标被本机配置带跑
            look_for_keys=False, allow_agent=False,
        )
    except paramiko.AuthenticationException:
        raise HwProbeError(f"SSH 认证失败：账号或密码不对（{account}@{addr}）") from None
    except (socket.timeout, TimeoutError):
        raise HwProbeError(f"SSH 连接超时：{addr} 的 22 端口无响应") from None
    except paramiko.SSHException as e:
        raise HwProbeError(f"SSH 握手失败：{type(e).__name__}") from e
    except OSError as e:
        raise HwProbeError(f"无法连接 {addr}:{port}：{e.strerror or type(e).__name__}") from e

    deadline = started + _TOTAL_BUDGET
    try:
        vendor, product, links_raw = _split_sections(_read_all(client, deadline))
        links = _parse_links(links_raw)
    except (socket.timeout, TimeoutError):
        raise HwProbeError("SSH 读取超时：主机响应过慢，请稍后重试") from None
    except paramiko.SSHException as e:
        raise HwProbeError(f"SSH 通道异常：{type(e).__name__}") from e
    except OSError as e:
        raise HwProbeError(f"SSH 读取失败：{e.strerror or type(e).__name__}") from e
    finally:
        client.close()

    if not (vendor or product) and not links:
        raise HwProbeError("SSH 连上了但整机型号与网口都没读出内容")
    facts = HwFacts(vendor=vendor, product=product, links=links)
    log.info("hw_probe_done host=%s account=%s model=%s nic_count=%d duration_sec=%.1f",
             addr, account, facts.model, len(links), time.monotonic() - started)
    return facts
