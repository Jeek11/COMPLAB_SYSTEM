"""Regression tests: a PC / equipment report must appear in Manage Issues.

The PC Condition form was retired; reports are logged in Manage Issues and
maintenance in Maintenance Logs.

Run: python manage.py test labs.test_pc_to_reported_issues
Uses Django's isolated test database; does not modify the live inventory.
"""
from datetime import time

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from issues.models import Issue
from labs.models import InventoryItem, Lab, MaintenanceLog, PC


class PCToReportedIssuesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Lab 01', opening_time=time(0), closing_time=time(23, 59))
        User = get_user_model()
        cls.admin = User.objects.create_user(
            email='pc-report-admin@example.test', password='local-test-pass',
            role='admin', email_verified=True)
        cls.technician = User.objects.create_user(
            email='pc-report-technician@example.test', password='local-test-pass',
            role='incharge', assigned_lab=cls.lab, email_verified=True,
            first_name='Test', last_name='Technician')

    def setUp(self):
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC-01', status='offline', ip_address='10.77.0.1')
        self.monitor = InventoryItem.objects.create(
            lab=self.lab, assigned_pc=self.pc, name='Test monitor',
            asset_type='monitor', asset_tag='MON-TEST-001',
            category='Hardware', quantity=1, condition='good')
        self.client.force_login(self.admin)

    def save_issue(self, equipment_choice='choose', **kwargs):
        """Report the problem through Manage Issues (the replacement for the
        retired PC Condition form): the PC, optional linked equipment and the
        "blocks use" answer are recorded on one Issue."""
        data = {
            'lab': str(self.lab.pk),
            'pc': str(self.pc.pk),
            'title': 'Monitor has no display output',
            'description': 'Display is blank during lab class.',
            'issue_type': 'hardware',
            'priority': 'high',
            'status': 'open',
            'blocks_pc_use': 'yes',
            'assigned_technician': str(self.technician.pk),
        }
        if equipment_choice == 'choose':
            data['asset'] = str(self.monitor.pk)
        data.update(kwargs)
        return self.client.post(reverse('issue_create'), data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def test_selected_equipment_report_appears_in_all_and_equipment_views(self):
        response = self.save_issue()
        self.assertTrue(response.json().get('success'), response.content[:350])
        issue = Issue.objects.get(title='Monitor has no display output')
        self.assertEqual(issue.pc, self.pc)
        self.assertEqual(issue.lab, self.lab)
        self.assertEqual(issue.asset, self.monitor)
        self.assertEqual(issue.reported_by, self.admin)
        self.assertEqual(issue.assigned_technician, self.technician)
        self.assertEqual(issue.priority, 'high')
        self.assertEqual(issue.description, 'Display is blank during lab class.')
        self.assertEqual(issue.status, 'open')
        self.monitor.refresh_from_db()
        self.pc.refresh_from_db()
        self.assertEqual(self.monitor.status, 'has_issue')
        self.assertEqual((self.pc.condition, self.pc.condition_issue), ('issue', issue))
        self.assertEqual(self.pc.status, 'offline')           # automatic status untouched
        for params in ({}, {'report_type': 'equipment'}, {'equipment_type': 'monitor'},
                       {'status': 'open'}, {'lab': str(self.lab.pk)}):
            with self.subTest(params=params):
                page = self.client.get(reverse('issues'), params)
                self.assertEqual(page.status_code, 200)
                self.assertContains(page, issue.title)
                self.assertIn(issue, list(page.context['issues']))
        self.assertEqual(Issue.objects.filter(pc=self.pc, title=issue.title).count(), 1)

    def test_whole_workstation_report_shows_as_pc_issue_without_mutating_monitor(self):
        response = self.save_issue(equipment_choice='whole', blocks_pc_use='no')
        self.assertTrue(response.json().get('success'), response.content[:350])
        issue = Issue.objects.get(pc=self.pc)
        self.assertIsNone(issue.asset)
        self.assertFalse(issue.blocks_pc_use)
        self.monitor.refresh_from_db()
        self.assertNotEqual(self.monitor.status, 'has_issue')
        for params in ({}, {'report_type': 'pc'}):
            page = self.client.get(reverse('issues'), params)
            self.assertContains(page, issue.title)
            self.assertIn(issue, list(page.context['issues']))
        equipment_only = self.client.get(reverse('issues'), {'report_type': 'equipment'})
        self.assertNotIn(issue, list(equipment_only.context['issues']))

    def test_maintenance_does_not_create_reported_issue(self):
        # Maintenance is recorded in Maintenance Logs (schedule, then start).
        today = timezone.localdate().isoformat()
        response = self.client.post(reverse('maintenance_schedule'), {
            'equipment': str(self.monitor.pk), 'problem': 'Scheduled hardware service',
            'maintenance_date': today, 'assigned_technician': str(self.technician.pk),
        })
        self.assertEqual(response.status_code, 302)
        log = MaintenanceLog.objects.get(equipment=self.monitor)
        self.client.post(reverse('maintenance_start', args=[log.pk]))
        log.refresh_from_db()
        self.monitor.refresh_from_db()
        self.assertIsNotNone(log.started_on)
        self.assertEqual(self.monitor.status, 'under_maintenance')
        self.assertFalse(Issue.objects.filter(pc=self.pc).exists())
        self.assertFalse(Issue.objects.filter(asset=self.monitor).exists())
