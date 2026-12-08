/** Design-preview fixtures. No live API data is mixed into this dashboard.
 * A future aggregate endpoint can supply the same view model.
 * Storage capacity must be deduplicated by backing storage, CPU weighted by threads,
 * and memory weighted by physical capacity before populating these global metrics.
 */
export type OverviewRange = "24h" | "7d";
export const overviewDemo = {
  sampledAt: "2026-11-24 14:30",
  assets: 248,
  nodes: 8,
  onlineNodes: 8,
  sources: 3,
  threads: 768,
  memoryTB: 3,
  storageTB: 48,
  storageUsedTB: 30,
  networks: 12,
  addresses: 1728,
  usedAddresses: 1012,
  states: [
    { name: "开机", value: 218, color: "var(--ov-brand)" },
    { name: "关机", value: 24, color: "var(--ov-soft-series)" },
    { name: "状态未知", value: 6, color: "var(--ov-amber)" },
  ],
  environments: [
    { name: "生产环境", value: 142, color: "var(--ov-brand)", label: "PRODUCTION" },
    { name: "测试环境", value: 58, color: "var(--ov-secondary)", label: "TESTING" },
    { name: "开发环境", value: 36, color: "var(--ov-tertiary)", label: "DEVELOPMENT" },
    { name: "演示环境", value: 12, color: "var(--ov-soft-series)", label: "DEMO" },
  ],
  networkGroups: [
    { name: "生产网络", total: 768, used: 562, segments: 4 },
    { name: "测试网络", total: 480, used: 248, segments: 3 },
    { name: "研发网络", total: 352, used: 166, segments: 3 },
    { name: "基础服务", total: 128, used: 36, segments: 2 },
  ],
  growth: [
    { time: "10/26", value: 214 }, { time: "10/29", value: 216 },
    { time: "11/01", value: 221 }, { time: "11/04", value: 225 },
    { time: "11/07", value: 223 }, { time: "11/10", value: 232 },
    { time: "11/13", value: 235 }, { time: "11/16", value: 241 },
    { time: "11/19", value: 239 }, { time: "11/22", value: 246 },
    { time: "11/24", value: 248 },
  ],
  added: 42,
  removed: 8,
};

const cpuDay = [24,21,18,19,16,15,18,23,38,46,51,43,40,48,57,62,54,49,45,38,36,40,46,42.6];
const memoryDay = [52,52,51,51,50,50,52,53,56,58,60,59,59,61,63,66,65,64,63,61,61,62,64,64.8];
const cpuWeek = [28,32,26,35,39,31,29,37,42,36,33,41,48,38,34,39,44,52,47,40,35,38,46,42.6];
const memoryWeek = [48,49,48,50,53,52,51,54,55,54,56,57,60,59,58,60,62,64,65,63,62,63,65,64.8];
export const resourceHistory: Record<OverviewRange, { time: string; cpu: number; memory: number }[]> = {
  "24h": cpuDay.map((cpu, index) => ({ time: `${String((15 + index) % 24).padStart(2, "0")}:00`, cpu, memory: memoryDay[index] })),
  "7d": cpuWeek.map((cpu, index) => {
    const sample = new Date(Date.UTC(2026, 10, 17, 21 + index * 7));
    return { time: `11/${sample.getUTCDate()} ${String(sample.getUTCHours()).padStart(2, "0")}:00`, cpu, memory: memoryWeek[index] };
  }),
};
