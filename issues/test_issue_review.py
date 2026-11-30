"""Issue report review: Pending confirmation -> Confirmed (Open) / Rejected.

Covers Parts 1-7: a pending report changes nothing in Inventory / PC Power
Status / allocation; confirming applies the official-issue effects; blocking
and unblocking; reject needs a reason; unregistered equipment (link / register
/ duplicate / convert); General issues never touch the PC; lab scoping and
permissions; notification dedupe and idempotent decisions; concurrent confirm
vs reject; resolution clears the PC indicator only when nothing else is open;
the data migration; the ACTIVE_STATUSES guard.

Run: python manage.py test issues.test_issue_review --noinput
"""
import importlib
import re
import threading
from datetime import time
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from issues.models import Issue
from issues.review import ReviewError, confirm_report, reject_report
from labs.models import InventoryItem, Lab, PC
from labs.pc_state import connectivity_counts, workstation_indicators
from notifications.models import Notification
from scheduling.allocation import eligible_pc_ids

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
EDGE = dict(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
            CLOUD_SYNC_ROLE='edge')


def world(test):
    mk = User.objects.create_user
    test.lab = Lab.objects.create(name='Lab A', opening_time=time(0), closing_time=time(23, 59, 59))
    test.lab_b = Lab.objects.create(name='Lab B', opening_time=time(0), closing_time=time(23, 59, 59))
    test.pc = PC.objects.create(lab=test.lab, pc_id='A-01', ip_address='192.0.2.11', status='online')
    test.pc2 = PC.objects.create(lab=test.lab, pc_id='A-02', ip_address='192.0.2.12', status='online')
    test.pc_b = PC.objects.create(lab=test.lab_b, pc_id='B-01', ip_address='192.0.2.21', status='online')
    test.monitor = InventoryItem.objects.create(
        lab=test.lab, name='Dell Monitor', category='Monitor', asset_type='monitor', asset_tag='MON-A1',
        quantity=1, condition='good', status='in_service', assigned_pc=test.pc)
    test.webcam = InventoryItem.objects.create(
        lab=test.lab, name='Logitech Webcam', category='Other', asset_type='other', quantity=1,
        condition='good', status='in_service', assigned_pc=test.pc)
    test.keyboard2 = InventoryItem.objects.create(
        lab=test.lab, name='Keyboard Two', category='Keyboard', asset_type='keyboard', asset_tag='KB-A2',
        quantity=1, condition='good', status='in_service', assigned_pc=test.pc2)
    test.item_b = InventoryItem.objects.create(
        lab=test.lab_b, name='Lab B Mouse', category='Mouse', asset_type='mouse', asset_tag='MOU-B1',
        quantity=1, condition='good', status='in_service', assigned_pc=test.pc_b)
    test.admin = mk(email='rv-admin@x.test', password='pw-12345678', role='admin', email_verified=True,
                    first_name='Ada', last_name='Admin')
    test.inch = mk(email='rv-ia@x.test', password='pw-12345678', role='incharge', assigned_lab=test.lab,
                   email_verified=True, first_name='Ian', last_name='Charge')
    test.inch_b = mk(email='rv-ib@x.test', password='pw-12345678', role='incharge', assigned_lab=test.lab_b,
                     email_verified=True, first_name='Bea', last_name='Charge')
    test.inst = mk(email='rv-in@x.test', password='pw-12345678', role='instructor', email_verified=True,
                   first_name='Ina', last_name='Structor', id_number='INS-RV')


def report(test, user=None, **data):
    """An Instructor's report through the real form (Part 1)."""
    base = {'lab': test.lab.pk, 'pc': test.pc.pk, 'asset': test.monitor.pk,
            'title': 'Monitor flickers', 'description': 'Flickers every few seconds.',
            'issue_type': 'hardware', 'priority': 'high', 'pc_usable_hint': 'no'}
    base.update(data)
    base = {k: v for k, v in base.items() if v is not None}
    test.client.force_login(user or test.inst)
    test.client.post(reverse('issue_create'), base)
    return Issue.objects.filter(reported_by=user or test.inst).latest('pk')


