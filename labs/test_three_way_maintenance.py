"""Regression tests: Inventory / Maintenance Log / PC Power Status consistency."""
from datetime import time

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from labs.models import Lab, PC, InventoryItem, MaintenanceLog
from labs.maintenance_workflows import complete_maintenance
from issues.models import Issue


class ThreeWayMaintenanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Three Way Test Lab', opening_time=time(7), closing_time=time(21))
        cls.admin = get_user_model().objects.create_user(
            email='threeway@example.test', password='Test123456', role='admin', email_verified=True)

    def setUp(self):
        self.client.force_login(self.admin)
        self.pc = PC.objects.create(lab=self.lab, pc_id='SYNC-PC01', status='offline')
        self.item = InventoryItem.objects.create(
            lab=self.lab, name='Sync Monitor', category='Monitor', asset_type='monitor',
            asset_tag='SYNC-THREE-01', quantity=1, condition='good', status='in_service',
            assigned_pc=self.pc,
        )
        self.url = reverse('inventory_status_update', args=[self.item.pk])

    def under_maintenance(self):
        return self.client.post(self.url, {'status': 'under_maintenance', 'reason': 'Fault check'})

    def test_inventory_under_maintenance_creates_log_and_restricts_pc(self):
        self.under_maintenance()
        self.item.refresh_from_db()
        self.pc.refresh_from_db()
        logs = MaintenanceLog.objects.filter(equipment=self.item, completed=False)
        self.assertEqual(logs.count(), 1)
        self.assertIsNotNone(logs.first().started_on)
        self.assertEqual(self.item.status, 'under_maintenance')
        self.assertEqual(self.pc.condition, 'maintenance')
        self.assertEqual(self.pc.status, 'offline')

    def test_repeated_inventory_update_does_not_duplicate_log(self):
        self.under_maintenance()
        self.under_maintenance()
        self.assertEqual(MaintenanceLog.objects.filter(equipment=self.item, completed=False).count(), 1)

    def test_existing_scheduled_log_is_reused(self):
        planned = MaintenanceLog.objects.create(
            equipment=self.item, maintenance_date=timezone.localdate(),
            problem='Planned check', completed=False)
        self.under_maintenance()
        planned.refresh_from_db()
        self.assertEqual(MaintenanceLog.objects.filter(equipment=self.item, completed=False).count(), 1)
        self.assertIsNotNone(planned.started_on)

    def test_fixed_completion_returns_inventory_to_service(self):
        self.under_maintenance()
        log = MaintenanceLog.objects.get(equipment=self.item, completed=False)
        complete_maintenance(log, self.admin, timezone.localdate(), 'fixed', 'Checked display', 'good')
        self.item.refresh_from_db()
        self.assertEqual((self.item.status, self.item.condition), ('in_service', 'good'))
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'offline')  # automatic status never forced
        self.assertEqual(self.pc.condition, '')  # inventory-originated restriction is now cleared

    def test_not_fixed_keeps_damaged_item_in_maintenance(self):
        self.under_maintenance()
        log = MaintenanceLog.objects.get(equipment=self.item, completed=False)
        complete_maintenance(log, self.admin, timezone.localdate(), 'not_fixed', 'Still defective')
        self.item.refresh_from_db()
        self.pc.refresh_from_db()
        self.assertEqual((self.item.status, self.item.condition), ('under_maintenance', 'damaged'))
        self.assertEqual(self.pc.condition, 'maintenance')

    def test_replaced_retires_and_unassigns(self):
        self.under_maintenance()
        log = MaintenanceLog.objects.get(equipment=self.item, completed=False)
        complete_maintenance(log, self.admin, timezone.localdate(), 'replaced', 'Replacement required')
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, 'retired')
        self.assertIsNone(self.item.assigned_pc_id)
        self.pc.refresh_from_db()
        # The PC stays restricted by the retirement rule (its required monitor
        # was retired from it) until a valid replacement is assigned; no
        # report is auto-created that would later need auto-resolving.
        self.assertEqual((self.pc.condition, self.pc.status), ('issue', 'offline'))
        self.assertIn('register and assign a serviceable replacement', self.pc.condition_reason)
        self.assertFalse(Issue.objects.filter(pc=self.pc, asset=self.item).exists())
        move = self.item.movements.get()
        self.assertEqual((move.from_pc, move.to_pc, move.resulting_status), (self.pc, None, 'retired'))

    def test_for_disposal_unassigns(self):
        self.under_maintenance()
        log = MaintenanceLog.objects.get(equipment=self.item, completed=False)
        complete_maintenance(log, self.admin, timezone.localdate(), 'for_disposal', 'Not repairable')
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, 'for_disposal')
        self.assertIsNone(self.item.assigned_pc_id)
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.condition, 'issue')

    def test_unresolved_issue_blocks_in_service_status(self):
        self.under_maintenance()
        Issue.objects.create(lab=self.lab, asset=self.item, title='Open fault', status='open')
        self.client.post(self.url, {'status': 'in_service'})
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, 'under_maintenance')

    def test_active_log_blocks_in_service_status(self):
        self.under_maintenance()
        self.client.post(self.url, {'status': 'in_service'})
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, 'under_maintenance')
