"""Regression tests for the Return to Service guard (labs.pc_condition).

The PC Power Status button for it was retired; the old route must not
be usable to bypass these rules.

Run with:
    .\\.venv312\\Scripts\\python.exe manage.py test labs.test_return_service_guard
"""
from datetime import time

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from issues.models import Issue
from labs.models import InventoryItem, Lab, MaintenanceLog, PC
from labs.pc_condition import return_to_service, return_to_service_blockers


class ReturnToServiceGuardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(
            name='Return Guard Lab', opening_time=time(7), closing_time=time(21))
        cls.other_lab = Lab.objects.create(
            name='Return Guard Other Lab', opening_time=time(7), closing_time=time(21))
        cls.admin = get_user_model().objects.create_user(
            email='return-admin@example.test', password='safe-pass-123',
            role='admin', email_verified=True)
        cls.incharge = get_user_model().objects.create_user(
            email='return-incharge@example.test', password='safe-pass-123',
            role='incharge', assigned_lab=cls.lab, email_verified=True)

    def setUp(self):
        self.pc = PC.objects.create(
            lab=self.lab, pc_id='GUARD-PC-01', ip_address='10.27.0.7',
            status='offline', condition='issue', condition_reason='Needs verification')
        self.monitor = InventoryItem.objects.create(
            lab=self.lab, name='Guard Monitor', category='Monitor',
            asset_type='monitor', asset_tag='GUARD-MON-01', quantity=1,
            condition='good', status='in_service', assigned_pc=self.pc)

    def test_unresolved_direct_pc_issue_blocks_even_if_nonblocking_flag(self):
        issue = Issue.objects.create(
            lab=self.lab, pc=self.pc, title='Network still failing',
            status='assigned', blocks_pc_use=False)
        self.assertIn(f'#{issue.pk}', ' '.join(return_to_service_blockers(self.pc)))
        with self.assertRaises(ValidationError):
            return_to_service(self.pc, self.admin, 'Checked')
        issue.refresh_from_db()
        self.pc.refresh_from_db()
        self.assertEqual(issue.status, 'assigned')
        self.assertEqual(self.pc.condition, 'issue')

    def test_issue_on_assigned_monitor_without_pc_link_blocks(self):
        Issue.objects.create(
            lab=self.lab, asset=self.monitor, title='Monitor flickering',
            status='in_progress')
        with self.assertRaises(ValidationError):
            return_to_service(self.pc, self.admin, 'Checked')
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.condition, 'issue')

    def test_active_maintenance_on_assigned_keyboard_blocks(self):
        keyboard = InventoryItem.objects.create(
            lab=self.lab, name='Guard Keyboard', category='Keyboard',
            asset_type='keyboard', asset_tag='GUARD-KB-01', quantity=1,
            condition='good', assigned_pc=self.pc)
        maintenance = MaintenanceLog.objects.create(
            equipment=keyboard, maintenance_date=timezone.localdate(),
            started_on=timezone.localdate(), problem='Keys stuck', completed=False)
        self.assertIn(f'#{maintenance.pk}', ' '.join(return_to_service_blockers(self.pc)))
        with self.assertRaises(ValidationError):
            return_to_service(self.pc, self.admin, 'Checked')

    def test_scheduled_unstarted_maintenance_does_not_block(self):
        MaintenanceLog.objects.create(
            equipment=self.monitor, maintenance_date=timezone.localdate(),
            problem='Scheduled cleaning', completed=False, started_on=None)
        pc, _ = return_to_service(self.pc, self.admin, 'Verified usable')
        pc.refresh_from_db()
        self.assertEqual((pc.condition, pc.status), ('', 'offline'))

    def test_item_still_has_issue_blocks_after_report_resolution(self):
        issue = Issue.objects.create(
            lab=self.lab, asset=self.monitor, title='No display', status='resolved')
        InventoryItem.objects.filter(pk=self.monitor.pk).update(status='has_issue')
        with self.assertRaises(ValidationError):
            return_to_service(self.pc, self.admin, 'Verified')
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.condition, 'issue')
        issue.refresh_from_db()
        self.assertEqual(issue.status, 'resolved')

    def test_return_clears_only_condition_without_changing_records_or_auto_status(self):
        issue = Issue.objects.create(
            lab=self.lab, pc=self.pc, asset=self.monitor,
            status='resolved', title='Fixed display')
        log = MaintenanceLog.objects.create(
            equipment=self.monitor, pc=self.pc, maintenance_date=timezone.localdate(),
            started_on=timezone.localdate(), completed=True, outcome='fixed')
        self.pc.condition_issue = issue
        self.pc.condition_maintenance = log
        self.pc.save(update_fields=['condition_issue', 'condition_maintenance'])
        pc, _ = return_to_service(self.pc, self.admin, 'Verified working after repair')
        pc.refresh_from_db()
        issue.refresh_from_db()
        log.refresh_from_db()
        self.assertEqual((pc.condition, pc.status), ('', 'offline'))
        self.assertIsNone(pc.condition_issue_id)
        self.assertIsNone(pc.condition_maintenance_id)
        self.assertEqual(issue.status, 'resolved')
        self.assertTrue(log.completed)

    def test_retired_return_route_cannot_bypass_the_guard(self):
        # The manual "Return to service" button/route was removed from PC
        # Power Status. Posting to its old address must change nothing.
        issue = Issue.objects.create(
            lab=self.lab, asset=self.monitor, status='open', title='Cable failure')
        self.client.force_login(self.admin)
        old_url = f'/labs/pc/{self.pc.pk}/return-to-service/'
        response = self.client.post(old_url, {'notes': 'I clicked return', 'confirm_usable': 'on'})
        self.assertEqual(response.status_code, 404)
        self.pc.refresh_from_db()
        issue.refresh_from_db()
        self.assertEqual(self.pc.condition, 'issue')
        self.assertEqual(issue.status, 'open')
        page = self.client.get(reverse('pc_status')).content.decode()
        self.assertNotIn('Return to service', page)
        self.assertNotIn('return-to-service', page)

    def test_incharge_cannot_return_pc_in_another_lab(self):
        other_pc = PC.objects.create(
            lab=self.other_lab, pc_id='GUARD-PC-99',
            status='online', condition='maintenance')
        self.client.force_login(self.incharge)
        response = self.client.post(
            f'/labs/pc/{other_pc.pk}/return-to-service/',
            {'notes': 'Not allowed', 'confirm_usable': 'on'})
        self.assertEqual(response.status_code, 404)
        with self.assertRaises(ValidationError):
            return_to_service(other_pc, self.incharge, 'Not allowed')
        other_pc.refresh_from_db()
        self.assertEqual(other_pc.condition, 'maintenance')