def confirm(test, issue, user=None, **data):
    test.client.force_login(user or test.inch)
    # Notifications go out after the decision commits (transaction.on_commit).
    with test.captureOnCommitCallbacks(execute=True):
        return test.client.post(reverse('issue_confirm', args=[issue.pk]), {'block_pc': 'no', **data})


@override_settings(**EDGE)
class PendingReportTests(TestCase):
    def setUp(self):
        world(self)

    def test_report_is_pending_and_changes_nothing(self):
        issue = report(self)
        # "Is the PC still usable?" is no longer on the form: a posted value is ignored.
        self.assertEqual((issue.status, issue.issue_kind, issue.asset, issue.blocks_pc_use, issue.pc_usable_hint),
                         ('pending', 'equipment', self.monitor, False, ''))
        self.monitor.refresh_from_db()
        self.pc.refresh_from_db()
        self.assertEqual(self.monitor.status, 'in_service')              # Inventory / Equipment Status
        self.assertEqual(self.pc.condition, '')                           # no restriction
        self.assertEqual(workstation_indicators([self.pc.pk])[self.pc.pk]['issue_count'], 0)  # no indicator
        self.assertIn(self.pc.pk, eligible_pc_ids(self.lab))              # still reservable
        self.assertEqual(connectivity_counts(PC.objects.filter(lab=self.lab))['blocked'], 0)
        self.assertFalse(self.monitor.maintenance_logs.exists())          # Maintenance logs
        self.client.force_login(self.admin)
        detail = self.client.get(reverse('inventory_detail', args=[self.monitor.pk]))
        self.assertNotContains(detail, 'Monitor flickers')                # not in the item's history

    def test_visible_only_in_my_reports_and_pending_tab(self):
        issue = report(self)
        self.client.force_login(self.inst)
        self.assertContains(self.client.get(reverse('my_issues')), 'Pending confirmation')
        self.client.force_login(self.admin)
        default = self.client.get(reverse('issues'))
        self.assertNotIn(issue.pk, [i.pk for i in default.context['issues']])
        self.assertEqual(default.context['summary']['total'], 0)          # not an official issue
        tabs = {t['label']: t['count'] for t in default.context['view_tabs']}
        self.assertEqual(tabs['Pending confirmation'], 1)
        pending = self.client.get(reverse('issues'), {'status': 'pending'})
        self.assertEqual([i.pk for i in pending.context['issues']], [issue.pk])
        self.assertEqual(self.client.get(reverse('admin_dashboard')).context['pending_issue_reports_count'], 1)
        self.client.force_login(self.inch_b)                              # another lab's In-Charge
        self.assertEqual(self.client.get(reverse('issues'), {'status': 'pending'}).context['issues'].__len__(), 0)
        self.assertEqual(self.client.get(reverse('incharge_dashboard')).context['pending_issue_reports_count'], 0)

    def test_pending_report_cannot_be_assigned_updated_or_resolved(self):
        issue = report(self)
        self.client.force_login(self.inch)
        self.client.post(reverse('issue_assign', args=[issue.pk]), {'assigned_technician': self.inch.pk})
        self.client.post(reverse('issue_resolve', args=[issue.pk]), {'resolution_notes': 'x'})
        self.client.post(reverse('issue_update', args=[issue.pk]), {'status': 'in_progress'})
        issue.refresh_from_db()
        self.assertEqual((issue.status, issue.assigned_technician), ('pending', None))

    def test_simplified_form_rules(self):
        """Laboratory required; PC optional (only that lab's). With a PC the
        affected equipment is required: ACTIVE equipment allocated to THAT PC
        only. Without a PC it is a general laboratory report."""
        self.client.force_login(self.inst)
        form = self.client.get(reverse('issue_create')).content.decode()
        for removed in ('name="report_kind"', 'name="reported_equipment_name"', 'name="reported_equipment_category"',
                        'name="pc_usable_hint"', 'Not equipment-related', 'Not in the list', 'The PC itself / not sure'):
            self.assertNotIn(removed, form)
        # "Equipment name (asset tag)", no PC suffix; no tag -> name only.
        self.assertIn(f'value="{self.monitor.pk}" data-lab="{self.lab.pk}" data-pc="{self.pc.pk}">Dell Monitor (MON-A1)</option>', form)
        self.assertIn('>Logitech Webcam</option>', form)
        self.assertIn('Only equipment linked to this PC is listed.', form)
        base = {'lab': self.lab.pk, 'title': 't', 'description': 'd'}

        def errors(**data):
            response = self.client.post(reverse('issue_create'), {**base, **data})
            return response.context['form'].errors if response.context and 'form' in response.context else {}

        self.assertIn('lab', errors(lab=''))
        self.assertIn('asset', errors(pc=self.pc.pk))                                  # PC needs equipment
        self.assertIn('asset', errors(pc=self.pc2.pk, asset=self.monitor.pk))           # equipment of another PC
        self.assertIn('asset', errors(pc=self.pc.pk, asset=self.item_b.pk))             # another lab's equipment
        self.assertIn('pc', errors(pc=self.pc_b.pk, asset=self.item_b.pk))              # another lab's PC
        InventoryItem.objects.filter(pk=self.webcam.pk).update(status='retired')
        self.assertIn('asset', errors(pc=self.pc.pk, asset=self.webcam.pk))             # retired equipment
        for removed_option in ('none', 'unlisted'):                                    # sent by an old page
            self.assertIn('asset', errors(pc=self.pc.pk, asset=removed_option))
        empty_pc = PC.objects.create(lab=self.lab, pc_id='A-09', ip_address='192.0.2.19', status='online')
        self.assertIn('No equipment is registered to this PC yet', str(errors(pc=empty_pc.pk)))
        self.assertFalse(Issue.objects.exists())
        count = InventoryItem.objects.count()
        # Fields an old page may still send are ignored.
        issue = report(self, report_kind='unlisted', reported_equipment_name='Headset',
                       reported_equipment_category='other', pc_usable_hint='no')
        self.assertEqual((issue.issue_kind, issue.asset, issue.reported_equipment_name, issue.pc_usable_hint),
                         ('equipment', self.monitor, '', ''))
        general = report(self, pc=None, asset=self.monitor.pk, title='Aircon leaking',
                         reported_equipment_name='Headset', pc_usable_hint='no')
        self.assertEqual((general.issue_kind, general.pc, general.asset, general.reported_equipment_name,
                          general.pc_usable_hint), ('general', None, None, '', ''))
        self.assertEqual(InventoryItem.objects.count(), count)                         # never creates Inventory


