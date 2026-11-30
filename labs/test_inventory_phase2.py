"""Inventory Phase 2: physical inspection (Missing + discrepancy report),
transfer, the per-lab checklist and the history they leave."""
from datetime import time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from issues.models import Issue
from labs.asset_workflows import record_inspection, transfer_asset
from labs.models import PC, AssetInspection, AssetMovement, InventoryItem, Lab
from notifications.models import Notification

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class InventoryPhase2Tests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab1 = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(7), closing_time=time(21))
        cls.pc1 = PC.objects.create(lab=cls.lab1, pc_id='PC-01', ip_address='192.0.2.1', status='online')
        cls.pc2 = PC.objects.create(lab=cls.lab1, pc_id='PC-02')
        cls.pc21 = PC.objects.create(lab=cls.lab2, pc_id='PC-21')
        mk = User.objects.create_user
        cls.admin = mk(email='p2-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ic1 = mk(email='p2-ic1@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab1,
                     email_verified=True, first_name='Ian', last_name='One')
        cls.ic2 = mk(email='p2-ic2@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab2,
                     email_verified=True, first_name='Iva', last_name='Two')

    def setUp(self):
        self.mon = InventoryItem.objects.create(
            lab=self.lab1, name='Monitor', category='Monitor', asset_type='monitor', asset_tag='MON-1', quantity=1,
            condition='fair', needs_inspection=True, assigned_pc=self.pc1, custodian=self.ic1)
        self.spare = InventoryItem.objects.create(
            lab=self.lab1, name='Spare monitor', category='Monitor', asset_type='monitor', asset_tag='MON-2',
            quantity=1, condition='good')
        self.today = timezone.localdate()

    # ---- inspection
    def test_found_updates_condition_and_history(self):
        ins, created = record_inspection(self.mon, self.ic1, self.today, True, 'good', 'Screen clean')
        self.mon.refresh_from_db()
        self.assertTrue(created)
        self.assertEqual((self.mon.condition, self.mon.status, self.mon.needs_inspection, self.mon.last_checked),
                         ('good', 'in_service', False, self.today))
        self.assertEqual((ins.previous_condition, ins.resulting_status, ins.inspector), ('fair', 'in_service', self.ic1))
        record_inspection(self.mon, self.ic1, self.today, True, 'damaged', 'Cracked bezel')
        self.mon.refresh_from_db()
        self.assertEqual((self.mon.condition, self.mon.status), ('damaged', 'under_maintenance'))   # never Damaged + In service
        self.assertEqual(self.mon.inspections.count(), 2)

    def test_not_found_makes_missing_with_one_discrepancy_report_and_found_again_reverses(self):
        with self.captureOnCommitCallbacks(execute=True):     # the notification is sent after commit
            ins, _ = record_inspection(self.mon, self.ic1, self.today, False, '', 'Not on PC-01 or in the cabinet')
        self.mon.refresh_from_db()
        self.assertEqual(self.mon.status, 'missing')
        issue = ins.discrepancy_issue
        self.assertEqual((issue.asset, issue.lab, issue.pc, issue.status), (self.mon, self.lab1, self.pc1, 'open'))
        self.assertTrue(Notification.objects.filter(event_key=f'issue_reported:{issue.pk}').exists())
        sent = Notification.objects.count()
        # inspected again next day, still not found: same report, no new notification
        with self.captureOnCommitCallbacks(execute=True):
            again, _ = record_inspection(self.mon, self.ic1, self.today, False, '', 'Still not found after asking')
        self.assertEqual(again.discrepancy_issue, issue)
        self.assertEqual(Issue.objects.filter(asset=self.mon).count(), 1)
        self.assertEqual(Notification.objects.count(), sent)
        self.assertEqual(self.mon.assigned_pc, self.pc1)               # its recorded place is kept
        # found later: back in service, its own report closed with a note, history kept
        record_inspection(self.mon, self.admin, self.today, True, 'fair', 'Found in the storeroom')
        self.mon.refresh_from_db()
        issue.refresh_from_db()
        self.assertEqual(self.mon.status, 'in_service')
        self.assertEqual(issue.status, 'resolved')
        self.assertIn('Found during the inspection', issue.resolution_notes)
        self.assertEqual(list(self.mon.inspections.values_list('resulting_status', flat=True)),
                         ['in_service', 'missing', 'missing'])

    def test_missing_item_comes_back_only_through_an_inspection(self):
        record_inspection(self.mon, self.ic1, self.today, False, '', 'Gone')
        self.client.force_login(self.ic1)
        self.client.post(reverse('inventory_status_update', args=[self.mon.pk]), {'status': 'in_service'})
        self.mon.refresh_from_db()
        self.assertEqual(self.mon.status, 'missing')
        body = self.client.get(reverse('inventory_detail', args=[self.mon.pk]), **MODAL).content.decode()
        self.assertNotIn('name="status"', body)

    def test_unrelated_open_report_is_not_resolved_when_found(self):
        other = Issue.objects.create(lab=self.lab1, asset=self.mon, title='Flicker', reported_by=self.ic1)
        record_inspection(self.mon, self.ic1, self.today, False, '', 'Gone')
        record_inspection(self.mon, self.ic1, self.today, True, 'good', 'Back')
        other.refresh_from_db()
        self.assertEqual(other.status, 'open')

    def test_retry_is_not_a_second_inspection_and_rules_are_enforced(self):
        record_inspection(self.mon, self.ic1, self.today, True, 'good', 'ok')
        _, created = record_inspection(self.mon, self.ic1, self.today, True, 'good', 'ok')   # double submit
        self.assertFalse(created)
        self.assertEqual(self.mon.inspections.count(), 1)
        for args in ((self.today + timedelta(days=1), True, 'good', ''), (self.today, True, '', ''),
                     (self.today, False, '', '')):
            with self.assertRaises(ValidationError):
                record_inspection(self.mon, self.ic1, *args)
        with self.assertRaises(ValidationError):
            record_inspection(self.mon, self.ic2, self.today, True, 'good', '')             # other lab's In-Charge
        InventoryItem.objects.filter(pk=self.mon.pk).update(status='retired')
        with self.assertRaises(ValidationError):
            record_inspection(self.mon, self.ic1, self.today, True, 'good', '')

    def test_an_unreachable_pc_never_makes_its_equipment_missing(self):
        from labs.network import refresh_pc_statuses
        with patch('labs.network.check_pc', side_effect=lambda pc: (pc, False)):
            refresh_pc_statuses(PC.objects.filter(pk=self.pc1.pk))
        self.mon.refresh_from_db()
        self.assertEqual(self.mon.status, 'in_service')
        self.assertFalse(AssetInspection.objects.exists())

    # ---- transfer
    def test_transfer_records_history_and_follows_the_new_lab(self):
        move = transfer_asset(self.mon, self.admin, self.lab2, self.pc21, self.today, 'Lab 02 needs it')
        self.mon.refresh_from_db()
        self.assertEqual((self.mon.lab, self.mon.assigned_pc, self.mon.custodian), (self.lab2, self.pc21, self.ic2))
        self.assertEqual((move.from_lab, move.from_pc, move.to_lab, move.to_pc, move.actor),
                         (self.lab1, self.pc1, self.lab2, self.pc21, self.admin))

    def test_transfer_rules(self):
        with self.assertRaises(ValidationError):                       # In-Charge: own lab only
            transfer_asset(self.mon, self.ic1, self.lab2, None, self.today, 'x')
        transfer_asset(self.mon, self.ic1, self.lab1, self.pc2, self.today, 'Moved desks')
        self.spare.assigned_pc = self.pc1
        self.spare.save()
        with self.assertRaises(ValidationError) as ctx:                # PC-02 already has this monitor
            transfer_asset(self.spare, self.admin, self.lab1, self.pc2, self.today, 'x')
        self.assertIn('PC-02 already has a monitor', ctx.exception.messages[0])
        for bad in ((self.lab1, self.pc21, 'x'), (self.lab1, self.pc2, '')):
            with self.assertRaises(ValidationError):
                transfer_asset(self.mon, self.admin, bad[0], bad[1], self.today, bad[2])
        InventoryItem.objects.filter(pk=self.mon.pk).update(status='missing')
        self.mon.refresh_from_db()
        with self.assertRaises(ValidationError):
            transfer_asset(self.mon, self.admin, self.lab2, None, self.today, 'x')

    # ---- pages
    def test_modal_forms_and_detail_history(self):
        self.client.force_login(self.ic1)
        for name in ('inventory_inspect', 'inventory_transfer'):
            self.assertEqual(self.client.get(reverse(name, args=[self.mon.pk]), **MODAL).status_code, 200, name)
        r = self.client.post(reverse('inventory_inspect', args=[self.mon.pk]),
                             {'inspected_on': self.today.isoformat(), 'located': 'no', 'findings': 'Gone'}, **MODAL)
        self.assertEqual(r.json().get('success'), True)
        r = self.client.post(reverse('inventory_inspect', args=[self.mon.pk]),
                             {'inspected_on': self.today.isoformat(), 'located': 'no', 'findings': ''}, **MODAL)
        self.assertContains(r, 'Describe where you looked')                              # inline error
        body = self.client.get(reverse('inventory_detail', args=[self.mon.pk]), **MODAL).content.decode()
        for text in ('Inspections', 'Not found', 'Transfers and replacements', 'Linked reports', 'Missing equipment'):
            self.assertIn(text, body)
        self.client.force_login(self.ic2)                              # other lab: not found at all
        self.assertEqual(self.client.get(reverse('inventory_inspect', args=[self.mon.pk]), **MODAL).status_code, 404)

    def test_checklist_records_marked_rows_only_and_reports_row_errors(self):
        self.client.force_login(self.ic1)
        r = self.client.get(reverse('inventory_checklist'), {'lab': self.lab2.pk})   # In-Charge: own lab regardless
        self.assertEqual(r.context['lab'], self.lab1)
        r = self.client.post(reverse('inventory_checklist'), {
            'inspected_on': self.today.isoformat(),
            f'located_{self.mon.pk}': 'yes', f'condition_{self.mon.pk}': 'good',
            f'located_{self.spare.pk}': 'no', f'findings_{self.spare.pk}': ''})        # missing findings: row error
        self.assertContains(r, 'Describe where you looked')
        self.assertEqual(self.mon.inspections.count(), 1)
        self.assertEqual(self.spare.inspections.count(), 0)
        r = self.client.post(reverse('inventory_checklist'), {
            'inspected_on': self.today.isoformat(), f'located_{self.spare.pk}': 'no',
            f'findings_{self.spare.pk}': 'Not in cabinet'})
        self.spare.refresh_from_db()
        self.assertEqual(self.spare.status, 'missing')
        from django.contrib.messages import get_messages
        self.assertIn('1 inspection(s) recorded; 1 marked Missing', ' '.join(str(m) for m in get_messages(r.wsgi_request)))

    def test_new_history_tables_replicate(self):
        from cloud_sync.replica import POLICIES
        labels = [p.label for p in POLICIES]
        self.assertLess(labels.index('issues.Issue'), labels.index('labs.AssetInspection'))
        self.assertIn('labs.AssetMovement', labels)
