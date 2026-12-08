export type PowerState = "running" | "stopped";
export type Liveness = "运行中" | "已关机" | "离线" | "失联" | "异常";
export type AssetStatus = "待补录" | "在用" | "停用" | "待回收" | "已回收";
export type Env = "生产" | "测试" | "开发" | "演示";
export type Importance = "核心" | "重要" | "一般";
export type IpSource = "pve-config" | "dhcp" | "manual" | "agent" | "";
export type PwdCheck = "可用" | "密码错误" | "连接失败" | "未探测";

export interface ChangeRecord {
  time: string;
  field: string;
  from: string;
  to: string;
  by: string;
}

export interface VM {
  vmid: number;
  name: string;
  node: string;
  cpu: number;
  memoryMb: number;
  diskGb: number;
  power: PowerState;
  createdAt: string;
  ip: string;
  ipSource: IpSource;
  rootUser: string;
  rootPassword: string;
  pwdCheck: PwdCheck;
  pwdCheckedAt: string;
  liveness: Liveness;
  ownerType: "团队" | "个人";
  ownerObject: string;
  owner: string;
  env: Env;
  importance: Importance;
  purpose: string;
  remark: string;
  planDuration: string;
  expiryDate: string;
  assetStatus: AssetStatus;
  lastChange: string;
  registrar: string;
  history: ChangeRecord[];
}

export const NODES = [
  "pve-node-01",
  "pve-node-02",
  "pve-node-03",
  "pve-node-04",
  "pve-node-05",
  "pve-node-06",
  "pve-node-07",
];

export const TEAMS = [
  "基础架构组",
  "订单中台组",
  "数据平台组",
  "支付清算组",
  "前端体验组",
  "安全合规组",
  "测试质量组",
];

// 确定性伪随机，保证刷新数据稳定
let seed = 20260920;
function rnd() {
  seed = (seed * 1103515245 + 12345) & 0x7fffffff;
  return seed / 0x7fffffff;
}
function pick<T>(arr: T[]): T {
  return arr[Math.floor(rnd() * arr.length)];
}
function int(min: number, max: number) {
  return Math.floor(rnd() * (max - min + 1)) + min;
}

const NAME_PREFIX = [
  "prod-web",
  "prod-api",
  "order-svc",
  "pay-gw",
  "data-etl",
  "kafka",
  "redis",
  "mysql",
  "minio",
  "grafana",
  "jenkins",
  "test-runner",
  "dev-box",
  "bastion",
  "nginx",
  "rabbitmq",
  "es-node",
  "monitor",
];

const PURPOSES = [
  "订单服务主节点",
  "支付网关",
  "数据 ETL 调度",
  "消息队列集群",
  "缓存服务",
  "数据库主库",
  "对象存储",
  "监控与可视化",
  "CI 构建机",
  "自动化测试执行",
  "开发联调环境",
  "运维跳板机",
  "反向代理 / 负载均衡",
  "日志检索",
];

const OWNERS = [
  "张三",
  "李四",
  "王五",
  "赵敏",
  "陈磊",
  "刘洋",
  "周倩",
  "孙浩",
];

const PWD_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789@#$%";
function makePassword(vmid: number): string {
  let s = `Rm@${vmid}`;
  for (let i = 0; i < 8; i++) s += PWD_CHARS[Math.floor(rnd() * PWD_CHARS.length)];
  return s;
}

function dateStr(daysFromNow: number) {
  const d = new Date(2026, 8, 20);
  d.setDate(d.getDate() + daysFromNow);
  return d.toISOString().slice(0, 10);
}

function buildHistory(name: string, owner: string, status: AssetStatus): ChangeRecord[] {
  const base = [
    {
      time: "2026-08-02 10:14",
      field: "归属对象",
      from: "(空)",
      to: owner,
      by: "admin",
    },
    {
      time: "2026-08-15 16:40",
      field: "存活状态",
      from: "未知",
      to: "运行中",
      by: "系统",
    },
  ];
  if (status === "待回收") {
    base.push({
      time: "2026-09-18 09:05",
      field: "资产状态",
      from: "在用",
      to: "待回收",
      by: "系统(到期)",
    });
  }
  return base;
}