@override_settings(**EDGE)
@patch('labs.network.unlock_pc', return_value=(True, 'ok'))
class ConfirmAndBlockTests(TestCase):
    def setUp(self):
        world(self)

    def test_confirm_registered_equipment_marks_has_issue_and_pc_indicator(self, _unlock):
        issue = report(self)
        confirm(self, issue)
        issue.refresh_from_db()
        self.monitor.refresh_from_db()
        self.assertEqual((issue.status, issue.confirmed_by, issue.blocks_pc_use), ('open', self.inch, False))
        self.assertEqual(self.monitor.status, 'has_issue')
        self.assertEqual(workstation_indicators([self.pc.pk])[self.pc.pk]['issue_count'], 1)
        self.assertIn(self.pc.pk, eligible_pc_ids(self.lab))              # not blocked by default
        self.assertTrue(Notification.objects.filter(user=self.inst, notification_type='issue_confirmed').exists())
        self.assertTrue(ActivityLog.objects.filter(action='issue_confirm', target_identifier=f'Issue #{issue.pk}').exists())
        self.client.force_login(self.admin)                               # now in the item's history
        self.assertContains(self.client.get(reverse('inventory_detail', args=[self.monitor.pk])), 'Monitor flickers')

    def test_block_and_unblock_affect_allocation_counts_and_agent_login(self, _unlock):
        from labs.views import verify_reservation_and_check_in
        from scheduling.models import Session
        issue = report(self)
        confirm(self, issue, block_pc='yes')
        issue.refresh_from_db()
        self.assertTrue(issue.blocks_pc_use)
        self.assertNotIn(self.pc.pk, eligible_pc_ids(self.lab))           # no reservation / allocation
        counts = connectivity_counts(PC.objects.filter(lab=self.lab))
        self.assertEqual((counts['available'], counts['blocked']), (1, 1))  # Blocked, not Available
        Session.objects.create(lab=self.lab, instructor=self.inst, requester_type='walk_in', requester_name='I',
                               requester_id_number='INS-RV', reservation_code='BLK001', subject='S',
                               date=timezone.localdate(), start_time=time(0), end_time=time(23, 59, 59),
                               pcs_requested=2)
        refused = verify_reservation_and_check_in(self.pc.ip_address, 'STU-1', 'BLK001', pc=self.pc)
        self.assertFalse(refused['ok'])
        self.assertIn('blocks its use', refused['error'])                 # clear agent message
        self.client.force_login(self.inch)
        self.client.post(reverse('issue_block_toggle', args=[issue.pk]), {'action': 'unblock'})
        issue.refresh_from_db()
        self.pc.refresh_from_db()
        self.assertFalse(issue.blocks_pc_use)
        self.assertEqual(self.pc.condition, '')
        self.assertIn(self.pc.pk, eligible_pc_ids(self.lab))
        self.assertTrue(verify_reservation_and_check_in(self.pc.ip_address, 'STU-1', 'BLK001', pc=self.pc)['ok'])
        self.client.post(reverse('issue_block_toggle', args=[issue.pk]), {'action': 'block'})
        self.assertNotIn(self.pc.pk, eligible_pc_ids(self.lab))
        self.assertEqual(ActivityLog.objects.filter(action__in=('pc_condition', 'pc_return'),
                                                    target_identifier=f'Issue #{issue.pk}').count(), 2)

    def test_reviewer_corrections_are_applied_and_logged(self, _unlock):
        issue = report(self)                                              # Monitor
        confirm(self, issue, asset=self.webcam.pk, priority='low')        # reviewer corrects it
        issue.refresh_from_db()
        self.assertEqual((issue.asset, issue.priority), (self.webcam, 'low'))
        log = ActivityLog.objects.get(action='issue_confirm')
        self.assertIn('Priority: High -> Low', log.details)
        self.assertIn('Logitech Webcam', log.details)

    def test_required_component_does_not_auto_block(self, _unlock):
        issue = report(self)
        confirm(self, issue)                                              # Block: No (default)
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.condition, '')                           # reviewer decided, not the rule
        self.assertIn(self.pc.pk, eligible_pc_ids(self.lab))


