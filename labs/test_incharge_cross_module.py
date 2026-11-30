"""Phase A whole-system check: a Lab In-Charge sees and changes only their own
lab, module by module (PCs, PC activity, attendance, inventory, maintenance,
equipment issues, issues, reports/exports, analytics, dashboard)."""
from datetime import time, timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from issues.models import Issue
from labs.models import EquipmentIssue, InventoryItem, Lab, MaintenanceLog, PC, PCActivityLog
from scheduling.models import Session, SessionCheckIn

User = get_user_model()


def xlsx_text(response):
    from openpyxl import load_workbook
    wb = load_workbook(BytesIO(response.content))
    return ' '.join(str(v) for ws in wb.worksheets for row in ws.iter_rows(values_only=True) for v in row if v is not None)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   PC_AGENT_TIMEOUT_SECONDS=1)
class InchargeCrossModuleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab1 = Lab.objects.create(name='Lab One', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name='Lab Two', opening_time=time(7), closing_time=time(21))
        cls.ic1 = mk(email='xm-ic1@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab1, email_verified=True)
        cls.inst = mk(email='xm-inst@x.test', password='pw-12345678', role='instructor', email_verified=True,
                      first_name='Ina', last_name='Structor', id_number='INS-X')
        cls.stu = mk(email=None, password=None, role='student', first_name='Stu', last_name='Two', id_number='2026-9')
        cls.pc1 = PC.objects.create(lab=cls.lab1, pc_id='ONE-PC1', status='online', ip_address='192.0.2.1')
        cls.pc2 = PC.objects.create(lab=cls.lab2, pc_id='TWO-PC1', status='online', ip_address='192.0.2.2')
        cls.pc2_busy = PC.objects.create(lab=cls.lab2, pc_id='TWO-PC2', status='in_use', current_user=cls.stu,
                                         ip_address='192.0.2.3')
        PCActivityLog.objects.create(pc=cls.pc1, student=cls.stu, window_title='ONE-WINDOW')
        PCActivityLog.objects.create(pc=cls.pc2, student=cls.stu, window_title='TWO-WINDOW')
        cls.item2 = InventoryItem.objects.create(name='TWO-ITEM', category='Monitor', quantity=1, condition='damaged',
                                                 status='under_maintenance', lab=cls.lab2)
        InventoryItem.objects.create(name='ONE-ITEM', category='Monitor', quantity=1, condition='good', lab=cls.lab1)
        cls.log2 = MaintenanceLog.objects.create(equipment=cls.item2, maintenance_date=timezone.localdate())
        cls.eq2 = EquipmentIssue.objects.create(equipment=cls.item2, reporter=cls.inst, description='TWO-EQ')
        cls.issue2 = Issue.objects.create(lab=cls.lab2, reported_by=cls.inst, title='TWO-ISSUE', status='resolved',
                                          resolved_at=timezone.now())
        Issue.objects.create(lab=cls.lab1, reported_by=cls.inst, title='ONE-ISSUE')
        today = timezone.localdate()
        Session.objects.create(lab=cls.lab1, instructor=cls.inst, subject='ONE-SESSION', date=today - timedelta(days=1),
                               start_time=time(8), end_time=time(9), reservation_code='XMONE')
        Session.objects.create(lab=cls.lab2, instructor=cls.inst, subject='TWO-SESSION', date=today - timedelta(days=1),
                               start_time=time(8), end_time=time(9), reservation_code='XMTWO')

    def setUp(self):
        self.client.force_login(self.ic1)

    def get(self, name, query=''):
        response = self.client.get(reverse(name) + query)
        self.assertEqual(response.status_code, 200, name)
        return response

    def test_pcs(self):
        q = f'?lab={self.lab2.pk}'
        self.assertNotIn('TWO-PC', self.get('pc_status', q).content.decode())
        self.assertNotIn('TWO-PC', self.get('pc_status_api', q).content.decode())
        self.assertNotIn('TWO-PC', xlsx_text(self.get('pc_status_export', q + '&format=excel')))
        for name in ('pc_shutdown', 'pc_restart', 'pc_lock'):
            self.assertIn(self.client.post(reverse(name, args=[self.pc2.pk])).status_code, (403, 404), name)
        self.assertIn(self.client.post(reverse('pc_force_release', args=[self.pc2_busy.pk])).status_code, (403, 404))
        self.client.post(reverse('pc_bulk_power_action'), {'action': 'lock', 'pc_ids': f'{self.pc2.pk}'})
        self.assertFalse(ActivityLog.objects.filter(pc__lab=self.lab2).exists())
        self.client.post(reverse('override_checkin'), {'lab': self.lab2.pk, 'pc': self.pc2.pk, 'student_id': self.stu.pk,
                                                       'confirm_override': '1', 'duration_minutes': '30'})
        self.client.post(reverse('manual_unlock'), {'lab': self.lab2.pk, 'pc': self.pc2.pk, 'guest_name': 'Guest',
                                                    'duration_minutes': '30'})
        self.assertFalse(SessionCheckIn.objects.filter(pc__lab=self.lab2).exists())
        self.pc2_busy.refresh_from_db()
        self.assertEqual(self.pc2_busy.status, 'in_use')

    def test_pc_activity(self):
        q = f'?lab={self.lab2.pk}'
        self.assertNotIn('TWO-WINDOW', self.get('pc_activity_log', q).content.decode())
        self.assertNotIn('TWO-WINDOW', xlsx_text(self.get('export_pc_activity_log', q + '&format=excel')))
        self.client.post(reverse('delete_pc_activity_log'), {'lab': self.lab2.pk})
        self.assertTrue(PCActivityLog.objects.filter(window_title='TWO-WINDOW').exists())

    def test_attendance_report(self):
        r = self.get('report_attendance', f'?lab={self.lab2.pk}')
        self.assertNotIn('TWO-SESSION', r.content.decode())
        self.assertNotIn('TWO-SESSION', xlsx_text(self.get('report_attendance_export', f'?lab={self.lab2.pk}&format=excel')))

    def test_inventory(self):
        self.assertNotIn('TWO-ITEM', self.get('inventory', f'?lab={self.lab2.pk}').content.decode())
        self.assertEqual(self.client.get(reverse('inventory_detail', args=[self.item2.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('inventory_status_update', args=[self.item2.pk]),
                                          {'status': 'retired'}).status_code, 404)
        self.item2.refresh_from_db()
        self.assertEqual(self.item2.status, 'under_maintenance')

    def test_maintenance_and_equipment_issues(self):
        self.assertNotIn('TWO-ITEM', self.get('maintenance_logs').content.decode())
        self.assertEqual(self.client.post(reverse('maintenance_complete', args=[self.log2.pk]),
                                          {'completion_notes': 'x'}).status_code, 404)
        self.assertEqual(self.client.post(reverse('equipment_issue_resolve', args=[self.eq2.pk]),
                                          {'resolution_notes': 'x'}).status_code, 404)
        self.log2.refresh_from_db()
        self.eq2.refresh_from_db()
        self.assertEqual((self.log2.completed, self.eq2.status), (False, 'open'))
        r = self.client.post(reverse('equipment_issue_report'), {'equipment': self.item2.pk, 'description': 'tampered'})
        self.assertFalse(EquipmentIssue.objects.filter(description='tampered').exists())
        self.assertIn(r.status_code, (200, 302))

    def test_issues(self):
        self.assertNotIn('TWO-ISSUE', self.get('issues', f'?lab={self.lab2.pk}').content.decode())
        self.assertEqual(self.client.get(reverse('issue_detail', args=[self.issue2.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('issue_archive', args=[self.issue2.pk])).status_code, 404)
        self.issue2.refresh_from_db()
        self.assertIsNone(self.issue2.archived_at)
        self.assertNotIn('TWO-ISSUE', xlsx_text(self.get('issues_export', f'?lab={self.lab2.pk}&format=xlsx')))

    def test_reports_exports_and_analytics(self):
        q = f'?lab={self.lab2.pk}&date_from=2000-01-01'
        for name in ('report_lab_utilization', 'report_equipment_status', 'report_instructor_usage', 'report_maintenance'):
            body = self.get(name, q).content.decode()
            self.assertNotIn('TWO-ITEM', body, name)
            self.assertNotIn('Lab Two', body.split('</select>')[-1], name)  # outside the (scoped) filter dropdown
        for name in ('report_lab_utilization_export', 'report_equipment_status_export', 'report_instructor_usage_export',
                     'report_maintenance_export'):
            self.assertNotIn('TWO-ITEM', xlsx_text(self.get(name, q + '&format=excel')), name)
        analytics = self.get('analytics', f'?lab={self.lab2.pk}')
        self.assertEqual(analytics.context['total_pcs'], 1)
        self.assertEqual(analytics.context['total_labs'], 1)

    def test_dashboard_counts(self):
        ctx = self.get('incharge_dashboard').context
        self.assertEqual(ctx['total_pcs'], 1)
        self.assertEqual(ctx['open_issues_count'], 1)
