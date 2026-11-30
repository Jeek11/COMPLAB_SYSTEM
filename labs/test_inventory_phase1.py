"""Inventory Phase 1 (safety & correctness, no migration)."""
from datetime import date, time, timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from labs.forms import InventoryItemForm, MaintenanceScheduleForm
from labs.models import EquipmentIssue, InventoryItem, Lab, MaintenanceLog
from notifications.models import Notification

User = get_user_model()


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class InventoryPhase1Tests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab1 = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(7), closing_time=time(21))
        cls.admin = mk(email='p1-admin@x.test', password='pw-12345678', role='admin', email_verified=True,
                       first_name='Ada', last_name='Admin')
        cls.ic1 = mk(email='p1-ic1@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab1,
                     email_verified=True, first_name='Ian', last_name='One')
        cls.ic2 = mk(email='p1-ic2@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab2,
                     email_verified=True, first_name='Iris', last_name='Two')
        cls.gone = mk(email='p1-gone@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab1,
                      is_active=False, first_name='Gone', last_name='User')
        cls.inst = mk(email='p1-inst@x.test', password='pw-12345678', role='instructor', email_verified=True)

    def setUp(self):
        today = timezone.localdate()
        mk = InventoryItem.objects.create
        self.mon = mk(name='Monitor', category='Monitor', quantity=10, condition='good', lab=self.lab1, last_checked=today)
        self.old = mk(name='Old UPS', category='UPS', quantity=2, condition='fair', lab=self.lab1,
                      last_checked=today - timedelta(days=400))
        self.never = mk(name='Router', category='Router', quantity=1, condition='good', lab=self.lab1)
        self.other = mk(name='Lab 2 chair', category='Chair', quantity=5, condition='good', lab=self.lab2)
        MaintenanceLog.objects.create(equipment=self.mon, maintenance_date=today)
        MaintenanceLog.objects.create(equipment=self.mon, maintenance_date=today, completed=True)
        EquipmentIssue.objects.create(equipment=self.mon, reporter=self.admin, description='Flicker')

    def login(self, user):
        self.client.force_login(user)

    # ------------------------------------------------------------ 1. delete warning
    def test_delete_confirmations_say_what_else_is_removed(self):
        self.login(self.admin)
        page = self.client.get(reverse('inventory_delete', args=[self.mon.pk]))
        self.assertContains(page, 'This also permanently deletes 2 maintenance records')
        self.assertContains(page, 'and 1 reported issue.')
        self.assertContains(page, 'Retired')
        # This page now shows records only after selecting a saved Type.
        InventoryItem.objects.filter(pk__in=[self.mon.pk, self.never.pk]).update(asset_type='monitor')
        html = self.client.get(reverse('inventory'), {'type': 'monitor'}).content.decode()
        self.assertIn(f'value="{self.mon.pk}" data-maint="2" data-issues="1"', html)  # bulk totals source
        self.assertIn('data-related-text="This also permanently deletes {maint} maintenance record(s)', html)
        self.assertIn('This also permanently deletes 2 maintenance records and 1 reported issue, plus its inspection and transfer history.', html)
        self.assertIn('This also permanently deletes 0 maintenance records and 0 reported issues, plus its inspection and transfer history.', html)
        # Admin only, unchanged
        self.login(self.ic1)
        self.assertEqual(self.client.post(reverse('inventory_delete', args=[self.mon.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('inventory_bulk_delete'), {'selected_ids': [self.mon.pk]}).status_code, 403)
        self.assertNotIn('inventory_bulk_delete', self.client.get(reverse('inventory')).content.decode())

    # ------------------------------------------------------------ 2. equipment status report
    def test_report_shows_every_item_including_never_and_old_checked(self):
        self.login(self.admin)
        r = self.client.get(reverse('report_equipment_status'))
        shown = {row['item'].pk for row in r.context['rows']}
        self.assertEqual(shown, set(InventoryItem.objects.values_list('pk', flat=True)))  # 4 of 4
        self.assertEqual(r.context['summary']['total'], InventoryItem.objects.count())
        self.assertContains(r, 'Never checked')
        mon_row = next(row for row in r.context['rows'] if row['item'].pk == self.mon.pk)
        self.assertEqual(mon_row['open_issues'], 1)
        # the export has the same rows
        from openpyxl import load_workbook
        x = self.client.get(reverse('report_equipment_status_export') + '?format=excel')
        rows = [list(v) for v in load_workbook(BytesIO(x.content)).active.iter_rows(values_only=True)]
        start = next(i for i, v in enumerate(rows) if v and v[0] == 'Equipment')
        body = [v for v in rows[start + 1:] if v[0]]
        self.assertEqual(len(body), InventoryItem.objects.count())
        self.assertIn('Never checked', [v[6] for v in body])
        # the date range is an optional "last checked between" filter
        today = timezone.localdate()
        r = self.client.get(reverse('report_equipment_status') + f'?date_from={today - timedelta(days=30)}&date_to={today}')
        self.assertEqual({row['item'].pk for row in r.context['rows']}, {self.mon.pk})
        # In-Charge: own lab only, even with ?lab=<other>
        self.login(self.ic1)
        r = self.client.get(reverse('report_equipment_status') + f'?lab={self.lab2.pk}')
        self.assertEqual({row['item'].lab_id for row in r.context['rows']}, {self.lab1.pk})
        self.assertEqual(len(r.context['rows']), 3)

    def test_report_query_count_does_not_grow_per_item(self):
        self.login(self.admin)
        with CaptureQueriesContext(connection) as before:
            self.client.get(reverse('report_equipment_status'))
        for i in range(15):
            item = InventoryItem.objects.create(name=f'Mouse {i}', category='Mouse', quantity=1, condition='good', lab=self.lab1)
            EquipmentIssue.objects.create(equipment=item, reporter=self.admin, description='x')
        with CaptureQueriesContext(connection) as after:
            self.client.get(reverse('report_equipment_status'))
        self.assertEqual(len(after.captured_queries), len(before.captured_queries))

    # ------------------------------------------------------------ 3. bad query strings
    def test_bad_filter_values_return_the_normal_page(self):
        for user in (self.admin, self.ic1):
            self.login(user)
            for url in (reverse('inventory') + '?lab=abc', reverse('repair_history') + '?equipment=abc',
                        reverse('repair_history') + '?technician=abc', reverse('repair_history') + '?date_from=notadate',
                        reverse('repair_history') + '?date_to=2026-99-99', reverse('report_maintenance') + '?equipment=abc',
                        reverse('report_equipment_status') + '?date_from=bad&lab=x'):
                self.assertEqual(self.client.get(url).status_code, 200, (user.email, url))
        self.login(self.admin)
        r = self.client.post(reverse('inventory_bulk_delete'), {'selected_ids': ['abc', str(self.never.pk)]})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(InventoryItem.objects.filter(pk=self.never.pk).exists())  # the valid id still worked
        self.assertTrue(InventoryItem.objects.filter(pk=self.mon.pk).exists())

    # ------------------------------------------------------------ 4 + 5. completion / resolve
    def test_completion_requires_notes_and_happens_once(self):
        log = MaintenanceLog.objects.filter(equipment=self.mon, completed=False).get()
        self.login(self.ic1)
        today = timezone.localdate().isoformat()
        r = self.client.post(reverse('maintenance_complete', args=[log.pk]),
                             {'outcome': 'fixed', 'resulting_condition': 'good', 'work_performed': '   ', 'completed_on': today})
        self.assertTrue(r.context['form'].errors.get('work_performed'))      # work performed is required
        log.refresh_from_db()
        self.assertFalse(log.completed)
        self.client.post(reverse('maintenance_complete', args=[log.pk]),
                         {'outcome': 'fixed', 'resulting_condition': 'good', 'work_performed': 'Cleaned', 'completed_on': today})
        log.refresh_from_db()
        self.assertTrue(log.completed)
        sent = Notification.objects.count()
        r = self.client.post(reverse('maintenance_complete', args=[log.pk]),
                             {'outcome': 'fixed', 'resulting_condition': 'good', 'work_performed': 'Overwrite',
                              'completed_on': today}, follow=True)
        self.assertContains(r, 'already recorded as completed')
        log.refresh_from_db()
        self.assertEqual(log.completion_notes, 'Cleaned')
        self.assertEqual(Notification.objects.count(), sent)

    def test_completion_returns_item_only_when_ticked(self):
        # Phase 3: the OUTCOME decides; only Fixed (with the condition after repair) returns the item
        today = timezone.localdate()
        InventoryItem.objects.filter(pk=self.old.pk).update(condition='damaged', status='under_maintenance')
        fixed = MaintenanceLog.objects.create(equipment=self.old, maintenance_date=today)
        self.login(self.admin)
        self.client.post(reverse('maintenance_complete', args=[fixed.pk]),
                         {'outcome': 'fixed', 'resulting_condition': 'good', 'work_performed': 'Replaced battery',
                          'completed_on': today.isoformat()})
        self.old.refresh_from_db()
        self.assertEqual((self.old.status, self.old.condition, self.old.last_checked), ('in_service', 'good', today))
        # not fixed: stays under maintenance, damaged
        InventoryItem.objects.filter(pk=self.old.pk).update(condition='damaged', status='under_maintenance', last_checked=None)
        not_fixed = MaintenanceLog.objects.create(equipment=self.old, maintenance_date=today)
        self.client.post(reverse('maintenance_complete', args=[not_fixed.pk]),
                         {'outcome': 'not_fixed', 'work_performed': 'Part on order', 'completed_on': today.isoformat()})
        self.old.refresh_from_db()
        self.assertEqual((self.old.status, self.old.condition, self.old.last_checked), ('under_maintenance', 'damaged', None))
        # a Retired item is never brought back
        InventoryItem.objects.filter(pk=self.old.pk).update(status='retired')
        retired = MaintenanceLog.objects.create(equipment=self.old, maintenance_date=today)
        self.client.post(reverse('maintenance_complete', args=[retired.pk]),
                         {'outcome': 'fixed', 'resulting_condition': 'good', 'work_performed': 'Checked',
                          'completed_on': today.isoformat()})
        self.old.refresh_from_db()
        self.assertEqual(self.old.status, 'retired')

    def test_resolve_requires_notes_and_happens_once(self):
        issue = EquipmentIssue.objects.get(equipment=self.mon)
        self.login(self.ic1)
        r = self.client.post(reverse('equipment_issue_resolve', args=[issue.pk]), {'resolution_notes': ''}, follow=True)
        self.assertContains(r, 'Add resolution notes')
        issue.refresh_from_db()
        self.assertEqual(issue.status, 'open')
        self.client.post(reverse('equipment_issue_resolve', args=[issue.pk]), {'resolution_notes': 'New cable'})
        sent = Notification.objects.count()
        r = self.client.post(reverse('equipment_issue_resolve', args=[issue.pk]), {'resolution_notes': 'Again'}, follow=True)
        self.assertContains(r, 'already resolved')
        issue.refresh_from_db()
        self.assertEqual((issue.status, issue.resolution_notes), ('resolved', 'New cable'))
        self.assertEqual(Notification.objects.count(), sent)

    # ------------------------------------------------------------ 6. contradictory states
    def test_status_page_refuses_operational_for_bad_condition(self):
        InventoryItem.objects.filter(pk=self.old.pk).update(condition='damaged', status='under_maintenance')
        self.login(self.ic1)
        r = self.client.post(reverse('inventory_status_update', args=[self.old.pk]), {'status': 'in_service'}, follow=True)
        self.assertContains(r, 'A Damaged item can')
        self.old.refresh_from_db()
        self.assertEqual(self.old.status, 'under_maintenance')
        # Retired keeps its condition; good items can still go In service
        self.client.post(reverse('inventory_status_update', args=[self.old.pk]), {'status': 'retired', 'reason': 'Dead'})
        self.old.refresh_from_db()
        self.assertEqual((self.old.status, self.old.condition), ('retired', 'damaged'))
        InventoryItem.objects.filter(pk=self.mon.pk).update(status='under_maintenance')
        self.client.post(reverse('inventory_status_update', args=[self.mon.pk]), {'status': 'in_service'})
        self.mon.refresh_from_db()
        self.assertEqual(self.mon.status, 'in_service')

    def test_form_never_saves_faulty_operational(self):
        form = InventoryItemForm(data={'name': 'Mouse', 'category': 'Mouse', 'quantity': 3, 'condition': 'damaged',
                                       'asset_type': 'other', 'lab': self.lab1.pk}, instance=self.mon)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().status, 'under_maintenance')  # Damaged never stays In service

    # ------------------------------------------------------------ 7. technicians
    def test_technician_choices_and_server_side_rule(self):
        choices = MaintenanceScheduleForm().fields['assigned_technician'].queryset
        self.assertFalse(choices.filter(pk__in=[self.gone.pk, self.inst.pk]).exists())
        self.assertTrue(choices.filter(pk__in=[self.admin.pk, self.ic1.pk]).exists())
        today = timezone.localdate()
        self.login(self.admin)
        url = reverse('maintenance_schedule')
        for bad in (self.ic2, self.gone, self.inst):  # other-lab In-Charge, deactivated, instructor (tampered POST)
            self.client.post(url, {'equipment': self.mon.pk, 'maintenance_date': today, 'assigned_technician': bad.pk,
                                   'problem': 'Check'})
            self.assertFalse(MaintenanceLog.objects.filter(assigned_technician=bad).exists(), bad.email)
        for good in (self.ic1, self.admin):
            self.client.post(url, {'equipment': self.mon.pk, 'maintenance_date': today, 'assigned_technician': good.pk,
                                   'problem': 'Check'})
            self.assertTrue(MaintenanceLog.objects.filter(assigned_technician=good).exists(), good.email)
        page = self.client.get(url).content.decode()
        self.assertIn('Ian One (Lab In-Charge · Lab 01)', page)
        self.assertIn(f'data-lab="{self.lab1.pk}"', page)

    def test_repair_history_technician_filter_scoped_for_incharge(self):
        self.login(self.ic1)
        techs = set(self.client.get(reverse('repair_history')).context['technicians'])
        self.assertIn(self.ic1, techs)
        self.assertNotIn(self.ic2, techs)
        self.login(self.admin)
        self.assertIn(self.ic2, set(self.client.get(reverse('repair_history')).context['technicians']))

    # ------------------------------------------------------------ 8. basic data rules
    def test_basic_data_rules(self):
        base = {'name': '  Wireless   mouse ', 'category': ' Mouse  ', 'quantity': 4, 'condition': 'good', 'lab': self.lab1.pk,
                'asset_type': 'other'}
        form = InventoryItemForm(data=base)
        self.assertTrue(form.is_valid())
        # Category is no longer an input: a new record takes it from the Equipment Type.
        self.assertEqual((form.cleaned_data['name'], form.cleaned_data['category']), ('Wireless mouse', 'Other / bulk item'))
        future = InventoryItemForm(data={**base, 'last_checked': timezone.localdate() + timedelta(days=1)})
        self.assertTrue(future.is_valid(), future.errors)
        self.assertNotIn('last_checked', future.cleaned_data)  # Inspection-owned; ignored on Add/Edit
        zero = InventoryItemForm(data={**base, 'quantity': 0})
        self.assertIn('quantity', zero.errors)
        self.login(self.admin)
        r = self.client.post(reverse('inventory_create'), {**base, 'name': 'monitor'}, follow=True)  # same name, other case
        self.assertContains(r, 'already has an item named')
        self.assertEqual(InventoryItem.objects.filter(lab=self.lab1, name__iexact='monitor').count(), 2)  # warned, not blocked