@override_settings(**EDGE)
class RejectTests(TestCase):
    def setUp(self):
        world(self)

    def test_reject_requires_reason_and_notifies(self):
        issue = report(self)
        self.client.force_login(self.inch)
        self.client.post(reverse('issue_reject', args=[issue.pk]), {'rejection_reason': '   '})
        issue.refresh_from_db()
        self.assertEqual(issue.status, 'pending')
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('issue_reject', args=[issue.pk]), {'rejection_reason': 'Duplicate of #3.'})
        issue.refresh_from_db()
        self.monitor.refresh_from_db()
        self.assertEqual((issue.status, issue.rejected_by, issue.rejection_reason), ('rejected', self.inch, 'Duplicate of #3.'))
        self.assertEqual(self.monitor.status, 'in_service')
        note = Notification.objects.get(user=self.inst, notification_type='issue_rejected')
        self.assertIn('Duplicate of #3.', note.message)
        self.client.force_login(self.inst)
        self.assertContains(self.client.get(reverse('my_issue_detail', args=[issue.pk])), 'Duplicate of #3.')
        self.client.force_login(self.admin)
        self.assertNotIn(issue.pk, [i.pk for i in self.client.get(reverse('issues')).context['issues']])
        rejected = self.client.get(reverse('issues'), {'status': 'rejected'})
        self.assertEqual([i.pk for i in rejected.context['issues']], [issue.pk])


