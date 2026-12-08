import type { NodeRow, StoragePool } from "./nodes";

export type StorageChoices = Record<string, string[]>;
export type HostSort = "name" | "cpu" | "memory" | "storage";

export const validNumber = (value: number | null | undefined): value is number =>
  typeof value === "number" && Number.isFinite(value) && value >= 0;

export const readableNode = (node: NodeRow) =>
  !!node.node && node.node_status === "online" && !node.error;

export const supportsVmDisks = (pool: StoragePool) =>
  pool.content.split(",").some(content => content.trim() === "images");

export function freeMemory(node: NodeRow): number | null {
  return validNumber(node.mem_used) && validNumber(node.mem_total) && node.mem_total > 0
    ? Math.max(0, node.mem_total - node.mem_used) : null;
}

export function usagePercent(used: number | null, total: number | null): number | null {
  return validNumber(used) && validNumber(total) && total > 0
    ? Math.round(used / total * 1000) / 10 : null;
}

export function poolAvailable(pool: StoragePool): number | null {
  return pool.active && pool.enabled && validNumber(pool.total_bytes) && pool.total_bytes > 0 && validNumber(pool.avail_bytes)
    ? pool.avail_bytes : null;
}

/** An explicit empty array means the user chose none; undefined keeps automatic selection. */
export function watchedNames(node: NodeRow, choices: string[] | undefined): string[] {
  return choices ?? node.storages.filter(pool => pool.active && pool.enabled && supportsVmDisks(pool)).map(pool => pool.name);
}

/** Put the pool used for capacity sorting first, so the row order has a visible explanation. */
export function orderedWatchedNames(node: NodeRow, choices: string[] | undefined, sort: HostSort): string[] {
  const pools = new Map(node.storages.map(pool => [pool.name, pool]));
  const available = (name: string) => {
    const pool = pools.get(name);
    return pool && supportsVmDisks(pool) ? poolAvailable(pool) : null;
  };
  return [...watchedNames(node, choices)].sort((a, b) => {
    if (sort === "storage") {
      const av = available(a), bv = available(b);
      if (av !== bv) return av === null ? 1 : bv === null ? -1 : bv - av;
    }
    return a.localeCompare(b, "zh-CN", { numeric: true });
  });
}

/** Never sum pools: they may share backing disks, or be the same shared storage on several nodes. */
export function largestWatchedPool(node: NodeRow, choices: string[] | undefined): number | null {
  const watched = new Set(watchedNames(node, choices));
  const available = node.storages
    .filter(pool => watched.has(pool.name) && supportsVmDisks(pool))
    .map(poolAvailable).filter((value): value is number => value !== null);
  return available.length ? Math.max(...available) : null;
}

export function compareHosts(a: NodeRow, b: NodeRow, sort: HostSort, choices: StorageChoices): number {
  const key = (node: NodeRow) => `${node.source_host_id}/${node.node ?? node.api_addr}`;
  const byName = () => a.source_host_name.localeCompare(b.source_host_name, "zh-CN", { numeric: true })
    || (a.node ?? a.api_addr).localeCompare(b.node ?? b.api_addr, "zh-CN", { numeric: true })
    || a.source_host_id - b.source_host_id;
  const availability = Number(readableNode(b)) - Number(readableNode(a));
  if (availability) return availability;
  if (sort === "name" || !readableNode(a)) return byName();
  const value = (node: NodeRow) => sort === "cpu" ? (validNumber(node.cpu_pct) ? node.cpu_pct : null)
    : sort === "memory" ? freeMemory(node) : largestWatchedPool(node, choices[key(node)]);
  const av = value(a), bv = value(b);
  if (av === null || bv === null) return av === bv ? byName() : av === null ? 1 : -1;
  return (sort === "cpu" ? av - bv : bv - av) || byName();
}

export function parseStorageChoices(value: unknown): StorageChoices {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  return Object.fromEntries(Object.entries(value).filter((entry): entry is [string, string[]] =>
    Array.isArray(entry[1]) && entry[1].every(item => typeof item === "string"))
    .map(([key, names]) => [key, [...new Set(names)]]));
}
