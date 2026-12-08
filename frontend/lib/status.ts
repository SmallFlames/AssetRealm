import type { Liveness, AssetStatus, PwdCheck } from "@/data/mock";
import type { HostStatus } from "@/lib/pvehosts";
import type { LivenessKey } from "@/lib/liveness";

export const livenessStyle: Record<Liveness, { dot: string; badge: string }> = {
  运行中: { dot: "bg-emerald-500", badge: "bg-emerald-50 text-emerald-700 border-emerald-200" },
  已关机: { dot: "bg-zinc-400", badge: "bg-zinc-100 text-zinc-600 border-zinc-200" },
  离线: { dot: "bg-amber-500", badge: "bg-amber-50 text-amber-700 border-amber-200" },
  失联: { dot: "bg-red-500", badge: "bg-red-50 text-red-700 border-red-200" },
  异常: { dot: "bg-orange-500", badge: "bg-orange-50 text-orange-700 border-orange-200" },
};

export const assetStyle: Record<AssetStatus, string> = {
  待补录: "bg-sky-50 text-sky-700 border-sky-200",
  在用: "bg-emerald-50 text-emerald-700 border-emerald-200",
  停用: "bg-zinc-100 text-zinc-600 border-zinc-200",
  待回收: "bg-amber-50 text-amber-700 border-amber-200",
  已回收: "bg-zinc-100 text-zinc-500 border-zinc-200",
};

export const envStyle: Record<string, string> = {
  生产: "bg-rose-50 text-rose-700 border-rose-200",
  测试: "bg-amber-50 text-amber-700 border-amber-200",
  开发: "bg-sky-50 text-sky-700 border-sky-200",
  演示: "bg-violet-50 text-violet-700 border-violet-200",
};

export const importanceStyle: Record<string, string> = {
  核心: "bg-rose-50 text-rose-700 border-rose-200",
  重要: "bg-amber-50 text-amber-700 border-amber-200",
  一般: "bg-zinc-100 text-zinc-600 border-zinc-200",
};

export const pwdCheckStyle: Record<PwdCheck, string> = {
  可用: "bg-emerald-50 text-emerald-700 border-emerald-200",
  密码错误: "bg-red-50 text-red-700 border-red-200",
  连接失败: "bg-orange-50 text-orange-700 border-orange-200",
  未探测: "bg-zinc-100 text-zinc-500 border-zinc-200",
};

// 数据源主机的连接状态：键与后端 pve_hosts.status 枚举一一对应
export const HOST_STATUS: Record<HostStatus, { label: string; dot: string; badge: string }> = {
  connected: { label: "已连接", dot: "bg-emerald-500", badge: "bg-emerald-50 text-emerald-700 border-emerald-200" },
  failed: { label: "连接失败", dot: "bg-red-500", badge: "bg-red-50 text-red-700 border-red-200" },
  unverified: { label: "未验证", dot: "bg-zinc-400", badge: "bg-zinc-100 text-zinc-600 border-zinc-200" },
  disabled: { label: "已停用", dot: "bg-slate-300", badge: "bg-slate-100 text-slate-500 border-slate-200" },
};

/**
 * 存活结论的配色，键与后端 `liveness.LIVENESS_LABEL` 逐字对应（那一处是判据的出处）。
 * 台账那一列、回收清单那一栏、存活检测这一页必须都从这里取色——同一台机器在两页上
 * 穿两种颜色的外衣，用户就只能自己猜哪一页在说真话。
 */
export const livenessKeyStyle: Record<LivenessKey, { dot: string; badge: string }> = {
  login_ok: { dot: "bg-emerald-500", badge: "bg-emerald-50 text-emerald-700 border-emerald-200" },
  // 凭据失效与连通异常是两回事：一个要去找机主改没改密码，一个要去看机器还开没开
  auth_failed: { dot: "bg-red-500", badge: "bg-red-50 text-red-700 border-red-200" },
  unreachable: { dot: "bg-amber-500", badge: "bg-amber-50 text-amber-700 border-amber-200" },
  key_changed: { dot: "bg-orange-500", badge: "bg-orange-50 text-orange-700 border-orange-200" },
  // 门是开着的、口令也送进去了，对面就是不答话——既不该算红（不是密码错），也不该算黄（不是连不上）
  auth_timeout: { dot: "bg-violet-500", badge: "bg-violet-50 text-violet-700 border-violet-200" },

  powered_off: { dot: "bg-zinc-400", badge: "bg-zinc-100 text-zinc-600 border-zinc-200" },
  unprobed: { dot: "bg-zinc-300", badge: "bg-zinc-100 text-zinc-500 border-zinc-200" },
  unregistered: { dot: "bg-slate-300", badge: "bg-slate-50 text-slate-500 border-slate-200" },
  no_ledger: { dot: "bg-zinc-300", badge: "bg-zinc-100 text-zinc-400 border-zinc-200" },
  recycled: { dot: "bg-zinc-200", badge: "bg-zinc-50 text-zinc-300 border-zinc-200" },
};

// 电源状态的中文只在这里有一份：台账的徽标、筛选值、导出行，存活检测的表格都调它
export function powerLabel(state: string) {
  return state === "running" ? "运行中" : "已关机";
}

export function gb(mb: number) {  return mb >= 1024 ? `${(mb / 1024).toFixed(0)} GB` : `${mb} MB`;
}