@override_settings(**EDGE)
class UnregisteredEquipmentTests(TestCase):
    def setUp(self):
        world(self)
        # A HISTORIC report from the former "Equipment not in the list" option
        # (the form no longer offers it): it must still be reviewable.
        self.issue = Issue.objects.create(
            lab=self.lab, pc=self.pc, reported_by=self.inst, title='Webcam dead', description='No video.',
            status='pending', issue_kind='equipment', reported_equipment_name='logitech webcam',
            reported_equipment_category='other')

    def test_shows_name_and_not_in_inventory_and_needs_a_decision(self):
        self.client.force_login(self.admin)
        page = self.client.get(reverse('issues'), {'status': 'pending'})
        self.assertContains(page, 'logitech webcam')
        self.assertContains(page, 'Not in inventory')
        detail = self.client.get(reverse('issue_detail', args=[self.issue.pk]), **MODAL)
        self.assertEqual(detail.context['review']['similar'][0], self.webcam)   # likely match first
        confirm(self, self.issue)                                          # no decision
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'pending')

    def test_link_to_existing(self):
        confirm(self, self.issue, equipment_action='link', asset=self.webcam.pk)
        self.issue.refresh_from_db()
        self.webcam.refresh_from_db()
        self.assertEqual((self.issue.status, self.issue.asset, self.webcam.status), ('open', self.webcam, 'has_issue'))

    def test_register_new_admin_only_and_duplicates(self):
        reg = {'equipment_action': 'register', 'reg-name': 'Headset', 'reg-asset_type': 'printer',
               'reg-asset_tag': 'MON-A1', 'reg-condition': 'damaged'}
        confirm(self, self.issue, **reg)                                   # In-Charge: Admin only
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'pending')
        before = InventoryItem.objects.count()
        confirm(self, self.issue, user=self.admin, **reg)                  # duplicate asset tag
        self.assertEqual(InventoryItem.objects.count(), before)
        confirm(self, self.issue, user=self.admin, **{**reg, 'reg-name': 'logitech webcam', 'reg-asset_tag': 'PRN-9'})
        self.assertEqual(InventoryItem.objects.count(), before)            # same name: warned, not saved
        confirm(self, self.issue, user=self.admin, **{**reg, 'reg-asset_tag': 'PRN-9'})
        self.issue.refresh_from_db()
        item = InventoryItem.objects.get(asset_tag='PRN-9')
        self.assertEqual((item.lab, item.assigned_pc, item.status), (self.lab, self.pc, 'has_issue'))
        self.assertEqual((self.issue.status, self.issue.asset), ('open', item))

    def test_convert_to_general(self):
        confirm(self, self.issue, equipment_action='general', block_pc='yes')
        self.issue.refresh_from_db()
        # A General issue never blocks or flags a PC, even an older one naming it.
        self.assertEqual((self.issue.status, self.issue.issue_kind, self.issue.asset, self.issue.blocks_pc_use),
                         ('open', 'general', None, False))
        self.assertEqual(workstation_indicators([self.pc.pk])[self.pc.pk]['issue_count'], 0)
        self.webcam.refresh_from_db()
        self.assertEqual(self.webcam.status, 'in_service')                          # no equipment marked


@override_settings(**EDGE)
class GeneralIssueTests(TestCase):
    def setUp(self):
        world(self)

    def test_general_issue_never_touches_inventory_or_pc(self):
        issue = report(self, title='Aircon leaking', pc=None, asset=None)   # laboratory only
        self.assertEqual((issue.issue_kind, issue.pc, issue.asset), ('general', None, None))
        confirm(self, issue, block_pc='yes')
        issue.refresh_from_db()
        self.pc.refresh_from_db()
        self.monitor.refresh_from_db()
        self.assertEqual((issue.status, issue.issue_kind, issue.blocks_pc_use), ('open', 'general', False))
        self.assertEqual(self.monitor.status, 'in_service')
        self.assertEqual(self.pc.condition, '')
        self.assertEqual(workstation_indicators([self.pc.pk])[self.pc.pk]['issue_count'], 0)
        self.assertIn(self.pc.pk, eligible_pc_ids(self.lab))
        self.client.force_login(self.inch)
        self.client.post(reverse('issue_block_toggle', args=[issue.pk]), {'action': 'block'})
        self.assertIn(self.pc.pk, eligible_pc_ids(self.lab))
        self.client.force_login(self.admin)
        self.assertEqual([i.pk for i in self.client.get(reverse('issues'), {'report_type': 'general'})
                          .context['issues']], [issue.pk])


