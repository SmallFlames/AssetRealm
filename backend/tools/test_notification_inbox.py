"""Regression tests for notification-inbox state transitions; database access is mocked."""
import unittest
import smtplib
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from app import notification_inbox


class RecordingCursor:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchall(self):
        return self.rows


class NotificationInboxTests(unittest.TestCase):
    def test_unchanged_event_does_not_lock_row_with_update(self):
        from datetime import date, datetime
        cur = MagicMock()
        cur.fetchone.return_value = {"id": 1, "state": "open", "severity": "high", "title": "已逾期", "detail": "逾期", "payload": '{"days_left": -3}', "observed_at": datetime(2026, 12, 4)}
        with patch.object(notification_inbox, "_sync_recipients"):
            notification_inbox._create_event(cur, open_key="due:1", kind="due", severity="high", title="已逾期", detail="逾期", target="vm", vm_id=1, source_host_id=1, observed_at=date(2026, 12, 4), payload={"days_left": -3}, origin="live")
        self.assertFalse(any("UPDATE notification_events" in call.args[0] for call in cur.execute.call_args_list))

    def test_due_event_and_email_report_overdue_days(self):
        from datetime import date
        row = {"id": 3, "name": "测试机", "ip": "192.0.2.3", "node": "n", "vmid": 3, "source_host_id": 1, "expiry_date": date(2026, 12, 4), "days_left": -3}
        cur = RecordingCursor([row])
        with patch.object(notification_inbox, "_remind_days", return_value=3), patch.object(notification_inbox, "_create_event", return_value=(1, False)) as create, patch.object(notification_inbox, "_resolve_absent") as resolve:
            notification_inbox._reconcile_due(cur, "live")
        self.assertIn("已逾期 3 天", create.call_args.kwargs["detail"])
        self.assertEqual(create.call_args.kwargs["title"], "测试机 已逾期")
        self.assertIn("due:3:2026-12-04", resolve.call_args.args[2])
        values = notification_inbox._template_values({"kind": "due", "payload": {"expiry_date": "2026-12-04", "days_left": -3}})
        html = notification_inbox.render_mail_template("due", values)
        self.assertIn("服务器已逾期", html)
        self.assertIn("已逾期", html)
        self.assertNotIn("-3", html)

    def test_resolution_concurrent_loser_does_not_write_duplicate_action(self):
        cur = RecordingCursor([{"id": 1, "open_key": "due:1", "state": "open"}])
        cur.rowcount = 0
        with patch.object(notification_inbox, "_action") as action:
            self.assertEqual(notification_inbox._resolve_absent(cur, "due:", set()), 0)
        action.assert_not_called()
        self.assertIn("open_key = %s AND state IN", cur.calls[1][0])

    def test_manual_delivery_is_excluded_from_system_mail_history(self):
        rows = [{"purpose": "initial", "id": 1}, {"purpose": "manual", "id": 2}, {"purpose": "reminder", "id": 3}]
        self.assertEqual([row["id"] for row in notification_inbox._system_email_deliveries(rows)], [1, 3])

    def test_manual_delivery_requires_management_group_and_enabled_email(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        with patch.object(notification_inbox, "session", return_value=nullcontext(conn)), \
             patch.object(notification_inbox, "_is_system_group_member", return_value=False):
            with self.assertRaises(HTTPException) as exc:
                notification_inbox.manual_delivery(1, {"id": 1})
        self.assertEqual(exc.exception.status_code, 403)
        with patch.object(notification_inbox, "session", return_value=nullcontext(conn)), \
             patch.object(notification_inbox, "_is_system_group_member", return_value=True), \
             patch.object(notification_inbox, "_my_recipient"), \
             patch.object(notification_inbox.mail, "read_config", return_value=MagicMock(enabled=False)):
            with self.assertRaises(HTTPException) as exc:
                notification_inbox.manual_delivery(1, {"id": 1})
        self.assertEqual(exc.exception.status_code, 409)
        conn.commit.assert_not_called()

    def test_manual_delivery_rejects_finished_events(self):
        for state in ("closed", "resolved"):
            with self.subTest(state=state):
                conn = MagicMock()
                cur = conn.cursor.return_value.__enter__.return_value
                cur.fetchone.return_value = {"id": 9, "vm_id": 11, "kind": "recycle", "state": state}
                with patch.object(notification_inbox, "session", return_value=nullcontext(conn)), \
                     patch.object(notification_inbox, "_is_system_group_member", return_value=True), \
                     patch.object(notification_inbox, "_my_recipient"), \
                     patch.object(notification_inbox.mail, "read_config", return_value=MagicMock(enabled=True)), \
                     patch.object(notification_inbox.mail, "missing_fields", return_value=[]), \
                     patch.object(notification_inbox, "_recipient_rows") as routing:
                    with self.assertRaises(HTTPException) as exc:
                        notification_inbox.manual_delivery(9, {"id": 1})
                self.assertEqual(exc.exception.status_code, 409)
                routing.assert_not_called()
                conn.commit.assert_not_called()

    def test_manual_delivery_routes_only_current_people_and_is_independent(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect = [{"id": 9, "vm_id": 11, "kind": "due", "state": "open"}, {"id": 101}, {"id": 102}]
        people = [({"id": 1, "username": "ops", "email": "ops@example.test"}, "system_group"),
                  ({"id": 2, "username": "owner", "email": "current@example.test"}, "owner")]
        with patch.object(notification_inbox, "session", return_value=nullcontext(conn)), \
             patch.object(notification_inbox, "_is_system_group_member", return_value=True), \
             patch.object(notification_inbox, "_my_recipient"), \
             patch.object(notification_inbox.mail, "read_config", return_value=MagicMock(enabled=True)), \
             patch.object(notification_inbox.mail, "missing_fields", return_value=[]), \
             patch.object(notification_inbox, "_recipient_rows", return_value=people) as routing, \
             patch.object(notification_inbox, "_action") as action, \
             patch.object(notification_inbox.oplog, "insert") as audit:
            result = notification_inbox.manual_delivery(9, {"id": 1, "username": "ops"})
        self.assertEqual(result["recipient_count"], 2)
        routing.assert_called_once_with(cur, 11, "due")
        inserts = [c for c in cur.execute.call_args_list if "INSERT INTO notification_deliveries" in c.args[0]]
        self.assertEqual(len(inserts), 2)
        self.assertTrue(all("'manual'" in c.args[0] for c in inserts))
        self.assertEqual([c.args[1][3] for c in inserts], ["ops@example.test", "current@example.test"])
        self.assertEqual(action.call_args.args[2], "manual_delivery")
        self.assertEqual(audit.call_args.kwargs["field"], "通知手动投递")
        self.assertEqual(audit.call_args.kwargs["detail"]["notification_id"], 9)
        self.assertFalse(any("UPDATE notification_events" in c.args[0] for c in cur.execute.call_args_list))

    def test_manual_todo_delivery_does_not_group_other_events(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        row = {"id": 17, "kind": "todo", "purpose": "manual", "recipient_email": "ops@example.test"}
        cur.fetchone.return_value = row
        with patch.object(notification_inbox, "session", return_value=nullcontext(conn)):
            batch = notification_inbox._claim_next_email_batch()
        self.assertEqual([r["id"] for r in batch["rows"]], [17])
        self.assertFalse(any("AND e.kind = 'todo' AND d.purpose" in c.args[0] for c in cur.execute.call_args_list))

    def test_manual_delivery_audit_error_prevents_commit(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect = [{"id": 9, "vm_id": None, "kind": "todo", "state": "claimed"}, {"id": 101}]
        with patch.object(notification_inbox, "session", return_value=nullcontext(conn)), \
             patch.object(notification_inbox, "_is_system_group_member", return_value=True), \
             patch.object(notification_inbox, "_my_recipient"), \
             patch.object(notification_inbox.mail, "read_config", return_value=MagicMock(enabled=True)), \
             patch.object(notification_inbox.mail, "missing_fields", return_value=[]), \
             patch.object(notification_inbox, "_recipient_rows", return_value=[({"id": 1, "username": "ops", "email": "ops@example.test"}, "system_group")]), \
             patch.object(notification_inbox.oplog, "insert", side_effect=RuntimeError("audit unavailable")):
            with self.assertRaises(RuntimeError):
                notification_inbox.manual_delivery(9, {"id": 1, "username": "ops"})
        conn.commit.assert_not_called()

    def test_ip_risk_description_and_old_summary_do_not_claim_planned_purpose(self):
        cur = RecordingCursor([{"segment_id": 4, "ip": "198.51.101.1", "state": "conflict", "last_seen_at": None}])
        with patch.object(notification_inbox, "_create_event", return_value=(1, True)) as create, \
             patch.object(notification_inbox, "_resolve_absent"):
            notification_inbox._reconcile_ip_risks(cur, "live")
        self.assertIn("用途待核实", create.call_args.kwargs["detail"])
        row = {"kind": "todo", "purpose": "initial", "resource_label": "198.51.101.1",
               "detail": "地址有应答但未登记。网段用途：测试-开发。",
               "payload": '{"segment_id":4,"ip":"198.51.101.1","state":"conflict"}'}
        _, body, html = notification_inbox._render_delivery({"rows": [row]})
        for content in (body, html):
            self.assertIn("用途待核实", content)
            self.assertNotIn("测试-开发", content)

    def test_mail_reminder_precedes_asset_or_examples(self):
        values = {"preview_text": "测试", "vm_name": "资产甲", "reason_title": "原因甲",
                  "expiry_date": "2099-01-01", "origin_title": "回收原因甲",
                  "todo_detail": "待办摘要甲", "count": 1, "example_count": 1,
                  "action_url": "", "importance_badge": False, "ownerless": False}
        for kind, reminder, asset in (("alert", "原因甲", "资产甲"),
                                      ("due", "2099-01-01", "资产甲"),
                                      ("recycle", "回收原因甲", "资产甲"),
                                      ("todo", "待办摘要甲", "示例地址甲")):
            with self.subTest(kind=kind):
                html = notification_inbox.render_mail_template(kind, values,
                    [{"example_name": "示例地址甲", "example_meta": "测试"}])
                self.assertLess(html.index(reminder), html.index(asset))

    def test_notification_email_audit_records_actual_attempt_and_uncertainty(self):
        from app import mail, audit
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        with patch.object(mail, "connect", return_value=conn), patch.object(mail.oplog, "insert") as audit_insert:
            mail._log("ops@example.test", "告警", mail.MAIL_NOTIFICATION, False, None,
                      "连接中断", "batch:" + "a" * 32, uncertain=True)
        kwargs = audit_insert.call_args.kwargs
        self.assertEqual(kwargs["event_type"], "email_delivery")
        self.assertTrue(kwargs["detail"]["uncertain"])
        self.assertEqual(kwargs["detail"]["result"], "recorded")
        self.assertEqual(kwargs["batch"], "a" * 32)
        self.assertEqual(audit.TYPE_CATEGORY["邮件投递"], "system")
        conn.commit.assert_called_once()

    def test_reminder_position_uses_cycle_key_or_unique_legacy_action(self):
        from datetime import datetime
        at = datetime(2026, 12, 2, 18, 7, 12)
        row = {"purpose": "reminder", "delivery_key": "287:293:reminder:cycle2:3:email", "created_at": at}
        self.assertEqual(notification_inbox._reminder_position(row, []), (2, 3))
        row["delivery_key"] = "287:293:reminder:1:email"
        action = {"action": "reminded", "remind_cycle": 1, "note": "未认领第 1 次催办", "created_at": at}
        self.assertEqual(notification_inbox._reminder_position(row, [action]), (1, 1))
        self.assertEqual(notification_inbox._reminder_position(row, []), (None, None))
        self.assertEqual(notification_inbox._reminder_position(row, [action, action]), (None, None))
        legacy = {**action, "remind_cycle": None}
        self.assertEqual(notification_inbox._reminder_position(row, [legacy]), (0, 1))
        release = {"action": "unclaimed", "created_at": at}
        self.assertEqual(notification_inbox._reminder_position(row, [release, legacy]), (None, None))

    def test_delivery_respects_mail_channel_at_creation(self):
        for enabled, expected in ((False, "'skipped'"), (True, "'queued'")):
            for purpose in ("initial", "reminder"):
                with self.subTest(enabled=enabled, purpose=purpose):
                    cur = MagicMock()
                    with patch.object(notification_inbox.mail, "_raw", return_value=enabled):
                        notification_inbox._delivery(cur, 1, 2, "user@example.test", purpose)
                    sqls = [call.args[0] for call in cur.execute.call_args_list]
                    self.assertIn("'station'", sqls[0])
                    self.assertIn(expected, sqls[1])
                    if not enabled:
                        self.assertNotIn("'queued'", sqls[1])

    def test_cutover_does_not_enqueue_email_even_when_enabled(self):
        cur = MagicMock()
        with patch.object(notification_inbox.mail, "_raw", return_value=True):
            notification_inbox._delivery(cur, 1, 2, "user@example.test", "initial", queue_email=False)
        self.assertEqual(cur.execute.call_count, 1)

    def test_reminder_delivery_keys_include_later_cycle(self):
        cur = MagicMock()
        cur.fetchall.side_effect = [[{"id": 42, "remind_cycle": 3, "vm_id": 1, "kind": "due", "origin": "live"}], [{"id": 5, "recipient_email": "ops@example.test"}]]
        cur.fetchone.return_value = {"n": 0}
        with patch.object(notification_inbox, "_delivery") as delivery, patch.object(notification_inbox, "_action"), patch.object(notification_inbox, "_sync_recipients"):
            notification_inbox._schedule_reminders(cur)
        self.assertEqual(delivery.call_args.args[5], "cycle3:1")

    def test_reminder_goes_to_management_and_vm_owner(self):
        cur = MagicMock()
        cur.fetchall.side_effect = [[{"id": 42, "remind_cycle": 0, "vm_id": 1, "kind": "due", "origin": "live"}],
                                    [{"id": 5, "recipient_email": "ops@example.test"},
                                     {"id": 6, "recipient_email": "owner@example.test"}]]
        cur.fetchone.return_value = {"n": 1}
        with patch.object(notification_inbox, "_delivery") as delivery, patch.object(notification_inbox, "_action"), patch.object(notification_inbox, "_sync_recipients"):
            notification_inbox._schedule_reminders(cur)
        self.assertEqual(delivery.call_count, 2)
        delivery.assert_any_call(cur, 42, 5, "ops@example.test", "reminder", 2)
        delivery.assert_any_call(cur, 42, 6, "owner@example.test", "reminder", 2)
        recipient_query = next(call.args[0] for call in cur.execute.call_args_list if "SELECT r.id, r.recipient_email" in call.args[0])
        self.assertIn("v.owner_user_id=r.user_id", recipient_query)

    def test_mail_pump_limits_concurrency_and_rate(self):
        conn = MagicMock()
        active_future = MagicMock()
        active_future.done.return_value = False
        pool = MagicMock()
        pool.submit.return_value = active_future
        batch = {"rows": [{"id": 1}], "batch_id": "test", "recipient_email": "x@example.test"}
        old_active, old_starts = notification_inbox._mail_active, notification_inbox._mail_starts
        try:
            notification_inbox._mail_active = set()
            notification_inbox._mail_starts = notification_inbox.deque()
            with (patch.object(notification_inbox, "session", return_value=nullcontext(conn)),
                  patch.object(notification_inbox.mail, "read_config", return_value=MagicMock(enabled=True)),
                  patch.object(notification_inbox.mail, "missing_fields", return_value=[]),
                  patch.object(notification_inbox, "MAIL_CONCURRENCY", 1),
                  patch.object(notification_inbox, "MAIL_PER_MINUTE", 1),
                  patch.object(notification_inbox, "_mail_pool", pool),
                  patch.object(notification_inbox, "_claim_next_email_batch", return_value=batch) as claim):
                self.assertEqual(notification_inbox.pump_mail_queue(), 1)
                self.assertEqual(notification_inbox.pump_mail_queue(), 0)
                active_future.done.return_value = True
                active_future.exception.return_value = None
                self.assertEqual(notification_inbox.pump_mail_queue(), 0)
                claim.assert_called_once()
        finally:
            notification_inbox._mail_active, notification_inbox._mail_starts = old_active, old_starts

    def test_smtp_disconnect_during_send_is_uncertain(self):
        cfg = notification_inbox.mail.EmailConfig(True, "smtp.example.test", 465, "sender@example.test", "secret")
        smtp = MagicMock()
        smtp.sendmail.side_effect = smtplib.SMTPServerDisconnected("lost connection")
        with patch.object(notification_inbox.mail.smtplib, "SMTP_SSL", return_value=smtp):
            result, _ = notification_inbox.mail._deliver(cfg, "password", ["to@example.test"], "主题", "正文")
        self.assertFalse(result.ok)
        self.assertTrue(result.uncertain)

    def test_smtp_explicit_rejection_is_known_failure(self):
        cfg = notification_inbox.mail.EmailConfig(True, "smtp.example.test", 465, "sender@example.test", "secret")
        smtp = MagicMock()
        smtp.sendmail.side_effect = smtplib.SMTPDataError(451, b"try again")
        with patch.object(notification_inbox.mail.smtplib, "SMTP_SSL", return_value=smtp):
            result, _ = notification_inbox.mail._deliver(cfg, "password", ["to@example.test"], "主题", "正文")
        self.assertFalse(result.ok)
        self.assertFalse(result.uncertain)

    def test_uncertain_smtp_result_is_not_retried(self):
        row = {"id": 1, "kind": "alert", "purpose": "initial", "batch_id": "abc"}
        batch = {"rows": [row], "recipient_email": "owner@example.test", "batch_id": "abc"}
        with (patch.object(notification_inbox, "_render_delivery", return_value=("主题", "正文", "html")),
              patch.object(notification_inbox, "_filter_obsolete_reminders", return_value=True),
              patch.object(notification_inbox.mail, "send", return_value={"ok": False, "uncertain": True}),
              patch.object(notification_inbox, "_finish_delivery_batch") as finish):
            notification_inbox._send_claimed_batch(batch)
        finish.assert_called_once_with([row], False, "投递结果不确定，请核查邮件记录", blocked=True)

    def test_obsolete_reminder_never_sent(self):
        row = {"id": 1, "kind": "alert", "purpose": "reminder", "batch_id": "abc"}
        batch = {"rows": [row], "recipient_email": "owner@example.test", "batch_id": "abc"}
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = [{"id": 1, "state": "claimed", "eligible": 1}]
        with (patch.object(notification_inbox, "session", return_value=nullcontext(conn)),
              patch.object(notification_inbox.mail, "send") as send):
            notification_inbox._send_claimed_batch(batch)
        send.assert_not_called()
        self.assertEqual(batch["rows"], [])
        self.assertTrue(any("催办已取消" in str(c.args[1]) for c in cur.execute.call_args_list if len(c.args) > 1))

    def test_queued_mail_for_former_owner_is_cancelled_before_send(self):
        for purpose in ("initial", "reminder"):
            with self.subTest(purpose=purpose):
                row = {"id": 1, "kind": "due", "purpose": purpose, "batch_id": "abc"}
                batch = {"rows": [row], "recipient_email": "old@example.test", "batch_id": "abc"}
                conn = MagicMock()
                cur = conn.cursor.return_value.__enter__.return_value
                cur.fetchall.return_value = [{"id": 1, "state": "open", "eligible": 0}]
                with (patch.object(notification_inbox, "session", return_value=nullcontext(conn)),
                      patch.object(notification_inbox.mail, "send") as send):
                    notification_inbox._send_claimed_batch(batch)
                send.assert_not_called()
                self.assertEqual(batch["rows"], [])
                self.assertTrue(any("收件人已不具备当前投递资格" in str(c.args[1]) for c in cur.execute.call_args_list if len(c.args) > 1))

    def test_disabled_mail_never_claims_queue(self):
        conn = MagicMock()
        with (patch.object(notification_inbox, "session", return_value=nullcontext(conn)),
              patch.object(notification_inbox.mail, "read_config", return_value=MagicMock(enabled=False)),
              patch.object(notification_inbox, "_claim_next_email_batch") as claim):
            self.assertEqual(notification_inbox.pump_mail_queue(), 0)
        claim.assert_not_called()

    def test_email_queue_includes_vm_owners(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"id": 1, "kind": "alert", "recipient_email": "owner@example.test"}
        with patch.object(notification_inbox, "session", return_value=nullcontext(conn)):
            batch = notification_inbox._claim_next_email_batch()
        selection = next(c.args[0] for c in cursor.execute.call_args_list if "LIMIT 1 FOR UPDATE" in c.args[0])
        self.assertNotIn("recipient_role = 'system_group'", selection)
        self.assertEqual(batch["recipient_email"], "owner@example.test")

    def test_asset_mail_fields_match_ledger(self):
        row = {"kind": "alert", "purpose": "initial", "title": "机器告警", "detail": "认证失败",
               "severity": "high", "payload": {"verdict": "auth_failed", "ip": "192.0.2.1"},
               "owner_type": "team", "owner_object": "运维团队", "owner_name": "张三",
               "importance": "normal", "env": "test", "asset_purpose": "测试"}
        for kind in ("alert", "due", "recycle"):
            row["kind"] = kind
            with self.subTest(kind=kind):
                values = notification_inbox._template_values(row)
                self.assertEqual((values["owner_object_label"], values["asset_owner_label"],
                                  values["importance_label"], values["purpose_text"]),
                                 ("运维团队", "张三", "一般", "测试"))
                html = notification_inbox._render_delivery({"rows": [row]})[2]
                for value in ("运维团队", "张三", "一般", "用途说明", "IP地址"):
                    self.assertIn(value, html)
                self.assertNotIn(">节点</td>", html)
        row.update(kind="due", owner_name=None)
        self.assertTrue(notification_inbox._template_values(row)["ownerless"])

    def test_notification_subjects_match_requested_wording(self):
        cases = [
            ("alert", "unreachable", "主机连通异常！", "连通异常-⌈催办⌋"),
            ("alert", "auth_failed", "主机认证失败！", "认证失败-⌈催办⌋"),
            ("alert", "auth_timeout", "主机认证超时！", "认证超时-⌈催办⌋"),
            ("alert", "key_changed", "主机密钥变化！", "密钥变化-⌈催办⌋"),
            ("due", None, "资产到期提醒！", "资产到期-⌈催办⌋"),
            ("recycle", None, "资产回收提醒！", "资产回收-⌈催办⌋"),
        ]
        for kind, verdict, initial, reminder in cases:
            for purpose, expected in (("initial", initial), ("reminder", reminder)):
                row = {"kind": kind, "payload": {"verdict": verdict}, "purpose": purpose,
                       "title": "测试", "detail": "测试", "severity": "high"}
                with self.subTest(kind=kind, verdict=verdict, purpose=purpose):
                    subject, _, _ = notification_inbox._render_delivery({"rows": [row]})
                    self.assertEqual(subject, "AssetRealm " + expected)
        row = {"kind": "todo", "purpose": "initial", "title": "测试", "detail": "测试"}
        self.assertEqual(notification_inbox._render_delivery({"rows": [row] * 276})[0], "AssetRealm 待办汇总：276条")
        row["purpose"] = "reminder"
        self.assertEqual(notification_inbox._render_delivery({"rows": [row] * 274})[0], "AssetRealm 待办-⌈催办⌋：274条")

    def test_todo_claim_groups_due_rows_for_same_user_and_purpose(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        first = {"id": 41, "attempts": 0, "recipient_id": 401, "recipient_user_id": 7,
                 "recipient_email": "ops@example.test", "event_id": 101, "kind": "todo", "purpose": "initial"}
        second = {"id": 42, "attempts": 1, "recipient_id": 402, "recipient_user_id": 7,
                  "recipient_email": "ops@example.test", "event_id": 102, "kind": "todo", "purpose": "initial"}
        cursor.fetchone.return_value = first
        cursor.fetchall.return_value = [first, second]
        with patch.object(notification_inbox, "session", return_value=nullcontext(conn)):
            batch = notification_inbox._claim_next_email_batch()

        self.assertEqual([row["id"] for row in batch["rows"]], [41, 42])
        group_query = next(call for call in cursor.execute.call_args_list if "e.kind = 'todo'" in call.args[0])
        self.assertEqual(group_query.args[1], ("initial", 7, "ops@example.test"))
        claim_query = next(call for call in cursor.execute.call_args_list if "SET status = 'sending'" in call.args[0])
        self.assertEqual(claim_query.args[1][1:], [41, 42])
        self.assertEqual(first["batch_id"], second["batch_id"])

    def test_dispatch_sends_one_summary_and_finishes_each_delivery(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        conn.cursor.return_value.__enter__.return_value = cursor
        rows = [
            {"id": 51, "attempts": 0, "event_id": 201, "kind": "todo", "purpose": "initial",
             "severity": "medium", "title": "地址待核对：192.0.2.1", "detail": "有应答但未登记",
             "resource_label": "192.0.2.1", "payload": {"ip": "192.0.2.1", "purpose": "开发网"}},
            {"id": 52, "attempts": 0, "event_id": 202, "kind": "todo", "purpose": "initial",
             "severity": "medium", "title": "地址待核对：192.0.2.2", "detail": "已登记但无应答",
             "resource_label": "192.0.2.2", "payload": {"ip": "192.0.2.2", "purpose": "测试网"}},
        ]
        batch = {"rows": rows, "recipient_email": "ops@example.test", "batch_id": "testbatch"}
        with (patch.object(notification_inbox, "session", return_value=nullcontext(conn)),
              patch.object(notification_inbox, "_release_expired_claims"),
              patch.object(notification_inbox, "_schedule_reminders"),
              patch.object(notification_inbox.mail, "read_config", return_value=MagicMock(enabled=True)),
              patch.object(notification_inbox, "_claim_next_email_batch", side_effect=[batch, None]),
              patch.object(notification_inbox, "_filter_obsolete_reminders", return_value=True),
              patch.object(notification_inbox.mail, "send", return_value={"ok": True, "detail": "accepted"}) as send,
              patch.object(notification_inbox, "_finish_delivery_batch") as finish):
            self.assertEqual(notification_inbox.dispatch_due(limit=5), 1)

        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[0], ["ops@example.test"])
        self.assertEqual(send.call_args.args[3], notification_inbox.mail.MAIL_NOTIFICATION)
        self.assertIn("待办汇总", send.call_args.args[1])
        self.assertIn("192.0.2.1", send.call_args.kwargs["html_body"])
        self.assertIn("192.0.2.2", send.call_args.kwargs["html_body"])
        finish.assert_called_once_with(rows, True, None)

    def test_all_authored_html_templates_render_without_unresolved_tokens(self):
        values = {
            "preview_text": "检查预览", "todo_title": "待办汇总", "count_label": "待核对",
            "todo_detail": "共 1 条", "count": 1, "example_count": 1,
            "action_url": "https://assetrealm.example/notifications", "action_label": "去通知中心",
            "refresh_note": "系统生成", "vm_name": "测试资产", "env_label": "生产",
            "importance_badge": True, "importance_label": "重要", "owner_type_label": "团队",
            "owner_object_label": "平台组", "purpose_text": "测试用途", "ip": "192.0.2.1",
            "node": "node-1", "checked_at": "2026-12-02", "liveness_label": "unreachable",
            "reason_title": "不可达", "reason_text": "连接无响应", "expiry_date": "2026-12-10",
            "days_left": 8, "ownerless": False, "origin_title": "回收处置提醒",
            "origin_text": "等待处置", "deadline": "2026-12-10",
        }
        example = [{"example_name": "<asset>", "example_meta": "开发网 & 无响应"}]
        for kind in ("alert", "due", "recycle", "todo"):
            rendered = notification_inbox.render_mail_template(kind, values, example)
            self.assertNotIn("{{", rendered)
            self.assertNotIn("<!-- IF", rendered)
            self.assertIn("data:image/png;base64,", rendered)
            if kind == "todo":
                self.assertIn("&lt;asset&gt;", rendered)

    def test_closed_event_holds_open_key_until_the_fact_recovers(self):
        cursor = RecordingCursor([
            {"id": 11, "open_key": "liveness:7", "state": "closed"},
            {"id": 12, "open_key": "liveness:8", "state": "open"},
        ])
        with patch.object(notification_inbox, "_action") as action:
            count = notification_inbox._resolve_absent(cursor, "liveness:", set())

        self.assertEqual(count, 1)
        sql = "\n".join(call[0] for call in cursor.calls)
        self.assertIn("SET open_key = NULL WHERE id = %s AND state = 'closed'", sql)
        self.assertIn("SET state = 'resolved'", sql)
        action.assert_any_call(cursor, 11, "condition_cleared", note="人工关闭后，系统检测到触发事实已恢复")
        action.assert_any_call(cursor, 12, "resolved", note="系统检测到触发事实已恢复")

    def test_vanished_key_closes_instead_of_resolving(self):
        """对象在数据源消失（missing_since 非空/vm_id 变 NULL）时不能说"已恢复"：
        见 `_reconcile_liveness` 顶注——这条路径走 closed，不走 resolved。"""
        cursor = RecordingCursor([
            {"id": 21, "open_key": "liveness:9", "state": "open"},
            {"id": 22, "open_key": "liveness:10", "state": "open"},
        ])
        with patch.object(notification_inbox, "_action") as action:
            count = notification_inbox._resolve_absent(
                cursor, "liveness:", set(), {"liveness:9"})

        # 返回值只数真正的 resolved，vanished 走的是另一条分支，不计入这个计数
        self.assertEqual(count, 1)
        calls_by_id = {}
        for sql, params in cursor.calls:
            if "UPDATE notification_events" in sql and params:
                calls_by_id[params[-2] if "resolution_note = %s" in sql else params[0]] = (sql, params)
        self.assertIn("state = 'closed'", calls_by_id[21][0])
        self.assertIn("对象在数据源消失", calls_by_id[21][1][0])
        self.assertIn("state = 'resolved'", calls_by_id[22][0])
        action.assert_any_call(cursor, 21, "closed",
                               note="对象在数据源消失，系统自动关闭（非问题恢复）")
        action.assert_any_call(cursor, 22, "resolved", note="系统检测到触发事实已恢复")

    def test_recycled_liveness_event_is_closed_as_retired_not_recovered(self):
        cursor = RecordingCursor([{"id": 25, "open_key": "liveness:226", "state": "claimed"}])
        with patch.object(notification_inbox, "_action") as action:
            count = notification_inbox._resolve_absent(cursor, "liveness:", set(), set(), {"liveness:226"})
        self.assertEqual(count, 0)
        self.assertIn("state = 'closed'", cursor.calls[1][0])
        self.assertIn("资产已回收", cursor.calls[1][1][0])
        action.assert_called_once_with(cursor, 25, "closed", note="资产已回收，停止存活监控（非问题恢复）")

    def test_email_retry_backoff_uses_pre_increment_attempts(self):
        """`attempts` 在 `_finish_delivery` 收到时是"这次尝试之前失败过几次"（见函数顶注）：
        第一次失败（attempts=0）应该退避 5 分钟（EMAIL_RETRY[0]），不是上一版错位出来的 2 小时。"""
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        with patch.object(notification_inbox, "session", return_value=nullcontext(conn)):
            notification_inbox._finish_delivery({"id": 5, "attempts": 0}, False, "连接超时")

        sql, params = cursor.execute.call_args[0]
        self.assertIn("status = 'queued'", sql)
        self.assertEqual(params[1], int(notification_inbox.EMAIL_RETRY[0].total_seconds()))

    def test_409_from_mail_config_does_not_block_permanently(self):
        """邮件开关关闭/配置不全是系统侧随时可能被补好的状态，不该判定为终态 blocked——
        `dispatch_due` 捕获 HTTPException 后不再传 `blocked=True`，这里直接测 `_finish_delivery`
        在未传 `blocked` 时，409 对应的错误文案也走普通重试退避。"""
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        with patch.object(notification_inbox, "session", return_value=nullcontext(conn)):
            notification_inbox._finish_delivery(
                {"id": 6, "attempts": 0}, False, "邮件通知开关是关闭的，先在系统设置里打开再发送")

        sql, _ = cursor.execute.call_args[0]
        self.assertIn("status = 'queued'", sql)
        self.assertNotIn("blocked", sql)

    def test_claim_timeout_releases_without_erasing_history(self):
        """超时退回只改状态、不删认领历史：`notification_actions` 里原来那条 claimed
        记录不受影响，这里只追加一条新的 unclaimed。"""
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = [{"id": 31, "claimed_by": 7}]
        cursor.rowcount = 1
        with patch.object(notification_inbox, "_action") as action:
            count = notification_inbox._release_expired_claims(cursor)

        self.assertEqual(count, 1)
        update_sql = next(
            call.args[0] for call in cursor.execute.call_args_list
            if "UPDATE notification_events" in call.args[0]
        )
        self.assertIn("state = 'open'", update_sql)
        self.assertIn("claimed_by = NULL", update_sql)
        # remind_cycle 必须 +1：否则退回 open 之后，上一轮已经催满 7 次的周期号没变，
        # 下一次 `_schedule_reminders` 会立刻判定"这个周期已经催过 7 次"而继续按下不催。
        self.assertIn("remind_cycle = remind_cycle + 1", update_sql)
        action.assert_called_once_with(
            cursor, 31, "unclaimed",
            note="认领超过 48 小时未关闭，系统自动退回待认领，催办重新计数")

    def test_reminder_below_cap_sends_and_tags_current_cycle(self):
        """没撞上限时正常发催办：sequence 是"这个周期已经催过几次 + 1"，写进 action 的
        remind_cycle 原样是事件当前所在的周期号（不是写死的 0）。"""
        cursor = MagicMock()
        cursor.fetchall.side_effect = [
            [{"id": 51, "remind_cycle": 2, "vm_id": 1, "kind": "due", "origin": "live"}],
            [{"id": 901, "recipient_email": "a@x.com"}],   # 这个事件的收件人
        ]
        cursor.fetchone.return_value = {"n": 3}  # 本周期已经催过 3 次
        with patch.object(notification_inbox, "_sync_recipients"), patch.object(notification_inbox, "_action") as action, \
             patch.object(notification_inbox, "_delivery") as delivery:
            notification_inbox._schedule_reminders(cursor)

        delivery.assert_called_once_with(cursor, 51, 901, "a@x.com", "reminder", "cycle2:4")
        action.assert_called_once_with(
            cursor, 51, "reminded",
            note=f"未认领第 4 次催办（本周期上限 {notification_inbox.REMIND_CYCLE_LIMIT} 次）",
            remind_cycle=2)

    def test_reminder_cycle_stops_at_seven_and_restarts_after_release(self):
        """24 小时一次催办，同一周期最多 7 次：撞上限只停发邮件、停刷新 next_remind_at，
        事件仍是 open；一旦这个周期号往前走一格（认领超时退回），`_schedule_reminders`
        按新周期号重新从 0 数起，相当于重新开始催办。"""
        cursor = MagicMock()
        cursor.fetchall.return_value = [{"id": 41, "remind_cycle": 3}]
        cursor.fetchone.return_value = {"n": notification_inbox.REMIND_CYCLE_LIMIT}
        with patch.object(notification_inbox, "_action") as action, \
             patch.object(notification_inbox, "_delivery") as delivery:
            sent = notification_inbox._schedule_reminders(cursor)

        self.assertEqual(sent, 1)  # 返回值是"过了到点判据的事件数"，不是"真的发出去几条"
        action.assert_not_called()
        delivery.assert_not_called()
        capped_sql = next(
            call.args[0] for call in cursor.execute.call_args_list
            if "UPDATE notification_events SET next_remind_at = NULL" in call.args[0]
        )
        self.assertIn("WHERE id = %s", capped_sql)
        # 计数 SQL 必须按 (event_id, remind_cycle) 这一对过滤，不是只按 event_id：
        # 否则退回之后旧周期攒下的 7 次会被继续数进新周期，永远触发不了重新催办。
        count_sql = next(
            call.args[0] for call in cursor.execute.call_args_list
            if "action = 'reminded'" in call.args[0]
        )
        self.assertIn("remind_cycle = %s", count_sql)

    def test_only_the_claimant_can_close_a_claimed_event(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"state": "claimed", "claimed_by": 7}
        cursor.execute.side_effect = lambda *_: 1
        cursor.rowcount = 1
        user = {"id": 7, "username": "handler", "display_name": "处理人"}
        body = notification_inbox.ActionIn(note="已登记例外，等待维护窗口")
        with (patch.object(notification_inbox, "session", return_value=nullcontext(conn)),
              patch.object(notification_inbox, "_is_system_group_member", return_value=True),
              patch.object(notification_inbox, "_my_recipient"),
              patch.object(notification_inbox, "_action") as action):
            self.assertEqual(notification_inbox.close(21, body, user), {"ok": True})

        update_sql = next(sql for sql, _ in cursor.execute.call_args_list if "UPDATE notification_events" in sql[0])
        self.assertNotIn("open_key = NULL", update_sql[0])
        self.assertIn("claimed_by = %s", update_sql[0])
        action.assert_called_once_with(cursor, 21, "closed", user, "已登记例外，等待维护窗口")

    def test_open_event_cannot_skip_claim(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"state": "open", "claimed_by": None}
        with (patch.object(notification_inbox, "session", return_value=nullcontext(conn)),
              patch.object(notification_inbox, "_is_system_group_member", return_value=True),
              patch.object(notification_inbox, "_my_recipient")):
            with self.assertRaisesRegex(HTTPException, "请先认领事件"):
                notification_inbox.close(21, notification_inbox.ActionIn(note="不能跳过认领"), {"id": 7})

    def test_claim_auto_acknowledges_only_the_claimant(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"severity": "medium", "state": "open"}
        cursor.rowcount = 1
        user = {"id": 7, "username": "handler", "display_name": "处理人"}
        recipient = {"id": 31, "acknowledged_at": None, "read_at": None}
        with (patch.object(notification_inbox, "session", return_value=nullcontext(conn)),
              patch.object(notification_inbox, "_is_system_group_member", return_value=True),
              patch.object(notification_inbox, "_my_recipient", return_value=recipient),
              patch.object(notification_inbox, "_action") as action):
            self.assertEqual(notification_inbox.claim(21, notification_inbox.ActionIn(), user), {"ok": True})

        recipient_update = next(
            call for call in cursor.execute.call_args_list
            if "UPDATE notification_recipients SET acknowledged_at" in call.args[0]
        )
        self.assertEqual(recipient_update.args[1], (31,))
        action.assert_any_call(cursor, 21, "acknowledged", user, "随认领自动确认已知悉")
        action.assert_any_call(cursor, 21, "claimed", user, None)


if __name__ == "__main__":
    unittest.main()
