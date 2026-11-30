"""Reports & Analytics: PC health donut, Pending issues, lab scoping, exports.

Offline only means a PC is powered off or unreachable (labs/network.py), so
it must never be counted as Damaged; only 'issue' is Damaged.
"""
from datetime import time, timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from issues.models import Issue
from labs.models import InventoryItem, Lab, PC
from labs.reports import pc_health_label, pc_health_summary
from scheduling.models import Session

User = get_user_model()


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class AnalyticsEquipmentStatusTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab_a = Lab.objects.create(name='Lab A', opening_time=time(7), closing_time=time(21))
        cls.lab_b = Lab.objects.create(name='Lab B', opening_time=time(7), closing_time=time(21))
        mk = User.objects.create_user
        cls.admin = mk(email='an-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.inch_a = mk(email='an-ia@x.test', password='pw-12345678', role='incharge',
                        assigned_lab=cls.lab_a, email_verified=True)
        cls.inst = mk(email='an-in@x.test', password='pw-12345678', role='instructor', email_verified=True)
        cls.inst2 = mk(email='an-in2@x.test', password='pw-12345678', role='instructor', email_verified=True)

        # Lab A: 2 working, 3 offline, 1 maintenance, 1 issue, 1 unknown = 8
        for pc_id, status in [('A1', 'online'), ('A2', 'in_use'), ('A3', 'offline'), ('A4', 'offline'),
                              ('A5', 'offline'), ('A6', 'maintenance'), ('A7', 'issue'), ('A8', 'online')]:
            # Phase 4: maintenance / issue are the manual PC Condition
            PC.objects.create(lab=cls.lab_a, pc_id=pc_id,
                              status='online' if status in ('maintenance', 'issue') else status,
                              condition=status if status in ('maintenance', 'issue') else '')
        # status column is NOT NULL (default 'offline'); simulate a legacy /
        # unexpected value, the closest thing to a NULL that can exist
        PC.objects.filter(lab=cls.lab_a, pc_id='A8').update(status='')
        # Lab B: all offline (after hours)
        for i in range(4):
            PC.objects.create(lab=cls.lab_b, pc_id=f'B{i}', status='offline')

        for status in ('open', 'assigned', 'in_progress', 'resolved'):
            Issue.objects.create(lab=cls.lab_a, title=f'A {status}', status=status, reported_by=cls.inst)
        Issue.objects.create(lab=cls.lab_b, title='B open', status='open', reported_by=cls.inst)

    def page(self, user, **params):
        self.client.force_login(user)
        response = self.client.get(reverse('analytics'), params)
        self.assertEqual(response.status_code, 200)
        return response

    # --- donut --------------------------------------------------------------
    def test_groups_counts_and_percentages_add_up_to_total_pcs(self):
        eq = self.page(self.admin, lab=self.lab_a.pk).context['equipment_status']
        self.assertEqual((eq['working'], eq['offline'], eq['maintenance'], eq['damaged'], eq['unknown']),
                         (2, 3, 1, 1, 1))
        self.assertEqual(eq['total'], 8)
        self.assertEqual(eq['working'] + eq['offline'] + eq['maintenance'] + eq['damaged'] + eq['unknown'],
                         PC.objects.filter(lab=self.lab_a).count())
        # % of ALL PCs (8), not of the known groups only
        self.assertEqual((eq['working_pct'], eq['offline_pct'], eq['maintenance_pct'],
                          eq['damaged_pct'], eq['unknown_pct']), (25, 38, 12, 12, 12))

    def test_offline_pcs_are_never_damaged(self):
        eq = self.page(self.admin, lab=self.lab_b.pk).context['equipment_status']
        self.assertEqual(eq['offline'], 4)
        self.assertEqual(eq['damaged'], 0)
        self.assertEqual(eq['offline_pct'], 100)

    def test_all_labs_total_matches_the_total_pcs_card(self):
        response = self.page(self.admin)
        eq = response.context['equipment_status']
        self.assertEqual(eq['total'], response.context['total_pcs'])
        self.assertEqual(eq['offline'], 7)
        self.assertEqual(eq['damaged'], 1)

    def test_chart_and_legend_show_the_offline_segment(self):
        response = self.page(self.admin, lab=self.lab_a.pk)
        self.assertContains(response, "labels: ['Working', 'Offline', 'Maintenance', 'Has issue', 'Unknown']")
        self.assertContains(response, 'data: [2, 3, 1, 1, 1]')
        self.assertContains(response, '38% (3)')

    def test_no_pcs_does_not_divide_by_zero(self):
        empty = Lab.objects.create(name='Empty', opening_time=time(7), closing_time=time(21))
        eq = self.page(self.admin, lab=empty.pk).context['equipment_status']
        self.assertEqual(eq['total'], 0)
        self.assertEqual(eq['offline_pct'], 0)

    # --- pending issues -----------------------------------------------------
    def test_pending_means_not_resolved(self):
        ctx = self.page(self.admin, lab=self.lab_a.pk).context
        self.assertEqual(ctx['maintenance_issues_pending'], 3)  # open + assigned + in_progress
        summary = ctx['maintenance_summary']
        self.assertEqual(summary['pending'], 3)
        self.assertEqual(summary['resolved'], 1)
        self.assertEqual(summary['pending'] + summary['resolved'], summary['total'])

    # --- lab scoping --------------------------------------------------------
    def test_incharge_sees_only_their_lab_even_when_asking_for_another(self):
        today = timezone.localdate()
        Session.objects.create(lab=self.lab_b, instructor=self.inst, subject='B class', date=today,
                               start_time=time(9), end_time=time(10))
        for params in ({}, {'lab': self.lab_b.pk}, {'lab': ''}, {'lab': 'abc'}):
            ctx = self.page(self.inch_a, **params).context
            self.assertEqual(ctx['selected_lab'], str(self.lab_a.pk), params)
            self.assertEqual(ctx['total_labs'], 1, params)
            self.assertEqual(ctx['total_pcs'], 8, params)
            self.assertEqual(ctx['equipment_status']['offline'], 3, params)
            self.assertEqual(ctx['maintenance_issues_pending'], 3, params)
            self.assertEqual(ctx['total_reservations'], 0, params)
            self.assertEqual(sum(r['count'] for r in ctx['reservations_trend']), 0, params)
            self.assertEqual([r['lab'] for r in ctx['utilization_rows']], [self.lab_a], params)
            self.assertEqual(list(ctx['all_labs']), [self.lab_a], params)

    def test_bad_filter_ids_do_not_crash(self):
        for params in ({'lab': 'abc'}, {'instructor': 'x'}, {'lab': '1 OR 1=1'}):
            self.page(self.admin, **params)

    def test_reservations_trend_respects_the_instructor_filter(self):
        today = timezone.localdate()
        for who in (self.inst, self.inst, self.inst2):
            Session.objects.create(lab=self.lab_a, instructor=who, subject='C', date=today,
                                   start_time=time(9), end_time=time(10))
        everyone = self.page(self.admin, lab=self.lab_a.pk).context['reservations_trend'][-1]['count']
        only_inst2 = self.page(self.admin, lab=self.lab_a.pk, instructor=self.inst2.pk).context
        self.assertEqual(everyone, 3)
        self.assertEqual(only_inst2['reservations_trend'][-1]['count'], 1)
        self.assertEqual(only_inst2['total_reservations'], 1)

    # --- exports ------------------------------------------------------------
    def _pc_export_rows(self, user, **params):
        from openpyxl import load_workbook
        self.client.force_login(user)
        response = self.client.get(reverse('pc_status_export'), {'format': 'excel', **params})
        self.assertEqual(response.status_code, 200)
        ws = load_workbook(BytesIO(response.content)).active
        rows = [r for r in ws.iter_rows(values_only=True) if r and r[0]]
        header = next(r for r in rows if r[0] == 'PC ID')
        return header, {r[0]: dict(zip(header, r)) for r in rows if r[0] != 'PC ID' and r[1] in ('Lab A', 'Lab B')}

    def test_pc_export_uses_the_same_classification_as_the_donut(self):
        header, rows = self._pc_export_rows(self.admin)
        self.assertIn('Health', header)
        self.assertEqual(rows['A3']['Health'], 'Offline')
        self.assertEqual(rows['B0']['Health'], 'Offline')
        self.assertEqual(rows['A7']['Health'], 'Has issue')  # Phase 4: was "Damaged"
        self.assertEqual(rows['A6']['Health'], 'Maintenance')
        self.assertEqual(rows['A2']['Health'], 'Working')
        self.assertEqual(rows['A8']['Health'], 'Unknown')
        for pc in PC.objects.all():
            self.assertEqual(rows[pc.pc_id]['Health'], pc_health_label(pc.display_state))  # Phase 4: condition first
        counts = pc_health_summary(PC.objects.all())
        self.assertEqual(sum(1 for r in rows.values() if r['Health'] == 'Offline'), counts['offline'])
        self.assertEqual(sum(1 for r in rows.values() if r['Health'] == 'Has issue'), counts['damaged'])

    def test_incharge_pc_export_stays_in_their_lab(self):
        _, rows = self._pc_export_rows(self.inch_a, lab=self.lab_b.pk)
        self.assertTrue(rows)
        self.assertTrue(all(r['Lab'] == 'Lab A' for r in rows.values()))

    def test_maintenance_report_names_the_real_reason(self):
        from openpyxl import load_workbook
        InventoryItem.objects.create(name='Mouse', category='x', quantity=1, condition='fair', needs_inspection=True,
                                     lab=self.lab_a)
        InventoryItem.objects.create(name='Monitor', category='x', quantity=1, condition='damaged', lab=self.lab_a)
        InventoryItem.objects.create(name='Old CRT', category='x', quantity=1, condition='good',
                                     status='retired', lab=self.lab_a)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('report_maintenance'))
        self.assertContains(page, 'Damaged, needs-inspection &amp; retired equipment')
        self.assertNotContains(page, 'Lost / damaged')
        response = self.client.get(reverse('report_maintenance_export'), {'format': 'excel'})
        ws = load_workbook(BytesIO(response.content)).active
        reasons = {r[1]: r[0] for r in ws.iter_rows(values_only=True) if r and r[1] in ('Mouse', 'Monitor', 'Old CRT')}
        self.assertEqual(reasons, {'Mouse': 'Needs inspection', 'Monitor': 'Damaged', 'Old CRT': 'Retired'})