@override_settings(**EDGE)
class PermissionTests(TestCase):
    def setUp(self):
        world(self)
        self.issue = report(self)

    def test_only_admin_and_that_labs_incharge_can_review(self):
        for user, code in ((self.inch_b, 404), (self.inst, 403)):
            self.client.force_login(user)
            self.assertEqual(self.client.post(reverse('issue_confirm', args=[self.issue.pk]), {}).status_code, code)
            self.assertEqual(self.client.post(reverse('issue_reject', args=[self.issue.pk]),
                                              {'rejection_reason': 'x'}).status_code, code)
        self.client.logout()
        self.assertNotEqual(self.client.post(reverse('issue_confirm', args=[self.issue.pk])).status_code, 200)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'pending')
        with self.assertRaises(ReviewError):
            confirm_report(self.issue.pk, self.inch_b)

    def test_url_tampering_with_another_labs_pc_or_equipment(self):
        confirm(self, self.issue, pc=self.pc_b.pk, asset=self.item_b.pk)
        self.issue.refresh_from_db()
        self.assertEqual((self.issue.status, self.issue.pc, self.issue.asset), ('open', self.pc, self.monitor))
        self.item_b.refresh_from_db()
        self.assertEqual(self.item_b.status, 'in_service')

    def test_admin_can_confirm_any_lab(self):
        confirm(self, self.issue, user=self.admin)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'open')


@override_settings(**EDGE)
class DedupeAndIdempotenceTests(TestCase):
    def setUp(self):
        world(self)

    def test_double_submit_one_report_one_notification_each(self):
        report(self)
        report(self)
        self.assertEqual(Issue.objects.count(), 1)
        self.assertEqual(Notification.objects.filter(notification_type='issue_pending').count(), 2)  # admin + lab In-Charge
        self.assertFalse(Notification.objects.filter(notification_type='issue_pending', user=self.inch_b).exists())

    def test_confirm_and_reject_are_idempotent(self):
        issue = report(self)
        confirm(self, issue)
        second = confirm(self, issue, block_pc='yes')
        self.assertEqual(second.status_code, 302)
        issue.refresh_from_db()
        self.assertFalse(issue.blocks_pc_use)                              # second click changed nothing
        with self.assertRaisesMessage(ReviewError, 'already confirmed'):
            confirm_report(issue.pk, self.admin)
        with self.assertRaisesMessage(ReviewError, 'already confirmed'):
            reject_report(issue.pk, self.admin, 'late')
        self.assertEqual(Notification.objects.filter(notification_type='issue_confirmed').count(), 1)
        self.assertEqual(ActivityLog.objects.filter(action='issue_confirm').count(), 1)


@override_settings(**EDGE)
class ResolutionTests(TestCase):
    def setUp(self):
        world(self)

    def test_indicator_clears_only_when_no_other_open_issue_remains(self):
        on_monitor = report(self)
        confirm(self, on_monitor, block_pc='yes')
        on_pc = report(self, asset=self.webcam.pk, title='Webcam dead', description='No video.')
        confirm(self, on_pc)
        self.client.force_login(self.inch)
        self.client.post(reverse('issue_resolve', args=[on_pc.pk]),
                         {'resolution_notes': 'Reconnected.', 'equipment_working': 'yes',
                          'verified_equipment_condition': 'good'})
        self.assertEqual(workstation_indicators([self.pc.pk])[self.pc.pk]['issue_count'], 1)   # monitor still open
        self.assertNotIn(self.pc.pk, eligible_pc_ids(self.lab))           # still blocked by the monitor issue
        self.client.post(reverse('issue_resolve', args=[on_monitor.pk]),
                         {'resolution_notes': 'Cable replaced.', 'equipment_working': 'yes',
                          'verified_equipment_condition': 'good'})
        self.monitor.refresh_from_db()
        self.assertEqual(workstation_indicators([self.pc.pk])[self.pc.pk]['issue_count'], 0)
        self.assertEqual(self.monitor.status, 'in_service')
        self.assertIn(self.pc.pk, eligible_pc_ids(self.lab))              # unblocked with the resolution


