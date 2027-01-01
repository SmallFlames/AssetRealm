"""PVE 创建操作。每次调用只发送一个变更，未知结果只读回查。"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import quote

from . import pveclient, secrets_box

GIB = 1024 ** 3
WRITES = {"clone", "compute", "resize", "data", "cloud", "start"}


class Failed(Exception):
    """原因可写入公开工单。不要传入响应正文、PVE 配置或请求参数。"""


class Uncertain(Exception):
    """临时读故障或写操作结果未确定。"""


def identity(cfg):
    value = re.search(r"(?:^|,)uuid=([a-fA-F0-9-]{36})(?:,|$)", str(cfg.get("smbios1", "")))
    return value[1].lower() if value else pveclient._primary_mac(cfg)


def address(d):
    network = ipaddress.ip_network(d["network"])
    suffix = "6" if network.version == 6 else ""
    return f"ip{suffix}={d['ip']}/{network.prefixlen},gw{suffix}={d['gateway']}"


def marker(j):
    return "AssetRealm " + j["ticket"]["ticket_no"]


def target(j):
    d = j["decision"]
    return f"/nodes/{quote(d['node'], safe='')}/qemu/{d['vmid']}"


def read(client, path, **params):
    response = client.get("/api2/json" + path, params=params, timeout=pveclient._METRIC_TIMEOUT)
    if response.status_code in (401, 403):
        raise pveclient.PveError("PVE 拒绝访问", response.status_code)
    if response.status_code != 200:
        raise Uncertain("暂时无法读取 PVE 状态")
    result = pveclient._data(response)
    if not isinstance(result, (list, dict)):
        raise Uncertain("PVE 状态未返回")
    return result


def connect(j, writable=False):
    h = j["host"]
    return pveclient._authed(h["api_addr"], h["port"], h["realm"], h["account"],
                             secrets_box.decrypt_password(h["password_enc"]), writable=writable)


def _disk(cfg, key):
    return pveclient._volume_bytes(cfg.get(key))


def _on_pool(cfg, key, d):
    return str(cfg.get(key, "")).partition(":")[0] == d["storage"]


def precheck(client, j):
    d, spec, rule = j["decision"], j["spec"], j["rule"]
    rows = read(client, "/cluster/resources", type="vm")
    if not isinstance(rows, list):
        raise Uncertain("无法读取虚拟机清单")
    if any(str(r.get("vmid")) == str(d["vmid"]) for r in rows):
        raise Failed("目标 VMID 已被占用")
    template = next((r for r in rows if str(r.get("vmid")) == str(d["template_vmid"])
                     and r.get("type") == "qemu"), None)
    if not template or not template.get("node"):
        raise Failed("登记的模板机在目标集群中不存在")
    source = template["node"]
    cfg = read(client, f"/nodes/{quote(source, safe='')}/qemu/{d['template_vmid']}/config")
    if not cfg.get("template") and not template.get("template"):
        raise Failed("登记的 VMID 未标记为 PVE 模板")
    if cfg.get("lock"):
        raise Uncertain("模板机处于锁定状态")
    if not cfg.get("net0") or not any("cloudinit" in str(v) for k, v in cfg.items()
                                        if re.fullmatch(r"(ide|scsi|sata)\d+", k)):
        raise Failed("模板机缺少 net0 或 Cloud-Init 盘")
    size = _disk(cfg, rule["system_disk"])
    if not size or size > spec["disk"] * GIB:
        raise Failed("模板系统盘未识别或大于申请容量")
    if spec["data"] and rule["data_disk"] in cfg:
        raise Failed("模板的数据盘接口已占用")
    return source


def config(client, j, *, manual=False):
    cfg = read(client, target(j) + "/config")
    if cfg.get("template"):
        raise Failed("目标 VMID 是模板，无法继续")
    if cfg.get("lock"):
        raise Uncertain("PVE 操作仍在进行，等待虚拟机解锁")
    if cfg.get("name") != j["spec"]["name"]:
        raise Failed("虚拟机名称与申请不符")
    if not identity(cfg):
        raise Uncertain("尚未读到实例 UUID 或主网卡 MAC")
    if j.get("instance_uuid") and identity(cfg) != j["instance_uuid"]:
        raise Failed("虚拟机身份已变更，停止操作")
    if not manual and j["generation"] == 1 and str(cfg.get("description", "")).strip() != marker(j):
        raise Failed("目标虚拟机不属于本工单，停止操作")
    if not _on_pool(cfg, j["rule"]["system_disk"], j["decision"]):
        raise Failed("系统盘所在存储池与工单不符")
    return cfg


def running_vm(client, j, cfg):
    status = read(client, target(j) + "/status/current")
    if status.get("status") != "running":
        raise Uncertain("虚拟机尚未处于运行状态")
    d, rule, spec = j["decision"], j["rule"], j["spec"]
    if (int(cfg.get("cores", 1)) * int(cfg.get("sockets", 1)) != spec["cpu"]
            or int(cfg.get("memory", 0)) != spec["ram"] * 1024
            or _disk(cfg, rule["system_disk"]) < spec["disk"] * GIB
            or (spec["data"] and (_disk(cfg, rule["data_disk"]) < spec["data"] * GIB
                                  or not _on_pool(cfg, rule["data_disk"], d)))):
        raise Failed("实际 CPU、内存或磁盘与申请不符")
    ips = str(cfg.get("ipconfig0", "")).split(",")
    if not set(address(d).split(",")).issubset(ips):
        raise Failed("PVE 的 IP、掩码或网关与工单不符")
    row = {**status, "vmid": d["vmid"], "name": cfg["name"],
           "cpus": spec["cpu"], "maxmem": spec["ram"] * GIB}
    return pveclient._to_vm_info(d["node"], row, cfg)


def build_operation(j, cfg):
    """None 表示确认无需变更。Cloud-Init 密码仅在发出请求时加入。"""
    key, d, spec, rule = j["step_key"], j["decision"], j["spec"], j["rule"]
    base = target(j)
    if key == "clone":
        source = quote(j["source_node"], safe="")
        return "POST", f"/nodes/{source}/qemu/{d['template_vmid']}/clone", {
            "newid": d["vmid"], "target": d["node"], "name": spec["name"],
            "storage": d["storage"], "full": 1, "description": marker(j)}
    digest = {"digest":cfg["digest"]} if cfg.get("digest") else {}
    if key == "compute":
        body = {"sockets":1, "cores":spec["cpu"], "memory":spec["ram"] * 1024}
    elif key == "resize":
        size = _disk(cfg, rule["system_disk"])
        requested = spec["disk"] * GIB
        if not size or size > requested:
            raise Failed("系统盘无法识别或需要缩容")
        if size == requested:
            return None
        return "PUT", base + "/resize", {**digest, "disk":rule["system_disk"], "size":f"{spec['disk']}G"}
    elif key == "data":
        if not spec["data"]:
            return None
        if rule["data_disk"] in cfg:
            raise Failed("数据盘接口已被占用，已保留原磁盘")
        disk = (f"{d['storage']}:{spec['data']},format={rule['disk_format']},ssd={int(rule['ssd'])},"
                f"discard={'on' if rule['discard'] else 'ignore'},iothread={int(rule['iothread'])}")
        body = {rule["data_disk"]:disk}
    elif key == "cloud":
        body = {"ciuser":"root", "ipconfig0":address(d), "nameserver":rule["dns"]}
    elif key == "start":
        return "POST", base + "/status/start", {}
    else:
        raise Failed("未知实例创建步骤")
    return "POST", base + "/config", {**digest, **body}


def submit(client, j, operation):
    method, path, body = operation
    if j["step_key"] == "cloud":
        body = dict(body, cipassword=secrets_box.decrypt_password(j["password_enc"]))
    response = client.request(method, "/api2/json" + path, data=body, timeout=60)
    if 400 <= response.status_code < 500 and response.status_code not in (408, 429):
        message = "请核对存储格式、控制器和磁盘参数" if j["step_key"] == "data" else "请核对参数和写入权限"
        raise Failed(f"PVE 拒绝请求（HTTP {response.status_code}），{message}")
    if response.status_code == 500 and j["step_key"] == "data" and any(
        word in response.text.lower() for word in ("not supported","unsupported","does not support","invalid format")):
        raise Failed("存储或控制器不支持指定的数据盘参数，请检查磁盘格式与选项")
    if response.status_code != 200:
        raise Uncertain(f"PVE 返回 HTTP {response.status_code}，正在核实操作结果")
    result = pveclient._data(response)
    if result is None:
        return None
    if isinstance(result, str) and result.startswith("UPID:") and len(result) <= 256:
        return result
    raise Uncertain("未识别到 PVE 的任务结果")


def poll(client, upid):
    node = quote(upid.split(":")[1], safe="")
    status = read(client, f"/nodes/{node}/tasks/{quote(upid, safe=':')}/status")
    if status.get("status") == "running":
        return False
    if status.get("status") != "stopped" or not status.get("exitstatus"):
        raise Uncertain("等待 PVE 返回任务结果")
    if status["exitstatus"] != "OK":
        # PVE 原始任务输出可能包含请求参数，只提取可公开的错误分类。
        msg = str(status["exitstatus"]).lower()
        for pattern, detail in (("no space", "存储空间不足"), ("permission", "权限不足"),
                                ("not supported", "存储或设备不支持指定参数"),
                                ("unsupported", "存储或设备不支持指定参数"),
                                ("already exists", "资源已存在"), ("lock", "资源锁定")):
            if pattern in msg:
                raise Failed("PVE 任务失败，" + detail)
        raise Failed("PVE 任务失败，请按任务编号核对 PVE 日志")
    return True


def confirm(client, j, acknowledged):
    """无 UPID 时只认有证据的结果。口令不可读回，必须取得成功回执。"""
    cfg = config(client, j)
    key, rule, spec, d = j["step_key"], j["rule"], j["spec"], j["decision"]
    if key == "clone":
        ok = bool(_disk(cfg, rule["system_disk"]))
    elif key == "compute":
        ok = (int(cfg.get("cores", 1)) == spec["cpu"] and int(cfg.get("sockets", 1)) == 1
              and int(cfg.get("memory", 0)) == spec["ram"] * 1024)
    elif key == "resize":
        ok = _disk(cfg, rule["system_disk"]) == spec["disk"] * GIB
    elif key == "data":
        ok = (_disk(cfg, rule["data_disk"]) == spec["data"] * GIB
              and _on_pool(cfg, rule["data_disk"], d))
    elif key == "cloud":
        ok = (acknowledged and cfg.get("ciuser") == "root" and cfg.get("nameserver") == rule["dns"]
              and set(address(d).split(",")).issubset(str(cfg.get("ipconfig0", "")).split(",")))
    elif key == "start":
        ok = read(client, target(j) + "/status/current").get("status") == "running"
    else:
        raise Failed("未知确认步骤")
    if not ok:
        raise Uncertain("等待确认虚拟机的实际配置")
    return identity(cfg)
