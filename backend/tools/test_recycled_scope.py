"""已回收 = 机器已从 PVE 清掉、台账只留痕：除台账页自己，全站其余地方都不把它当资产。

不连库：游标是 MagicMock，断言的是发出去的 SQL 带了排除条件，以及回收清单的存活结论。
"""
import unittest
from unittest.mock import MagicMock

from app import masterdata, recycle, scan, segments


def all_sql(cur) -> list[str]:
    return [c.args[0] for c in cur.execute.call_args_list]


class AddressOccupancyTests(unittest.TestCase):
    def test_ledger_ips_skip_recycled_main_and_extra_addresses(self):
        cur = MagicMock()
        cur.fetchall.return_value = []
        segments._ledger_ips(cur)
        main_sql, extra_sql = all_sql(cur)
        self.assertIn("asset_status <> 'recycled'", main_sql)
        # 附加地址在 vm_ips 里，要连回 vms 才知道这台机器回没回收
        self.assertIn("JOIN vms v ON v.id = i.vm_id", extra_sql)
        self.assertIn("v.asset_status <> 'recycled'", extra_sql)

    def test_ledger_ips_still_dedupes_and_parses(self):
        cur = MagicMock()
        cur.fetchall.side_effect = [[{"ip": "192.0.2.5"}, {"ip": "bad"}], [{"ip": "192.0.2.5"}]]
        self.assertEqual(len(segments._ledger_ips(cur)), 1)

    def test_scan_attribution_skips_recycled_in_both_branches(self):
        cur = MagicMock()
        cur.fetchall.return_value = []
        scan._assets_map(cur)
        sql = all_sql(cur)[0]
        self.assertEqual(sql.count("asset_status <> 'recycled'"), 2)


class OwnerCountTests(unittest.TestCase):
    def test_team_and_project_counts_exclude_recycled(self):
        # 置顶团队（全部机器）和普通团队、项目三处计数，缺一处数就对不上
        self.assertEqual(masterdata.TEAM_SELECT.count("asset_status <> 'recycled'"), 2)
        self.assertEqual(masterdata.PROJECT_SELECT.count("asset_status <> 'recycled'"), 1)


class RecycleListLivenessTests(unittest.TestCase):
    def row(self, **over):
        base = {"id": 1, "vm_id": 4, "name": "vm", "node": "n1", "vmid": 105, "ip": "192.0.2.5",
                "asset_status": "recycled", "origin": "manual", "pwd_check": "conn_fail",
                "power_state": "running", "has_pwd": 1, "probe_reason": None}
        base.update(over)
        return base

    def liveness_of_row(self, row):
        # _row_out 要的字段很多，这里只验存活两栏：用 try 之外的最小实现不现实，
        # 直接走公开判据函数，保证与 recycle 里的调用同参
        from app import liveness
        return liveness.liveness_of(row["pwd_check"], row["power_state"], bool(row["has_pwd"]),
                                    row["probe_reason"], row["asset_status"])

    def test_recycled_row_has_no_stale_verdict(self):
        self.assertEqual(self.liveness_of_row(self.row()), "recycled")

    def test_label_is_a_dash(self):
        from app import liveness
        self.assertEqual(liveness.RECYCLED_LABEL, "—")

    def test_recycle_module_passes_asset_status_to_the_verdict(self):
        import inspect
        src = inspect.getsource(recycle._row_out)
        self.assertIn("r.get(\"probe_reason\"), status)", src)

    def test_non_recycled_rows_keep_their_verdict(self):
        self.assertEqual(self.liveness_of_row(self.row(asset_status="stopped")), "unreachable")


if __name__ == "__main__":
    unittest.main()