@override_settings(**EDGE)
class DeleteReleasesPcTests(TestCase):
    """Found during the walkthrough: deleting a blocking issue left its PC
    "Has issue" with nothing behind it (and no way to clear it)."""

    def setUp(self):
        world(self)

    def test_deleting_a_blocking_issue_releases_its_pc_and_equipment(self):
        issue = report(self)
        confirm(self, issue, block_pc='yes')
        self.assertNotIn(self.pc.pk, eligible_pc_ids(self.lab))
        self.client.force_login(self.admin)
        self.client.post(reverse('issue_delete', args=[issue.pk]))
        self.assertFalse(Issue.objects.filter(pk=issue.pk).exists())
        self.pc.refresh_from_db()
        self.monitor.refresh_from_db()
        self.assertEqual(self.pc.condition, '')
        self.assertIn(self.pc.pk, eligible_pc_ids(self.lab))
        self.assertEqual(self.monitor.status, 'in_service')

    def test_delete_keeps_pc_and_equipment_while_another_blocking_issue_remains(self):
        first = report(self)
        confirm(self, first, block_pc='yes')
        second = report(self, title='Monitor has dead pixels', description='Line of dead pixels.')
        confirm(self, second, block_pc='yes')
        self.client.force_login(self.admin)
        self.client.post(reverse('issue_delete', args=[first.pk]))
        self.pc.refresh_from_db()
        self.monitor.refresh_from_db()
        self.assertNotIn(self.pc.pk, eligible_pc_ids(self.lab))           # still blocked by the second issue
        self.assertEqual(self.pc.condition, 'issue')
        self.assertEqual(self.monitor.status, 'has_issue')                # second issue still open on it

    def test_delete_keeps_equipment_and_pc_while_maintenance_is_active(self):
        from labs.maintenance_workflows import start_maintenance
        from labs.models import MaintenanceLog
        issue = report(self)
        confirm(self, issue, block_pc='yes')
        log = MaintenanceLog.objects.create(equipment=self.monitor, pc=self.pc, issue=issue,
                                            maintenance_date=timezone.localdate(), problem='Flicker')
        start_maintenance(log, self.inch)
        self.client.force_login(self.admin)
        self.client.post(reverse('issue_delete', args=[issue.pk]))
        self.pc.refresh_from_db()
        self.monitor.refresh_from_db()
        self.assertEqual(self.monitor.status, 'under_maintenance')        # not restored while maintained
        self.assertNotIn(self.pc.pk, eligible_pc_ids(self.lab))           # required component in maintenance
        self.assertEqual(self.pc.condition, 'maintenance')


@override_settings(**EDGE)
class AutomaticStatusUntouchedTests(TestCase):
    """Online / Offline / In Use stay with the automatic monitoring and
    session logic: review decisions only change the restriction."""

    def setUp(self):
        world(self)

    def test_review_decisions_never_write_pc_status(self):
        PC.objects.filter(pk=self.pc2.pk).update(status='in_use')
        for pc_obj, status in ((self.pc, 'online'), (self.pc2, 'in_use')):
            issue = report(self, pc=pc_obj.pk, asset=(self.monitor if pc_obj == self.pc else self.keyboard2).pk,
                           title=f'Issue on {pc_obj.pc_id}')
            confirm(self, issue, block_pc='yes')
            pc_obj.refresh_from_db()
            self.assertEqual(pc_obj.status, status)                       # automatic status kept
            self.client.force_login(self.inch)
            self.client.post(reverse('issue_block_toggle', args=[issue.pk]), {'action': 'unblock'})
            pc_obj.refresh_from_db()
            self.assertEqual(pc_obj.status, status)
        rejected = report(self, title='Rejected one')
        self.client.force_login(self.inch)
        self.client.post(reverse('issue_reject', args=[rejected.pk]), {'rejection_reason': 'Not reproducible.'})
        self.pc.refresh_from_db()
        self.monitor.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.condition), ('online', ''))
        counts = connectivity_counts(PC.objects.filter(lab=self.lab))
        self.assertEqual(counts['available'] + counts['blocked'] + counts['in_use'] + counts['offline'],
                         counts['total'])


