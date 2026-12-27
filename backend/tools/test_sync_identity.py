"""台账同步的身份与终态规则：已回收行不参与同步、missing_since 只落第一次、同号异机封存旧行。

不连库：游标是 MagicMock，断言的是同步逻辑发出了哪些 SQL、写了哪些审计。
唯一键放行同号新行这件事在 MySQL 里才成立（迁移 0065 的生成列），这里测不到，见部署文档。
"""
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from app import ledger, liveness, pveclient

SOURCE = {"id": 1, "name": "pve-a", "api_addr": "192.0.2.1", "pve_version": "8.2"}
T1 = datetime(2026, 11, 1, 10, 0, 0)
T2 = datetime(2026, 12, 1, 9, 30, 0)


def old_row(**over):
    row = {"id": 10, "vmid": 105, "node": "n1", "name": "old-vm", "cpu": 2, "memory_mb": 2048,
           "disk_gb": 20, "power_state": "running", "ip": "192.0.2.5", "created_at_pve": T1,
           "mac": "BC:24:11:AA:BB:CC", "source_host_id": 1, "missing_since": None}
    row.update(over)
    return row


def info(**over):
    base = dict(node="n1", vmid=105, name="new-vm", cpu=2, memory_mb=2048, disk_gb=20,
                power_state="running", mac="BC:24:11:AA:BB:CC", created_at_pve=T1)
    base.update(over)
    return pveclient.VmInfo(**base)


def run_sync(rows, vms):
    cur = MagicMock()
    cur.fetchall.return_value = rows
    inv = MagicMock(vms=vms, version="8.2")
    with patch.object(ledger, "_log_event") as log_event, \
         patch.object(ledger, "_insert_vm", return_value=99) as insert, \
         patch.object(ledger, "_update_vm", return_value=0) as update:
        out = ledger._sync_one_host(cur, SOURCE, inv, "batch1")
    return out, cur, log_event, insert, update


def executed(cur):
    return [c.args[0] for c in cur.execute.call_args_list]


class SyncSelectionTests(unittest.TestCase):
    def test_select_excludes_recycled_and_superseded_rows(self):
        _, cur, *_ = run_sync([], [])
        sql = executed(cur)[0]
        self.assertIn("asset_status <> 'recycled'", sql)
        self.assertIn("superseded_at IS NULL", sql)


class MissingSinceTests(unittest.TestCase):
    def test_first_miss_writes_audit_and_timestamp_once(self):
        out, cur, log_event, *_ = run_sync([old_row(missing_since=None)], [])
        self.assertEqual(out.missing, 1)
        self.assertEqual(log_event.call_count, 1)
        self.assertTrue(any("SET missing_since = NOW()" in s for s in executed(cur)))

    def test_later_syncs_do_not_refresh_missing_since(self):
        out, cur, log_event, *_ = run_sync([old_row(missing_since=datetime(2026, 12, 2))], [])
        self.assertEqual(out.missing, 0)
        log_event.assert_not_called()
        self.assertFalse(any("missing_since = NOW()" in s for s in executed(cur)))


class IdentityTests(unittest.TestCase):
    def test_same_machine_returns_and_is_updated_in_place(self):
        row = old_row(missing_since=datetime(2026, 12, 2))
        _, cur, _, insert, update = run_sync([row], [info()])
        update.assert_called_once()
        insert.assert_not_called()
        self.assertFalse(any("SET superseded_at" in s for s in executed(cur)))

    def test_different_created_time_supersedes_and_inserts_new_row(self):
        row = old_row(missing_since=datetime(2026, 12, 2))
        out, cur, log_event, insert, update = run_sync([row], [info(created_at_pve=T2)])
        update.assert_not_called()
        insert.assert_called_once()
        self.assertEqual(out.created, 1)
        self.assertTrue(any("SET superseded_at = NOW()" in s for s in executed(cur)))
        self.assertEqual(log_event.call_args.args[5], "身份核对")

    def test_supersede_happens_before_insert(self):
        row = old_row(missing_since=datetime(2026, 12, 2))
        calls = []
        cur = MagicMock()
        cur.fetchall.return_value = [row]
        cur.execute.side_effect = lambda sql, *a: calls.append("supersede" if "superseded_at = NOW()" in sql else "sql")
        inv = MagicMock(vms=[info(mac="BC:24:11:00:00:01")], version="8.2")
        with patch.object(ledger, "_log_event"), \
             patch.object(ledger, "_insert_vm", side_effect=lambda *a: calls.append("insert") or 99):
            ledger._sync_one_host(cur, SOURCE, inv, "b")
        self.assertLess(calls.index("supersede"), calls.index("insert"))

    def test_different_mac_supersedes(self):
        row = old_row(missing_since=datetime(2026, 12, 2))
        _, _, _, insert, update = run_sync([row], [info(mac="BC:24:11:00:00:01")])
        insert.assert_called_once()
        update.assert_not_called()

    def test_unreadable_values_are_not_evidence(self):
        row = old_row(missing_since=datetime(2026, 12, 2))
        # 数据源这次没读到创建时间与 MAC：按原逻辑认回，不封存
        _, cur, _, insert, update = run_sync([row], [info(created_at_pve=None, mac=None)])
        update.assert_called_once()
        insert.assert_not_called()
        # 台账里没有记过这两栏：同理
        row2 = old_row(missing_since=datetime(2026, 12, 2), created_at_pve=None, mac=None)
        _, _, _, insert2, update2 = run_sync([row2], [info(created_at_pve=T2, mac="AA:AA:AA:AA:AA:AA")])
        update2.assert_called_once()
        insert2.assert_not_called()

    def test_one_comparable_field_mismatch_is_enough_even_if_other_unreadable(self):
        row = old_row(missing_since=datetime(2026, 12, 2))
        _, _, _, insert, update = run_sync([row], [info(created_at_pve=None, mac="BC:24:11:00:00:01")])
        insert.assert_called_once()
        update.assert_not_called()

    def test_mac_case_is_not_a_difference(self):
        row = old_row(missing_since=datetime(2026, 12, 2))
        _, _, _, insert, update = run_sync([row], [info(mac="bc:24:11:aa:bb:cc")])
        update.assert_called_once()
        insert.assert_not_called()

    def test_continuously_visible_row_is_not_identity_checked(self):
        # 一路都看得见的行，同号就是它自己：不核对，按原逻辑更新（与需求一致，见交付说明里的残余缺口）
        row = old_row(missing_since=None)
        _, _, _, insert, update = run_sync([row], [info(created_at_pve=T2)])
        update.assert_called_once()
        insert.assert_not_called()

    def test_new_vmid_is_inserted(self):
        _, _, _, insert, update = run_sync([], [info(vmid=200)])
        insert.assert_called_once()
        update.assert_not_called()