function makeVm(i: number): VM {
  const node = NODES[i % NODES.length];
  const team = pick(TEAMS);
  const owner = pick(OWNERS);
  const env = pick<Env>(["生产", "生产", "测试", "开发", "演示"]);
  const importance = pick<Importance>(["核心", "重要", "一般", "一般"]);

  // 状态分布：多数运行中，少量关机/离线/失联/异常/待补录
  const roll = rnd();
  let power: PowerState = "running";
  let liveness: Liveness = "运行中";
  let assetStatus: AssetStatus = "在用";

  if (roll < 0.08) {
    power = "stopped";
    liveness = "已关机";
    assetStatus = "停用";
  } else if (roll < 0.14) {
    liveness = "离线";
  } else if (roll < 0.18) {
    liveness = "失联";
  } else if (roll < 0.21) {
    liveness = "异常";
  } else if (roll < 0.3) {
    assetStatus = "待补录";
  }

  // IP：约 15% 待补录
  const hasIp = rnd() > 0.15;
  const seg = pick(["10.10.10", "10.10.20", "10.10.99"]);
  const ip = hasIp ? `${seg}.${int(10, 200)}` : "";
  const ipSource: IpSource = !hasIp
    ? ""
    : pick<IpSource>(["pve-config", "dhcp", "manual", "agent"]);

  // 到期：部分已过期(待回收)，部分临近
  let expiryOffset = int(20, 400);
  if (rnd() < 0.16) expiryOffset = -int(1, 40); // 已过期
  if (assetStatus === "在用" && expiryOffset < 0) assetStatus = "待回收";
  if (assetStatus === "待补录") {
    expiryOffset = int(30, 300);
  }

  const createdOffset = -int(10, 500);
  const name = `${pick(NAME_PREFIX)}-${String(int(1, 99)).padStart(2, "0")}`;

  // Root 密码探测：失联/离线多为连接失败或密码错误，其余多数可用
  let pwdCheck: PwdCheck;
  if (!hasIp || assetStatus === "待补录") {
    pwdCheck = "未探测";
  } else if (liveness === "失联" || liveness === "离线") {
    pwdCheck = pick<PwdCheck>(["连接失败", "连接失败", "密码错误"]);
  } else if (liveness === "已关机") {
    pwdCheck = pick<PwdCheck>(["连接失败", "可用"]);
  } else {
    pwdCheck = pick<PwdCheck>(["可用", "可用", "可用", "可用", "密码错误"]);
  }
  const pwdCheckedAt =
    pwdCheck === "未探测"
      ? ""
      : `2026-09-20 ${String(int(6, 9)).padStart(2, "0")}:${String(int(0, 59)).padStart(2, "0")}`;

  return {
    vmid: 100 + i,
    name,
    node,
    cpu: pick([2, 4, 4, 8, 16]),
    memoryMb: pick([4096, 8192, 8192, 16384, 32768]),
    diskGb: pick([50, 100, 100, 200, 500]),
    power,
    createdAt: dateStr(createdOffset) + " " + `${int(8, 20)}:${String(int(0, 59)).padStart(2, "0")}`,
    ip,
    ipSource,
    rootUser: "root",
    rootPassword: hasIp ? makePassword(100 + i) : "",
    pwdCheck,
    pwdCheckedAt,
    liveness,
    ownerType: rnd() > 0.25 ? "团队" : "个人",
    ownerObject: team,
    owner,
    env,
    importance,
    purpose: pick(PURPOSES),
    remark: rnd() > 0.7 ? "需保留快照至月底" : "",
    planDuration: pick(["3个月", "6个月", "1年", "长期"]),
    expiryDate: dateStr(expiryOffset),
    assetStatus,
    lastChange: dateStr(-int(0, 12)) + " " + `${int(8, 20)}:${String(int(0, 59)).padStart(2, "0")}`,
    registrar: pick(["admin", owner]),
    history: buildHistory(name, team, assetStatus),
  };
}

export const VMS: VM[] = Array.from({ length: 46 }, (_, i) => makeVm(i));

// 团队清单与用户档案已改由后端 /api/teams、/api/users 提供，见 views/MasterData.tsx