class DataMigrationTests(TestCase):
    def test_existing_issues_become_confirmed(self):
        from django.apps import apps
        lab = Lab.objects.create(name='Mig Lab')
        pc = PC.objects.create(lab=lab, pc_id='M-1')
        old = [Issue.objects.create(lab=lab, title=f'old {s}', status=s, pc=pc if s != 'resolved' else None)
               for s in ('open', 'assigned', 'in_progress', 'resolved')]
        Issue.objects.update(confirmed_at=None, issue_kind='equipment')
        migration = importlib.import_module('issues.migrations.0017_existing_issues_confirmed')
        migration.mark_existing_confirmed(apps, None)
        for issue in old:
            issue.refresh_from_db()
            self.assertEqual(issue.confirmed_at, issue.created_at)
            self.assertIn(issue.status, ('open', 'assigned', 'in_progress', 'resolved'))   # status unchanged
        self.assertEqual({i.issue_kind for i in Issue.objects.filter(pc=pc)}, {'equipment'})
        self.assertEqual(Issue.objects.get(title='old resolved').issue_kind, 'general')


class ActiveStatusesGuardTests(TestCase):
    """Pending / Rejected reports must never count as active issues: code
    uses Issue.ACTIVE_STATUSES / .active() / .is_active, never
    exclude(status='resolved') on Issue querysets."""

    def test_no_exclude_resolved_on_issue_querysets(self):
        root = Path(settings.BASE_DIR)
        offenders = []
        pattern = re.compile(r"""exclude\(status=['"]resolved['"]\)""")
        for folder in ('accounts', 'issues', 'labs', 'notifications', 'scheduling', 'cloud_sync', 'compulab'):
            for path in (root / folder).rglob('*.py'):
                if 'migrations' in path.parts or path.name.startswith('test') or path.name == 'tests.py':
                    continue
                for n, line in enumerate(path.read_text(encoding='utf-8', errors='ignore').splitlines(), 1):
                    if pattern.search(line) and 'EquipmentIssue' not in line and not line.lstrip().startswith('#'):
                        offenders.append(f'{path.relative_to(root)}:{n}')
        self.assertEqual(offenders, [])

    def test_active_excludes_review_statuses(self):
        lab = Lab.objects.create(name='Guard Lab')
        for s in ('pending', 'open', 'assigned', 'in_progress', 'resolved', 'rejected'):
            Issue.objects.create(lab=lab, title=s, status=s)
        self.assertEqual(set(Issue.objects.active().values_list('status', flat=True)),
                         {'open', 'assigned', 'in_progress'})
        self.assertEqual(set(Issue.objects.official().values_list('status', flat=True)),
                         {'open', 'assigned', 'in_progress', 'resolved'})


@override_settings(**EDGE)
class ConcurrentReviewTests(TransactionTestCase):
    """Two reviewers press Confirm and Reject at the same moment: the issue row
    lock lets exactly one decision through."""

    def test_confirm_vs_reject(self):
        world(self)
        issue = Issue.objects.create(lab=self.lab, pc=self.pc, asset=self.monitor, reported_by=self.inst,
                                     title='Race', status='pending')
        barrier = threading.Barrier(2)
        results = {}

        def run(name, fn):
            try:
                barrier.wait(timeout=10)
                fn()
                results[name] = 'ok'
            except ReviewError as error:
                results[name] = str(error)
            except Exception as error:      # surfaced by the assertions below
                results[name] = f'unexpected {error!r}'
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=run, args=('confirm', lambda: confirm_report(issue.pk, self.admin))),
            threading.Thread(target=run, args=('reject', lambda: reject_report(issue.pk, self.inch, 'No.'))),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        issue.refresh_from_db()
        self.assertEqual(sorted(results.values()).count('ok'), 1, results)
        self.assertTrue(all(v == 'ok' or 'already' in v for v in results.values()), results)
        self.assertIn(issue.status, ('open', 'rejected'))
        self.assertEqual(ActivityLog.objects.filter(action__in=('issue_confirm', 'issue_reject')).count(), 1)