class OverviewManagedScopeTests(unittest.TestCase):
    """已回收 = 机器已从 PVE 清掉、台账只留痕：总览的每一个数都不该数它。"""

    def test_totals_power_and_environments_exclude_recycled(self):
        from app import overview
        cur = MagicMock()
        cur.fetchone.return_value = {k: 0 for k in (
            "sampled_at", "total", "running", "stopped", "unseen", "prod", "test", "dev", "demo",
            "env_unset", "sources", "connected", "last_sync_at")}
        overview._globals(cur)
        sql = cur.execute.call_args.args[0]
        # total、电源三档、环境分布同在一个子查询里，一条 WHERE 管住全部
        self.assertIn("FROM vms WHERE asset_status <> 'recycled'", sql)

    def test_node_counts_exclude_recycled(self):
        from app import overview
        cur = MagicMock()
        cur.fetchall.return_value = []
        overview._node_rows(cur)
        self.assertIn("v.asset_status <> 'recycled'", cur.execute.call_args.args[0])

    def test_recycling_counts_as_leaving_management_exactly_once(self):
        from app import overview
        # 回收确认写一条「资产状态 → 已回收」，算作移出
        self.assertIn("l.field = '资产状态' AND l.new_value = '已回收'", overview.REMOVED_SQL)
        # 事后再把这条已回收的记录删掉，不能第二次扣：删除审计的旧值是当时的资产状态
        self.assertIn("COALESCE(l.old_value, '') <> '已回收'", overview.REMOVED_SQL)

    def test_recycle_and_delete_audit_rows_match_the_condition(self):
        # 判据靠这两个字面值与写审计那一侧对齐，字面值变了这里先报
        self.assertEqual(ledger.ASSET_STATUSES["recycled"], "已回收")


class RecycledLivenessTests(unittest.TestCase):
    def test_recycled_wins_over_every_other_verdict(self):
        for pwd_check, power in [("ok", "running"), ("conn_fail", "running"), ("wrong", "stopped")]:
            with self.subTest(pwd_check=pwd_check, power=power):
                self.assertEqual(
                    liveness.liveness_of(pwd_check, power, True, None, "recycled"), "recycled")
        self.assertEqual(liveness.liveness_of(None, "running", False, None, "recycled"), "recycled")

    def test_other_statuses_are_unchanged(self):
        self.assertEqual(liveness.liveness_of("ok", "running", True, None, "in_use"), "login_ok")
        self.assertEqual(liveness.liveness_of("conn_fail", "running", True, None), "unreachable")

    def test_recycled_is_not_a_kpi_bucket(self):
        # 存活页四张卡的合计靠遍历 LIVENESS_LABEL，这一档不能混进去
        self.assertNotIn("recycled", liveness.LIVENESS_LABEL)

    def test_probe_targets_exclude_recycled_and_superseded(self):
        cur = MagicMock()
        cur.fetchall.return_value = []
        liveness._targets(cur, None)
        sql = cur.execute.call_args.args[0]
        self.assertIn("asset_status <> 'recycled'", sql)
        self.assertIn("superseded_at IS NULL", sql)


if __name__ == "__main__":
    unittest.main()
