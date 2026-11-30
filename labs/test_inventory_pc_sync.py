"""Focused tests for Inventory status and assigned PC condition synchronization."""
from datetime import time

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from issues.models import Issue
from labs.models import InventoryItem, Lab, MaintenanceLog, PC
from labs.inventory_pc_sync import sync_pc_for_equipment


class InventoryPCSyncTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Sync Lab', opening_time=time(7), closing_time=time(21))
        cls.admin = get_user_model().objects.create_user(
            email='inv-pc-sync@example.test', password='testpass123',
            role='admin', email_verified=True)

    def setUp(self):
        self.client.force_login(self.admin)
        self.pc = PC.objects.create(
            lab=self.lab, pc_id='SYNC-PC-01', status='offline')
        self.other = PC.objects.create(
            lab=self.lab, pc_id='SYNC-PC-02', status='online')
        self.monitor = InventoryItem.objects.create(
            lab=self.lab, name='Monitor', category='Monitor',
            asset_type='monitor', asset_tag='SYNC-MON-01',
            assigned_pc=self.pc, quantity=1, condition='good', status='in_service')

    def set_status(self, item, status):
        return self.client.post(reverse('inventory_status_update', args=[item.pk]),
                                {'status': status, 'reason': 'Test change'})

    def test_under_maintenance_updates_linked_pc_without_forcing_offline(self):
        self.set_status(self.monitor, 'under_maintenance')
        self.monitor.refresh_from_db()
        self.pc.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual(self.monitor.status, 'under_maintenance')
        self.assertEqual((self.pc.condition, self.pc.status), ('maintenance', 'offline'))
        self.assertEqual((self.other.condition, self.other.status), ('', 'online'))

    def test_in_service_clears_only_inventory_owned_pc_condition(self):
        self.set_status(self.monitor, 'under_maintenance')
        log = MaintenanceLog.objects.get(equipment=self.monitor, completed=False)
        self.set_status(self.monitor, 'in_service')
        self.monitor.refresh_from_db()
        self.assertEqual(self.monitor.status, 'under_maintenance')
        from labs.maintenance_workflows import complete_maintenance
        complete_maintenance(log, self.admin, timezone.localdate(), 'fixed', 'Repaired monitor', 'good')
        self.pc.refresh_from_db()
        self.monitor.refresh_from_db()
        self.assertEqual(self.monitor.status, 'in_service')
        self.assertEqual((self.pc.condition, self.pc.status), ('', 'offline'))

    def test_retired_asset_is_read_only_and_existing_restriction_is_preserved(self):
        self.set_status(self.monitor, 'retired')
        self.pc.refresh_from_db()
        self.monitor.refresh_from_db()
        self.assertEqual(self.monitor.status, 'retired')
        self.assertEqual(self.pc.condition, 'issue')
        # The retired equipment detail cleanup intentionally blocks the old
        # restore-through-status-endpoint action, including direct POST requests.
        response = self.set_status(self.monitor, 'in_service')
        self.assertEqual(response.status_code, 403)
        self.monitor.refresh_from_db()
        self.pc.refresh_from_db()
        self.assertEqual(self.monitor.status, 'retired')
        # Backend condition is retained for dependent workflows. The separate
        # PC Power Status page still displays monitoring-only information.
        self.assertEqual((self.pc.condition, self.pc.status), ('issue', 'offline'))

    def test_other_unavailable_equipment_keeps_pc_restricted(self):
        keyboard = InventoryItem.objects.create(
            lab=self.lab, name='Keyboard', category='Keyboard',
            asset_type='keyboard', asset_tag='SYNC-KB-01',
            assigned_pc=self.pc, quantity=1, condition='good', status='in_service')
        self.set_status(keyboard, 'retired')
        self.set_status(self.monitor, 'under_maintenance')
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.condition, 'maintenance')
        self.set_status(self.monitor, 'in_service')
        self.monitor.refresh_from_db()
        self.assertEqual(self.monitor.status, 'under_maintenance')
        from labs.maintenance_workflows import complete_maintenance
        log = MaintenanceLog.objects.get(equipment=self.monitor, completed=False)
        complete_maintenance(log, self.admin, timezone.localdate(), 'fixed', 'Repaired monitor', 'good')
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.condition, 'issue')  # keyboard still retired

    def test_in_service_cannot_bypass_active_maintenance(self):
        self.set_status(self.monitor, 'under_maintenance')
        log = MaintenanceLog.objects.create(
            equipment=self.monitor, pc=self.pc,
            maintenance_date=timezone.localdate(),
            started_on=timezone.localdate(),
            problem='Work in progress', completed=False)
        self.set_status(self.monitor, 'in_service')
        self.monitor.refresh_from_db()
        self.pc.refresh_from_db()
        self.assertEqual(self.monitor.status, 'under_maintenance')
        self.assertEqual(self.pc.condition, 'maintenance')
        self.assertFalse(MaintenanceLog.objects.get(pk=log.pk).completed)

    def test_in_service_cannot_resolve_issue_implicitly(self):
        issue = Issue.objects.create(
            lab=self.lab, asset=self.monitor, pc=self.pc,
            title='Monitor not responding', status='open')
        self.set_status(self.monitor, 'under_maintenance')
        self.set_status(self.monitor, 'in_service')
        self.pc.refresh_from_db()
        self.monitor.refresh_from_db()
        issue.refresh_from_db()
        self.assertEqual(issue.status, 'open')
        self.assertEqual(self.monitor.status, 'under_maintenance')
        self.assertEqual(self.pc.condition, 'maintenance')

    def test_existing_manual_pc_condition_is_not_cleared_by_inventory(self):
        PC.objects.filter(pk=self.pc.pk).update(
            condition='issue', condition_reason='Whole PC cannot boot')
        self.set_status(self.monitor, 'under_maintenance')
        self.set_status(self.monitor, 'in_service')
        self.monitor.refresh_from_db()
        self.pc.refresh_from_db()
        self.assertEqual(self.monitor.status, 'under_maintenance')  # active log still blocks
        self.assertEqual(self.pc.condition, 'issue')
        self.assertEqual(self.pc.condition_reason, 'Whole PC cannot boot')

    def test_moving_equipment_recomputes_old_and_new_workstations(self):
        self.set_status(self.monitor, 'under_maintenance')
        response = self.client.post(
            reverse('inventory_update', args=[self.monitor.pk]),
            {
                'asset_type': 'monitor',
                'asset_tag': 'SYNC-MON-01',
                'name': 'Monitor',
                'category': 'Monitor',
                'brand': '',
                'model_name': '',
                'serial_number': '',
                'lab': str(self.lab.pk),
                'assigned_pc': str(self.other.pk),
                'custodian': '',
                'condition': 'good',
                'quantity': '1',
                'date_received': '',
                'notes': '',
            }
        )
        self.monitor.refresh_from_db()
        self.pc.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual(self.monitor.assigned_pc_id, self.other.pk,
                         getattr(response, 'context', None))
        # The unfinished log still explicitly belongs to the original PC.
        # Moving equipment must not silently complete it or remove its restriction.
        self.assertEqual(self.pc.condition, 'maintenance')
        self.assertEqual(self.other.condition, 'maintenance')
        self.assertTrue(MaintenanceLog.objects.filter(equipment=self.monitor, completed=False).exists())

    def test_no_linked_pc_means_no_pc_update(self):
        item = InventoryItem.objects.create(
            lab=self.lab, name='Loose printer', category='Printer', asset_type='printer',
            asset_tag='SYNC-PRINT-01', quantity=1, condition='good', status='in_service')
        self.set_status(item, 'retired')
        self.pc.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual((self.pc.condition, self.other.condition), ('', ''))
