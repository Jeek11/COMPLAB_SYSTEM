"""A Lab In-Charge with an assigned lab only sees and changes that lab's
PC activity logs, inventory, maintenance and equipment issues — enforced
on the server for list pages, detail pages, exports and POST actions.

Admins, and an In-Charge with no lab assigned, keep access to every lab
(same rule as PC Status / Override / Manual Unlock).
"""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from labs.models import EquipmentIssue, InventoryItem, Lab, MaintenanceLog, PC, PCActivityLog

User = get_user_model()


class InchargeLabScopeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab_a = Lab.objects.create(name='Scope Lab A')
        cls.lab_b = Lab.objects.create(name='Scope Lab B')
        cls.admin = User.objects.create_user(
            email='scope-admin@example.test', password='x', role='admin', email_verified=True)
        cls.incharge_a = User.objects.create_user(
            email='scope-inch-a@example.test', password='x', role='incharge',
            email_verified=True, assigned_lab=cls.lab_a)
        cls.incharge_unassigned = User.objects.create_user(
            email='scope-inch-none@example.test', password='x', role='incharge', email_verified=True)
        cls.data = {}
        today = timezone.localdate()
        for key, lab in (('a', cls.lab_a), ('b', cls.lab_b)):
            pc = PC.objects.create(lab=lab, pc_id=f'SC-{key.upper()}1')
            item = InventoryItem.objects.create(
                name=f'Monitor {key.upper()}', asset_type='monitor', category='Display', quantity=2,
                condition='good', lab=lab)
            log = MaintenanceLog.objects.create(equipment=item, maintenance_date=today)
            done = MaintenanceLog.objects.create(
                equipment=item, maintenance_date=today, completed=True, completed_at=timezone.now())
            issue = EquipmentIssue.objects.create(reporter=cls.admin, equipment=item, description='Flicker')
            sample = PCActivityLog.objects.create(pc=pc, window_title=f'WINDOW-LAB-{key.upper()}')
            PCActivityLog.objects.filter(pk=sample.pk).update(captured_at=timezone.now() - timedelta(minutes=5))
            cls.data[key] = dict(pc=pc, item=item, log=log, done=done, issue=issue, sample=sample)

    def login(self, user):
        self.client.force_login(user)

    # ---------------------------------------------------------- inventory
    def test_inventory_list_shows_only_own_lab(self):
        self.login(self.incharge_a)
        response = self.client.get(reverse('inventory'), {'type': 'monitor'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual({i.lab_id for i in response.context['items']}, {self.lab_a.pk})
        self.assertEqual(list(response.context['all_labs']), [self.lab_a])
        self.assertEqual(response.context['cards']['total_assets'], 1)

    def test_inventory_detail_and_status_update_blocked_for_other_lab(self):
        self.login(self.incharge_a)
        other = self.data['b']['item']
        self.assertEqual(self.client.get(reverse('inventory_detail', args=[other.pk])).status_code, 404)
        response = self.client.post(reverse('inventory_status_update', args=[other.pk]),
                                    {'status': 'retired', 'reason': 'x'})
        self.assertEqual(response.status_code, 404)
        other.refresh_from_db()
        self.assertEqual(other.status, 'in_service')
        # the old Equipment Status URL is the Inventory table now (same lab scope)
        status_list = self.client.get(reverse('inventory_status_list') + '?type=monitor', follow=True)
        self.assertEqual({i.lab_id for i in status_list.context['items']}, {self.lab_a.pk})

    def test_inventory_status_update_still_works_for_own_lab(self):
        self.login(self.incharge_a)
        own = self.data['a']['item']
        self.client.post(reverse('inventory_status_update', args=[own.pk]), {'status': 'under_maintenance'})
        own.refresh_from_db()
        self.assertEqual(own.status, 'under_maintenance')
        self.assertEqual(self.client.get(reverse('inventory_detail', args=[own.pk])).status_code, 200)

    # -------------------------------------------------------- maintenance
    def test_maintenance_pages_show_only_own_lab(self):
        self.login(self.incharge_a)
        logs = self.client.get(reverse('maintenance_logs')).context['logs']
        self.assertEqual({log.equipment.lab_id for log in logs}, {self.lab_a.pk})
        history = self.client.get(reverse('repair_history')).context['logs']
        self.assertEqual({log.equipment.lab_id for log in history}, {self.lab_a.pk})

    def test_maintenance_complete_blocked_for_other_lab(self):
        self.login(self.incharge_a)
        other = self.data['b']['log']
        self.assertEqual(self.client.get(reverse('maintenance_complete', args=[other.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('maintenance_complete', args=[other.pk]),
                                          {'completion_notes': 'x'}).status_code, 404)
        other.refresh_from_db()
        self.assertFalse(other.completed)

    def test_maintenance_complete_still_works_for_own_lab(self):
        self.login(self.incharge_a)
        own = self.data['a']['log']
        from django.utils import timezone
        self.client.post(reverse('maintenance_complete', args=[own.pk]),
                         {'outcome': 'not_fixed', 'work_performed': 'done', 'completed_on': timezone.localdate().isoformat()})
        own.refresh_from_db()
        self.assertTrue(own.completed)

    # --------------------------------------------------- equipment issues
    def test_equipment_issue_pages_and_resolve_scoped(self):
        self.login(self.incharge_a)
        # The old Reported Issues address redirects to Manage Issues (equipment
        # reports); earlier equipment reports are listed read-only there,
        # scoped to the In-Charge's own lab, even with a tampered ?lab=.
        old = self.client.get(reverse('equipment_issues'))
        self.assertRedirects(old, reverse('issues') + '?report_type=equipment', fetch_redirect_response=False)
        for query in ({'report_type': 'equipment'}, {'report_type': 'equipment', 'lab': self.lab_b.pk}):
            page = self.client.get(reverse('issues'), query)
            self.assertEqual(page.status_code, 200)
            listed = list(page.context['legacy_equipment_reports'])
            self.assertTrue(listed)
            self.assertEqual({i.equipment.lab_id for i in listed}, {self.lab_a.pk})
        other = self.data['b']['issue']
        self.assertEqual(self.client.get(reverse('equipment_issue_detail', args=[other.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('equipment_issue_resolve', args=[other.pk]),
                                          {'resolution_notes': 'x'}).status_code, 404)
        other.refresh_from_db()
        self.assertEqual(other.status, 'open')

    def test_equipment_issue_cannot_be_reported_for_other_lab_item(self):
        # Phase 3: equipment reports are Issues linked to the item; the old address redirects there
        from issues.models import Issue
        self.login(self.incharge_a)
        r = self.client.get(reverse('equipment_issue_report') + f"?equipment={self.data['a']['item'].pk}")
        self.assertRedirects(r, reverse('issue_create') + f"?asset={self.data['a']['item'].pk}",
                             fetch_redirect_response=False)
        form = self.client.get(reverse('issue_create')).context['form']
        self.assertNotIn(self.data['b']['item'], form.fields['asset'].queryset)   # other lab's item not offered
        base = {'lab': self.lab_a.pk, 'title': 'Mine', 'description': 'x', 'issue_type': 'other',
                'priority': 'low', 'assigned_technician': self.incharge_a.pk, 'status': 'open'}
        self.client.post(reverse('issue_create'), {**base, 'asset': self.data['b']['item'].pk})
        self.assertFalse(Issue.objects.filter(asset=self.data['b']['item']).exists())
        self.client.post(reverse('issue_create'), {**base, 'asset': self.data['a']['item'].pk})
        self.assertTrue(Issue.objects.filter(asset=self.data['a']['item'], title='Mine').exists())

    # ------------------------------------------------ PC activity logs
    def test_activity_log_page_shows_only_own_lab(self):
        self.login(self.incharge_a)
        response = self.client.get(reverse('pc_activity_log'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'SC-A1')
        self.assertNotContains(response, 'WINDOW-LAB-B')
        self.assertEqual(response.context['total_count'], 1)
        self.assertEqual(list(response.context['all_labs']), [self.lab_a])
        # Asking for the other lab explicitly still shows nothing from it.
        response = self.client.get(reverse('pc_activity_log'), {'lab': self.lab_b.pk})
        self.assertEqual(response.context['pc_groups'], [])
        response = self.client.get(reverse('pc_activity_log'), {'detail_pc': self.data['b']['pc'].pk})
        self.assertIsNone(response.context['opened_pc'])

    def test_activity_log_delete_only_touches_own_lab(self):
        self.login(self.incharge_a)
        self.client.post(reverse('delete_pc_activity_log'), {})  # no filters = "delete everything"
        self.assertFalse(PCActivityLog.objects.filter(pc__lab=self.lab_a).exists())
        self.assertTrue(PCActivityLog.objects.filter(pc__lab=self.lab_b).exists())

    def test_activity_log_exports_only_own_lab(self):
        self.login(self.incharge_a)
        with patch('labs.reports._export_excel', return_value=HttpResponse('x')) as exporter:
            self.client.get(reverse('export_pc_activity_log'), {'format': 'excel', 'scope': 'overview'})
        rows = exporter.call_args.args[3]
        self.assertEqual({row[0] for row in rows}, {'SC-A1'})
        with patch('labs.reports._export_excel', return_value=HttpResponse('x')) as exporter:
            self.client.get(reverse('export_pc_activity_log'), {'format': 'excel', 'lab': self.lab_b.pk})
        rows = exporter.call_args.args[3] if exporter.called else []
        self.assertFalse(any('WINDOW-LAB-B' in str(cell) for row in rows for cell in row))
        # A session key for the other lab's PC is treated as not found.
        sample = self.data['b']['sample']
        sample.refresh_from_db()
        key = f"{sample.pc_id}-{int(sample.captured_at.timestamp())}"
        with patch('labs.reports._export_excel', return_value=HttpResponse('x')) as exporter:
            self.client.get(reverse('export_pc_activity_log'), {'format': 'excel', 'session': key})
        self.assertFalse(exporter.called)

    # --------------------------------------------- unchanged for others
    def test_unassigned_incharge_sees_no_lab(self):
        # Owner's rule: an In-Charge works only in their own lab, so one with
        # no lab assigned yet sees nothing (it used to see every lab).
        self.login(self.incharge_unassigned)
        self.assertEqual(list(self.client.get(reverse('inventory')).context['items']), [])
        other = self.data['b']
        self.assertEqual(self.client.get(reverse('inventory_detail', args=[other['item'].pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('equipment_issue_detail', args=[other['issue'].pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('maintenance_complete', args=[other['log'].pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('pc_activity_log')).context['total_count'], 0)

    def test_admin_keeps_access_to_every_lab(self):
        for user in (self.admin,):
            with self.subTest(user=user.email):
                self.login(user)
                items = self.client.get(reverse('inventory'), {'type': 'monitor'}).context['items']
                self.assertEqual({i.lab_id for i in items}, {self.lab_a.pk, self.lab_b.pk})
                other = self.data['b']
                self.assertEqual(self.client.get(reverse('inventory_detail', args=[other['item'].pk])).status_code, 200)
                self.assertEqual(self.client.get(reverse('equipment_issue_detail', args=[other['issue'].pk])).status_code, 200)
                self.assertEqual(self.client.get(reverse('maintenance_complete', args=[other['log'].pk])).status_code, 200)
                self.assertEqual(self.client.get(reverse('pc_activity_log')).context['total_count'], 2)
