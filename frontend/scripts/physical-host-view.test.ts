import assert from "node:assert/strict";
import test from "node:test";
import { compareHosts, freeMemory, largestWatchedPool, orderedWatchedNames, parseStorageChoices, usagePercent, watchedNames } from "../lib/physical-host-view.ts";
import type { NodeRow, StoragePool } from "../lib/nodes.ts";

const pool = (name: string, free: number, extra: Partial<StoragePool> = {}): StoragePool => ({
  name, stype: "lvmthin", content: "images,rootdir", total_bytes: 1000, used_bytes: 1000 - free,
  avail_bytes: free, active: true, enabled: true, ...extra,
});
const node = (extra: Partial<NodeRow> = {}): NodeRow => ({
  source_host_id: 1, source_host_name: "PVE", node: "pve", node_status: "online", error: null,
  mem_used: 20, mem_total: 100, cpu_pct: 30, storages: [], ...extra,
} as NodeRow);

test("automatic selection uses disk content and activity, not arbitrary pool names", () => {
  const host = node({ storages: [pool("dada", 300), pool("raid0", 400), pool("local", 600, { content: "iso,backup" }), pool("offline", 900, { active: false })] });
  assert.deepEqual(watchedNames(host, undefined), ["dada", "raid0"]);
  assert.deepEqual(watchedNames(host, []), []);
  assert.deepEqual(watchedNames(host, ["missing"]), ["missing"]);
});

test("disk comparison never sums pools or includes disabled/non-VM storage", () => {
  const host = node({ storages: [pool("dada", 300), pool("raid0", 400), pool("backup", 900, { content: "backup" }), pool("disabled", 950, { enabled: false })] });
  assert.equal(largestWatchedPool(host, ["dada", "raid0", "backup", "disabled"]), 400);
  assert.equal(largestWatchedPool(host, ["missing", "backup"]), null);
  assert.equal(largestWatchedPool(host, []), null);
});

test("unknown, zero and exhausted values remain distinct", () => {
  assert.equal(usagePercent(null, 100), null);
  assert.equal(usagePercent(0, 100), 0);
  assert.equal(usagePercent(0, 0), null);
  assert.equal(usagePercent(NaN, 100), null);
  assert.equal(freeMemory(node({ mem_used: null })), null);
  assert.equal(freeMemory(node({ mem_used: 100 })), 0);
  assert.equal(largestWatchedPool(node({ storages: [pool("full", 0)] }), undefined), 0);
});

test("offline, failed and unknown measurements never win resource sorting", () => {
  const good = node({ node: "b", cpu_pct: 50 });
  const offline = node({ node: "a", cpu_pct: 0, node_status: "offline", mem_total: 10000 });
  const unknown = node({ node: "c", cpu_pct: null, mem_used: null });
  for (const sort of ["cpu", "memory", "storage"] as const) assert.ok(compareHosts(good, offline, sort, {}) < 0);
  assert.ok(compareHosts(good, unknown, "cpu", {}) < 0);
  assert.ok(compareHosts(good, unknown, "memory", {}) < 0);
  assert.ok(compareHosts(good, node({ error: "timeout", cpu_pct: 0 }), "cpu", {}) < 0);
});

test("choices use data-source plus node identity and tolerate invalid browser storage", () => {
  const a = node({ storages: [pool("dada", 600), pool("raid0", 100)] });
  const b = node({ source_host_id: 2, storages: [pool("dada", 500)] });
  assert.ok(compareHosts(a, b, "storage", { "1/pve": ["raid0"] }) > 0);
  assert.deepEqual(parseStorageChoices({ "1/pve": ["a", "a"], "2/pve": [], bad: [1] }), { "1/pve": ["a"], "2/pve": [] });
  assert.deepEqual(parseStorageChoices(null), {});
});

test("capacity sorting surfaces the actual eligible pool ahead of backup and missing pools", () => {
  const host = node({ storages: [pool("dada", 200), pool("raid0", 500), pool("backup", 900, { content: "backup" })] });
  assert.deepEqual(orderedWatchedNames(host, ["dada", "backup", "raid0", "missing"], "storage"), ["raid0", "dada", "backup", "missing"]);
});
