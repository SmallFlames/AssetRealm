import unittest
from contextlib import nullcontext
from unittest.mock import MagicMock, patch
from datetime import datetime
from fastapi import HTTPException
from pydantic import ValidationError
from app import recycle
from app import notification_inbox
from app import ledger

class RecycleApplicationTests(unittest.TestCase):
    def test_pending_application_blocks_ledger_deletion(self):
        conn=MagicMock()
        cur=conn.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect=[{'asset_status':'stopped'}, {'id':7}]
        with patch.object(ledger,'session',return_value=nullcontext(conn)), patch.object(ledger,'_vm_or_404',return_value={'id':4,'asset_status':'stopped'}):
            with self.assertRaises(HTTPException) as exc:
                ledger.delete_vm(4,{'id':9,'role':'editor','username':'editor'})
        self.assertEqual(exc.exception.status_code,409)
        self.assertFalse(any('DELETE FROM vms' in c.args[0] for c in cur.execute.call_args_list))

    def test_recycle_notification_uses_application_reason(self):
        cur=MagicMock()
        cur.fetchall.return_value=[{'item_id':7,'vm_id':4,'reason':'manual','application_reason':'用户不再使用','marked_at':datetime(2026,12,7),'deadline':None,'vm_snapshot_name':'vm','name':'vm','ip':'192.0.2.4','node':'n','vmid':4,'source_host_id':1}]
        with patch.object(notification_inbox,'_create_event',return_value=(1,True)) as create, patch.object(notification_inbox,'_resolve_absent'):
            notification_inbox._reconcile_recycle(cur,'live')
        self.assertEqual(create.call_args.kwargs['kind'],'recycle')
        self.assertIn('用户不再使用',create.call_args.kwargs['detail'])
        self.assertEqual(create.call_args.kwargs['vm_id'],4)

    def test_reason_is_required(self):
        for value in (None, '', '   '):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                recycle.MarkIn(vm_id=1, note=value)

    def test_in_use_and_missing_assets_are_rejected(self):
        for status, missing in [('in_use', None), ('stopped', '2026-12-01')]:
            conn = MagicMock()
            with patch.object(recycle, 'session', return_value=nullcontext(conn)), patch.object(recycle, '_get_vm', return_value={'id': 4, 'asset_status': status, 'missing_since': missing}):
                with self.assertRaises(HTTPException) as exc:
                    recycle.mark_item(recycle.MarkIn(vm_id=4, note='用户不再使用'), {'id': 9, 'role': 'editor', 'username': 'editor'})
            self.assertEqual(exc.exception.status_code, 409)

    def test_non_management_cannot_manage_recycle(self):
        conn=MagicMock()
        with patch.object(recycle,'session',return_value=nullcontext(conn)), patch.object(recycle,'_is_management',return_value=False):
            with self.assertRaises(HTTPException) as exc:
                recycle.act_item(3,recycle.ActionIn(action='cancel',note='不回收'),{'id':3,'role':'admin'})
        self.assertEqual(exc.exception.status_code,403)

    def test_duplicate_application_is_rejected(self):
        conn=MagicMock()
        with patch.object(recycle,'session',return_value=nullcontext(conn)), patch.object(recycle,'_get_vm',return_value={'id':4,'asset_status':'stopped','missing_since':None}), patch.object(recycle,'_open_item',return_value={'id':7}):
            with self.assertRaises(HTTPException) as exc:
                recycle.mark_item(recycle.MarkIn(vm_id=4,note='用户不再使用'),{'id':9,'role':'editor','username':'editor'})
        self.assertEqual(exc.exception.status_code,409)

    def test_application_reason_is_separate_from_dispose_note(self):
        cursor=MagicMock(); cursor.lastrowid=7
        recycle._insert_item(cursor, {'id':4,'name':'vm','node':'n','vmid':4}, 'manual', {'id':9}, '用户不再使用', None, False)
        self.assertIn('application_reason',cursor.execute.call_args.args[0])
        self.assertNotIn('dispose_note',cursor.execute.call_args.args[0])
        self.assertEqual(cursor.execute.call_args.args[1][-1], '用户不再使用')

if __name__ == '__main__': unittest.main()
