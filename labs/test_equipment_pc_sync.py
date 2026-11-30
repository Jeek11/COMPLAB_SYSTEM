"""PC Power Status / Inventory / Reported Issues / Maintenance synchronization,
View Linked Equipment, Force Release (stuck sessions only) and the automatic
return to service. Test numbers in docstrings refer to the requirement list
(section 15) they cover."""
import re
from datetime import time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from accounts.models import ActivityLog
from issues.models import Issue
from labs.maintenance_workflows import complete_maintenance, start_maintenance
from labs.models import PC, InventoryItem, Lab, MaintenanceLog
from labs.pc_restrictions import blockers
from notifications.models import Notification
from scheduling.models import Session, SessionCheckIn

User = get_user_model()
AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


def msgs(response):
    return ' '.join(str(m) for m in get_messages(response.wsgi_request))


def row_html(page, pc_id):
    match = re.search(rf'<tr data-pc="{re.escape(pc_id)}">(.*?)</tr>', page, re.S)
    assert match, f'no row for {pc_id}'
    return match.group(1)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   CLOUD_SYNC_ROLE='edge', STALE_HEARTBEAT_MINUTES=5, STALE_PC_GRACE_MINUTES=15,
                   STALE_PC_FALLBACK_HOURS=4)
class World(TestCase):
    """Lab 01 / PC 01 with Monitor, Keyboard, Mouse (required) and an AVR (UPS);
    PC 02 with nothing linked; Lab 02 / PC 21 for scope checks."""

    def setUp(self):
        self.lab = Lab.objects.create(name='Lab 01')
        self.lab2 = Lab.objects.create(name='Lab 02')
        self.admin = User.objects.create_user(email='sy-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.incharge = User.objects.create_user(email='sy-ic@x.test', password='pw-12345678', role='incharge',
                                                 assigned_lab=self.lab, email_verified=True,
                                                 first_name='Ina', last_name='Charge')
        self.other_ic = User.objects.create_user(email='sy-ic2@x.test', password='pw-12345678', role='incharge',
                                                 assigned_lab=self.lab2, email_verified=True)
        self.instructor = User.objects.create_user(email='sy-inst@x.test', password='pw-12345678',
                                                   role='instructor', email_verified=True, id_number='INS-SY',
                                                   first_name='Ian', last_name='Structor')
        self.student = User.objects.create_user(email='sy-stu@x.test', password='pw-12345678', role='student',
                                                email_verified=True, id_number='STU-SY', first_name='Stu',
                                                last_name='Dent')
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC 01', ip_address='192.0.2.31', status='online')
        self.pc2 = PC.objects.create(lab=self.lab, pc_id='PC 02', ip_address='192.0.2.32', status='online')
        self.far = PC.objects.create(lab=self.lab2, pc_id='PC 21', ip_address='192.0.2.41', status='online')

        def item(asset_type, tag, name, **extra):
            return InventoryItem.objects.create(asset_type=asset_type, asset_tag=tag, name=name, category=name,
                                                quantity=1, condition='good', lab=self.lab, assigned_pc=self.pc,
                                                brand='Acme', model_name=f'{tag}-M', **extra)
        self.monitor = item('monitor', 'MON-1', 'Monitor')
        self.keyboard = item('keyboard', 'KB-1', 'Keyboard')
        self.mouse = item('mouse', 'MS-1', 'Mouse')
        self.avr = item('ups', 'AVR-1', 'AVR')
        self.spare_kb = InventoryItem.objects.create(asset_type='keyboard', asset_tag='KB-001', name='Keyboard',
                                                     category='Keyboard', quantity=1, condition='good',
                                                     status='retired', lab=self.lab)

    # ------------------------------------------------------------------ helpers
    def login(self, user):
        self.client.force_login(user)

    def api(self):
        return {r['pc_id']: r for r in self.client.get(reverse('pc_status_api')).json()['pcs']}

    def page(self):
        return self.client.get(reverse('pc_status'), {'lab': self.lab.pk}).content.decode()

    def staff_report(self, pc=None, asset=None, title='Keys stuck', **extra):
        data = {'lab': self.lab.pk, 'pc': pc.pk if pc else '', 'asset': asset.pk if asset else '',
                'title': title, 'description': 'Several keys do not respond.', 'issue_type': 'hardware',
                'priority': 'medium', 'assigned_technician': self.incharge.pk, 'status': 'open',
                'blocks_pc_use': 'yes' if pc else ''}
        data.update(extra)
        return self.client.post(reverse('issue_create'), data)

    def resolve(self, issue):
        return self.client.post(reverse('issue_resolve', args=[issue.pk]), {
            'resolution_notes': 'Replaced the switch.', 'equipment_working': 'yes',
            'verified_equipment_condition': 'good'})

    def maintain(self, item, user=None):
        log = MaintenanceLog.objects.create(equipment=item, pc=item.assigned_pc,
                                            maintenance_date=timezone.localdate(), problem=f'{item} service')
        return start_maintenance(log, user or self.admin)

    def refresh(self, *objs):
        for obj in objs:
            obj.refresh_from_db()


# =========================================================================== A. Inventory
class InventoryStatusTests(World):
    def test_has_issue_is_a_status_not_a_condition_and_manually_selectable(self):
        """1, 2, 9"""
        self.assertIn('has_issue', dict(InventoryItem.STATUS))
        self.assertNotIn('has_issue', dict(InventoryItem.CONDITION))
        self.login(self.admin)
        self.client.post(reverse('inventory_status_update', args=[self.mouse.pk]), {'status': 'has_issue'})
        self.refresh(self.mouse)
        self.assertEqual((self.mouse.status, self.mouse.condition), ('has_issue', 'good'))

    def test_report_marks_only_the_affected_equipment(self):
        """3, 19, 23, 24"""
        self.login(self.admin)
        self.staff_report(pc=self.pc, asset=self.keyboard)
        issue = Issue.objects.get(title='Keys stuck')
        self.assertEqual((issue.pc_id, issue.asset_id), (self.pc.pk, self.keyboard.pk))
        self.refresh(self.keyboard, self.monitor, self.mouse, self.avr)
        self.assertEqual(self.keyboard.status, 'has_issue')
        self.assertEqual({self.monitor.status, self.mouse.status, self.avr.status}, {'in_service'})
        self.assertEqual(self.keyboard.condition, 'good')                       # condition untouched
        # Inventory linked reports history + Reported Issues module
        detail = self.client.get(reverse('inventory_detail', args=[self.keyboard.pk]))
        self.assertContains(detail, 'Keys stuck')
        self.assertContains(self.client.get(reverse('issues')), 'Keys stuck')

    def test_preventive_maintenance_keeps_condition(self):
        """4, 5"""
        self.maintain(self.monitor)
        self.refresh(self.monitor)
        self.assertEqual((self.monitor.status, self.monitor.condition), ('under_maintenance', 'good'))

    def test_cannot_return_to_in_service_with_blockers(self):
        """6"""
        self.login(self.admin)
        self.staff_report(pc=self.pc, asset=self.keyboard)
        self.client.post(reverse('inventory_status_update', args=[self.keyboard.pk]), {'status': 'in_service'})
        self.refresh(self.keyboard)
        self.assertEqual(self.keyboard.status, 'has_issue')
        self.maintain(self.avr)
        self.client.post(reverse('inventory_status_update', args=[self.avr.pk]), {'status': 'in_service'})
        self.refresh(self.avr)
        self.assertEqual(self.avr.status, 'under_maintenance')
        InventoryItem.objects.filter(pk=self.mouse.pk).update(status='has_issue', needs_inspection=True)
        r = self.client.post(reverse('inventory_status_update', args=[self.mouse.pk]), {'status': 'in_service'})
        self.assertIn('Verify the condition', msgs(r))

    def test_has_issue_refused_while_maintenance_runs(self):
        self.maintain(self.monitor)
        self.login(self.admin)
        r = self.client.post(reverse('inventory_status_update', args=[self.monitor.pk]), {'status': 'has_issue'})
        self.assertIn('takes priority', msgs(r))
        self.refresh(self.monitor)
        self.assertEqual(self.monitor.status, 'under_maintenance')

    def test_maintenance_completed_while_another_issue_is_open_shows_has_issue(self):
        """7, 70"""
        self.login(self.admin)
        self.staff_report(pc=self.pc, asset=self.keyboard, title='Keys stuck')
        self.staff_report(pc=self.pc, asset=self.keyboard, title='Cable frayed')
        log = self.maintain(self.keyboard)
        first = Issue.objects.get(title='Keys stuck')
        log.issue = first
        log.save(update_fields=['issue'])
        complete_maintenance(log, self.admin, timezone.localdate(), 'fixed', 'Cleaned keys',
                             resulting_condition='good', resolve_issue=True)
        self.refresh(self.keyboard, first)
        self.assertEqual(first.status, 'resolved')
        self.assertEqual(self.keyboard.status, 'has_issue')        # "Cable frayed" still open
        self.assertEqual(Issue.objects.get(title='Cable frayed').status, 'open')   # not auto-resolved

    def test_multiple_issues_keep_has_issue_until_the_last_is_resolved(self):
        """22"""
        self.login(self.admin)
        self.staff_report(pc=self.pc, asset=self.keyboard, title='Keys stuck')
        self.staff_report(pc=self.pc, asset=self.keyboard, title='Cable frayed')
        self.resolve(Issue.objects.get(title='Keys stuck'))
        self.refresh(self.keyboard)
        self.assertEqual(self.keyboard.status, 'has_issue')
        self.resolve(Issue.objects.get(title='Cable frayed'))
        self.refresh(self.keyboard)
        self.assertEqual(self.keyboard.status, 'in_service')
        self.assertEqual(Issue.objects.filter(asset=self.keyboard).count(), 2)   # history kept

    def test_lifecycle_statuses_preserved(self):
        """8"""
        self.assertTrue({'missing', 'for_disposal', 'retired', 'disposed'} <= set(dict(InventoryItem.STATUS)))
        InventoryItem.objects.filter(pk=self.mouse.pk).update(status='missing')
        self.login(self.admin)
        self.client.post(reverse('inventory_status_update', args=[self.mouse.pk]), {'status': 'has_issue'})
        self.refresh(self.mouse)
        self.assertEqual(self.mouse.status, 'missing')

    def test_status_colors_and_filter_and_card(self):
        """72, 71"""
        self.login(self.admin)
        InventoryItem.objects.filter(pk=self.mouse.pk).update(status='has_issue')
        page = self.client.get(reverse('inventory'), {'type': 'all', 'status': 'has_issue'})
        self.assertContains(page, 'status-pill pill-has_issue')
        self.assertEqual(page.context['cards']['has_issue'], 1)
        listed = [i.pk for i in page.context['items']] if 'items' in page.context else None
        if listed is not None:
            self.assertEqual(listed, [self.mouse.pk])
        base = self.client.get(reverse('pc_status')).content.decode()
        self.assertRegex(base, r'\.pill-has_issue\s*\{[^}]*red')


# =========================================================================== B. Linked equipment + indicators
class LinkedEquipmentTests(World):
    def setUp(self):
        super().setUp()
        self.login(self.admin)
        self.staff_report(pc=self.pc, asset=self.keyboard)
        self.maintain(self.avr)

    def test_indicators_on_pc_power_status(self):
        """13, 14, 16, 69"""
        rows = self.api()
        self.assertTrue(rows['PC 01']['has_issue'])
        self.assertTrue(rows['PC 01']['has_maintenance'])
        self.assertIn('Keyboard (KB-1)', rows['PC 01']['issue_title'])
        self.assertIn('AVR (AVR-1)', rows['PC 01']['maintenance_title'])
        self.assertFalse(rows['PC 02']['has_issue'] or rows['PC 02']['has_maintenance'])
        row = row_html(self.page(), 'PC 01')
        self.assertIn('eq-issue', row)
        self.assertIn('eq-maint', row)
        self.refresh(self.pc)
        self.assertEqual(self.pc.status, 'online')        # power status never changed by equipment

    def test_multiple_equipment_issues_show_a_count(self):
        """15"""
        self.staff_report(pc=self.pc, asset=self.mouse, title='Mouse jumps')
        rows = self.api()
        self.assertEqual(rows['PC 01']['issue_count'], 2)
        self.assertIn('Has issue · 2', row_html(self.page(), 'PC 01'))

    def test_modal_lists_every_item_with_details(self):
        """10, 12, 18, 53"""
        r = self.client.get(reverse('pc_linked_equipment', args=[self.pc.pk]), **AJAX)
        self.assertEqual(r.status_code, 200)
        ctx = r.context
        self.assertEqual(len(ctx['items']), 4)
        self.assertEqual((ctx['issue_item_count'], ctx['maintenance_item_count']), (1, 1))
        body = r.content.decode()
        for text in ('Monitor', 'MON-1', 'Acme', 'MON-1-M', 'Keys stuck', 'Several keys do not respond',
                     'AVR (AVR-1) service', 'Lab 01'):
            self.assertIn(text, body)
        statuses = {i.asset_tag: i.status for i in ctx['items']}
        self.assertEqual(statuses, {i.asset_tag: i.status for i in InventoryItem.objects.filter(assigned_pc=self.pc)})
        self.assertNotIn('KB-001', body)       # retired, unassigned keyboard in the same lab

    def test_workstation_issue_is_separate(self):
        """20"""
        self.staff_report(pc=self.pc, title='Will not boot')
        r = self.client.get(reverse('pc_linked_equipment', args=[self.pc.pk]), **AJAX)
        self.assertEqual([i.title for i in r.context['workstation_issues']], ['Will not boot'])
        self.refresh(self.monitor, self.mouse)
        self.assertEqual({self.monitor.status, self.mouse.status}, {'in_service'})   # nothing else marked

    def test_pc_without_equipment_shows_empty_state(self):
        """11"""
        r = self.client.get(reverse('pc_linked_equipment', args=[self.pc2.pk]), **AJAX)
        self.assertContains(r, 'No equipment is linked to PC 02')

    def test_indicators_clear_when_restrictions_end(self):
        """17"""
        self.resolve(Issue.objects.get(title='Keys stuck'))
        log = MaintenanceLog.objects.get(equipment=self.avr)
        complete_maintenance(log, self.admin, timezone.localdate(), 'fixed', 'Battery replaced',
                             resulting_condition='good')
        rows = self.api()
        self.assertFalse(rows['PC 01']['has_issue'])
        self.assertFalse(rows['PC 01']['has_maintenance'])

    def test_modal_permissions(self):
        """67"""
        self.login(self.other_ic)
        self.assertEqual(self.client.get(reverse('pc_linked_equipment', args=[self.pc.pk])).status_code, 403)
        self.login(self.instructor)
        self.assertEqual(self.client.get(reverse('pc_linked_equipment', args=[self.pc.pk])).status_code, 403)
        self.login(self.incharge)
        self.assertEqual(self.client.get(reverse('pc_linked_equipment', args=[self.pc.pk])).status_code, 200)


# =========================================================================== C. Reported issues
class ReportedIssueTests(World):
    def test_equipment_of_another_pc_is_rejected(self):
        """21"""
        self.login(self.admin)
        r = self.staff_report(pc=self.pc2, asset=self.keyboard, title='Wrong pair')
        self.assertContains(r, 'is linked to PC 01, not PC 02')
        self.assertFalse(Issue.objects.filter(title='Wrong pair').exists())
        self.refresh(self.keyboard)
        self.assertEqual(self.keyboard.status, 'in_service')

    def test_instructor_reports_linked_equipment(self):
        """19"""
        self.login(self.instructor)
        self.client.post(reverse('issue_create'), {
            'lab': self.lab.pk, 'pc': self.pc.pk, 'asset': self.mouse.pk, 'title': 'Mouse dead',
            'description': 'No pointer.', 'issue_type': 'peripheral', 'priority': 'low', 'blocks_pc_use': 'no'})
        issue = Issue.objects.get(title='Mouse dead')
        self.assertEqual((issue.pc_id, issue.asset_id, issue.status), (self.pc.pk, self.mouse.pk, 'pending'))
        self.refresh(self.mouse, self.keyboard)
        self.assertEqual((self.mouse.status, self.keyboard.status), ('in_service', 'in_service'))  # pending
        self.login(self.admin)
        self.client.post(reverse('issue_confirm', args=[issue.pk]), {'block_pc': 'no'})
        self.refresh(self.mouse, self.keyboard)
        self.assertEqual((self.mouse.status, self.keyboard.status), ('has_issue', 'in_service'))

    def test_instructor_tampered_equipment_rejected(self):
        """21, 67"""
        self.login(self.instructor)
        # Equipment of another PC is refused.
        self.client.post(reverse('issue_create'), {
            'lab': self.lab.pk, 'pc': self.pc2.pk, 'asset': self.mouse.pk, 'title': 'Tamper A',
            'description': 'x', 'issue_type': 'other', 'priority': 'low'})
        self.assertFalse(Issue.objects.filter(title='Tamper A').exists())
        # No PC = a general laboratory issue (simplified form): posted equipment
        # is ignored, so nothing gets linked or marked.
        self.client.post(reverse('issue_create'), {
            'lab': self.lab.pk, 'pc': '', 'asset': self.mouse.pk, 'title': 'Tamper B',
            'description': 'x', 'issue_type': 'other', 'priority': 'low'})
        tamper_b = Issue.objects.get(title='Tamper B')
        self.assertEqual((tamper_b.issue_kind, tamper_b.pc, tamper_b.asset), ('general', None, None))
        self.refresh(self.mouse)
        self.assertEqual(self.mouse.status, 'in_service')

    def test_duplicate_submission_creates_one_report_and_one_set_of_notifications(self):
        """25, 73"""
        self.login(self.admin)
        self.staff_report(pc=self.pc, asset=self.keyboard, title='Double click')
        notes = Notification.objects.count()
        r = self.staff_report(pc=self.pc, asset=self.keyboard, title='Double click')
        self.assertIn('already logged', msgs(r))
        self.assertEqual(Issue.objects.filter(title='Double click').count(), 1)
        self.assertEqual(Notification.objects.count(), notes)

    def test_relinking_an_issue_restores_the_previous_equipment(self):
        """24"""
        self.login(self.admin)
        self.staff_report(pc=self.pc, asset=self.keyboard, title='Relink me')
        issue = Issue.objects.get(title='Relink me')
        self.client.post(reverse('issue_update', args=[issue.pk]), {
            'status': 'open', 'issue_type': 'hardware', 'priority': 'medium', 'notes': '',
            'asset': self.mouse.pk, 'blocks_pc_use': 'yes'})
        self.refresh(issue, self.keyboard, self.mouse)
        self.assertEqual(issue.asset_id, self.mouse.pk)
        self.assertEqual((self.keyboard.status, self.mouse.status), ('in_service', 'has_issue'))


# =========================================================================== D/E. Force Release
class ForceReleaseTests(World):
    def occupy(self, pc, minutes_idle, session=True, status='in_use'):
        now = timezone.now()
        s = None
        if session:
            s = Session.objects.create(lab=pc.lab, instructor=self.instructor, requester_type='instructor',
                                       requester_name='Ian Structor', requester_id_number='INS-SY',
                                       reservation_code=f'FR{Session.objects.count() + 1:04d}{pc.pk}',
                                       subject='Class',
                                       date=timezone.localdate(), start_time=time(0, 0), end_time=time(23, 59, 59))
        PC.objects.filter(pk=pc.pk).update(status=status, current_user=self.student, current_session=s,
                                          last_active=now - timedelta(minutes=minutes_idle))
        SessionCheckIn.objects.create(session=s, id_number='STU-SY', pc=pc, student=self.student,
                                      checkin_type='roster')
        pc.refresh_from_db()
        return s

    def visible(self, pc_id):
        row = row_html(self.page(), pc_id)
        match = re.search(r'<a [^>]*data-role="force-release"[^>]*>', row)
        self.assertIsNotNone(match, 'Force Release action missing from the row')
        return ' hidden' not in match.group(0)

    def test_visibility_rules(self):
        """26-35, 56"""
        self.login(self.admin)
        PC.objects.filter(pk=self.pc2.pk).update(status='offline')
        self.assertFalse(self.visible('PC 01'))                 # available
        self.assertFalse(self.visible('PC 02'))                 # offline, no session
        self.occupy(self.pc, minutes_idle=0.5)
        self.assertFalse(self.visible('PC 01'))                 # normal active session
        self.occupy(self.pc, minutes_idle=2)
        self.assertFalse(self.visible('PC 01'))                 # short heartbeat delay
        self.assertFalse(self.api()['PC 01']['stuck'])
        self.occupy(self.pc, minutes_idle=10)
        self.assertTrue(self.visible('PC 01'))                  # confirmed stuck
        self.assertTrue(self.api()['PC 01']['stuck'])
        PC.objects.filter(pk=self.pc.pk).update(last_active=timezone.now())
        self.assertFalse(self.api()['PC 01']['stuck'])          # recovered naturally

    def test_restricted_without_stuck_session_hidden_with_one_visible(self):
        """30, 31, 32, 33"""
        self.login(self.admin)
        self.staff_report(pc=self.pc, asset=self.keyboard)
        self.maintain(self.avr)
        self.assertFalse(self.visible('PC 01'))
        PC.objects.filter(pk=self.pc2.pk).update(status='offline', current_guest_name='Guest',
                                                 last_active=timezone.now() - timedelta(hours=5))
        self.assertTrue(self.visible('PC 02'))                  # offline with stuck guest session
        self.occupy(self.pc, minutes_idle=10)
        self.assertTrue(self.visible('PC 01'))                  # restrictions + stuck session

    def test_modal_replaces_browser_confirm(self):
        """36, 37, 55, 59"""
        self.login(self.admin)
        page = self.page()
        self.assertNotIn("return confirm('Release", page)
        self.occupy(self.pc, minutes_idle=10)
        r = self.client.get(reverse('pc_force_release', args=[self.pc.pk]), **AJAX)
        body = r.content.decode()
        for text in ('Force Release Stuck Session', 'PC 01', 'Lab 01', 'Stu Dent', 'Confirm Force Release',
                     'Cancel', 'No activity heartbeat', 'name="token"', 'data-modal-kind="confirm"'):
            self.assertIn(text, body)
        self.assertNotIn('confirm(', body)

    def test_cancel_changes_nothing_and_normal_session_rejected(self):
        """38, 41, 28"""
        self.login(self.admin)
        self.occupy(self.pc, minutes_idle=0.5)
        r = self.client.get(reverse('pc_force_release', args=[self.pc.pk]), **AJAX)
        self.assertContains(r, 'does not have a confirmed stuck session')
        from labs.network import stuck_session_token
        r = self.client.post(reverse('pc_force_release', args=[self.pc.pk]),
                             {'token': stuck_session_token(self.pc)}, **AJAX)
        self.assertFalse(r.json()['success'])
        self.assertIn('normal or recovered session', r.json()['error'])
        self.refresh(self.pc)
        self.assertEqual((self.pc.status, self.pc.current_user), ('in_use', self.student))
        self.assertFalse(SessionCheckIn.objects.filter(checked_out_at__isnull=False).exists())

    def test_release_keeps_history_and_restrictions(self):
        """39, 40, 44, 46-50, 52, 68"""
        self.login(self.admin)
        self.staff_report(pc=self.pc, asset=self.keyboard)
        self.maintain(self.avr)
        session = self.occupy(self.pc, minutes_idle=10)
        self.refresh(self.pc)
        condition_before = self.pc.condition
        last_active = self.pc.last_active
        token = re.search(r'name="token" value="([^"]+)"',
                          self.client.get(reverse('pc_force_release', args=[self.pc.pk]), **AJAX)
                          .content.decode()).group(1)
        logs_before = ActivityLog.objects.filter(pc=self.pc, action='pc_lock').count()
        with patch('labs.network.lock_pc') as lock, patch('labs.network.unlock_pc') as unlock:
            r = self.client.post(reverse('pc_force_release', args=[self.pc.pk]), {'token': token}, **AJAX)
            lock.assert_not_called()
            unlock.assert_not_called()                          # no remote signal claimed or sent
        self.assertTrue(r.json()['success'])
        self.refresh(self.pc, self.keyboard, self.avr)
        self.assertEqual((self.pc.current_user, self.pc.current_session, self.pc.status), (None, None, 'online'))
        checkin = SessionCheckIn.objects.get(pc=self.pc)
        self.assertEqual(checkin.checked_out_at, last_active)    # attendance ends at last activity
        self.assertEqual(checkin.ended_by, self.admin)
        self.assertTrue(Session.objects.filter(pk=session.pk).exists())
        self.assertEqual(ActivityLog.objects.filter(pc=self.pc, action='pc_lock').count(), logs_before + 1)
        self.assertEqual(self.pc.condition, condition_before)    # restriction kept
        self.assertEqual((self.keyboard.status, self.avr.status), ('has_issue', 'under_maintenance'))
        self.assertTrue(Issue.objects.filter(asset=self.keyboard).exclude(status='resolved').exists())
        self.assertTrue(blockers(self.pc.pk))
        self.assertFalse(self.api()['PC 01']['stuck'])
        # duplicate / already released submission: graceful, no second log
        r = self.client.post(reverse('pc_force_release', args=[self.pc.pk]), {'token': token}, **AJAX)
        self.assertFalse(r.json()['success'])
        self.assertIn('no session to release', r.json()['error'])
        self.assertEqual(ActivityLog.objects.filter(pc=self.pc, action='pc_lock').count(), logs_before + 1)

    def test_outdated_confirmation_does_not_release_a_newer_session(self):
        """42, 45"""
        self.login(self.admin)
        self.occupy(self.pc, minutes_idle=10)
        token = re.search(r'name="token" value="([^"]+)"',
                          self.client.get(reverse('pc_force_release', args=[self.pc.pk]), **AJAX)
                          .content.decode()).group(1)
        # someone else logs in on the PC before the Admin confirms
        other = User.objects.create_user(email='sy-oth@x.test', password='pw-12345678', role='student',
                                         email_verified=True, id_number='STU-OTH')
        SessionCheckIn.objects.filter(pc=self.pc).update(checked_out_at=timezone.now())
        SessionCheckIn.objects.create(session=self.pc.current_session, id_number='STU-OTH', pc=self.pc,
                                      student=other, checkin_type='roster')
        PC.objects.filter(pk=self.pc.pk).update(current_user=other, last_active=timezone.now() - timedelta(minutes=10))
        r = self.client.post(reverse('pc_force_release', args=[self.pc.pk]), {'token': token}, **AJAX)
        self.assertFalse(r.json()['success'])
        self.assertIn('changed since this confirmation', r.json()['error'])
        self.refresh(self.pc)
        self.assertEqual(self.pc.current_user, other)

    def test_offline_pc_release_keeps_offline(self):
        """32, 50"""
        self.login(self.admin)
        PC.objects.filter(pk=self.pc2.pk).update(status='offline', current_guest_name='Guest',
                                                 last_active=timezone.now() - timedelta(hours=5))
        self.pc2.refresh_from_db()
        from labs.network import stuck_session_token
        r = self.client.post(reverse('pc_force_release', args=[self.pc2.pk]),
                             {'token': stuck_session_token(self.pc2)}, **AJAX)
        self.assertTrue(r.json()['success'])
        self.refresh(self.pc2)
        self.assertEqual((self.pc2.status, self.pc2.current_guest_name), ('offline', ''))

    def test_permissions(self):
        """67"""
        self.occupy(self.pc, minutes_idle=10)
        self.login(self.other_ic)
        self.assertEqual(self.client.post(reverse('pc_force_release', args=[self.pc.pk])).status_code, 403)
        self.login(self.instructor)
        self.assertEqual(self.client.post(reverse('pc_force_release', args=[self.pc.pk])).status_code, 403)
        self.refresh(self.pc)
        self.assertEqual(self.pc.current_user, self.student)

    def test_automatic_safety_net_uses_the_same_rule(self):
        """35, 78"""
        from labs.network import release_expired_pc_sessions
        self.occupy(self.pc, minutes_idle=2)
        self.assertEqual(release_expired_pc_sessions(), 0)
        self.occupy(self.pc, minutes_idle=10)
        self.assertEqual(release_expired_pc_sessions(), 1)
        self.refresh(self.pc)
        self.assertIsNone(self.pc.current_user)


# =========================================================================== F. Actions column
class ActionsColumnTests(World):
    def test_lock_removed_others_present(self):
        """53, 54, 55, 57, 58, 59"""
        self.login(self.admin)
        row = row_html(self.page(), 'PC 01')
        self.assertNotIn(reverse('pc_lock', args=[self.pc.pk]), row)
        self.assertIn(reverse('pc_linked_equipment', args=[self.pc.pk]), row)
        self.assertIn('title="View linked equipment', row)
        self.assertIn(reverse('pc_force_release', args=[self.pc.pk]), row)
        self.assertIn(reverse('pc_edit', args=[self.pc.pk]), row)
        self.assertIn('detail_pc=', row)
        self.assertIn('class="pc-actions"', row)
        # Lock stays available as a bulk action and for the background auto-lock
        self.assertIn("submitBulkPower('lock')", self.page())


# =========================================================================== G. Automatic return to service
class ReturnToServiceTests(World):
    def test_blocked_until_all_restrictions_clear_then_automatic(self):
        """60-66, 68"""
        self.login(self.admin)
        self.staff_report(pc=self.pc, title='Will not boot')              # workstation issue (blocking)
        self.staff_report(pc=self.pc, asset=self.keyboard, title='Keys stuck')
        self.maintain(self.mouse)
        self.refresh(self.pc)
        texts = ' '.join(t for _, t in blockers(self.pc.pk))
        self.assertIn('Will not boot', texts)
        self.assertIn('Keys stuck', texts)
        self.assertIn('maintenance', texts.lower())
        self.assertTrue(self.pc.condition)
        page = self.client.get(reverse('pc_linked_equipment', args=[self.pc.pk]), **AJAX)
        self.assertContains(page, 'Why PC 01 is not in service')
        # no manual Return to Service route exists to bypass this
        with self.assertRaises(NoReverseMatch):
            reverse('pc_return_service', args=[self.pc.pk])
        for title in ('Will not boot', 'Keys stuck'):
            self.resolve(Issue.objects.get(title=title))
        self.refresh(self.pc)
        self.assertTrue(self.pc.condition)                                  # mouse maintenance remains
        complete_maintenance(MaintenanceLog.objects.get(equipment=self.mouse), self.admin, timezone.localdate(),
                             'fixed', 'Cleaned sensor', resulting_condition='good')
        self.refresh(self.pc)
        self.assertEqual(blockers(self.pc.pk), [])
        self.assertEqual(self.pc.condition, '')                             # back in service automatically
        self.assertEqual(self.pc.status, 'online')                         # automatic status untouched

    def test_manual_has_issue_on_required_component_restricts_pc(self):
        """61 (manual Has issue)"""
        self.login(self.admin)
        self.client.post(reverse('inventory_status_update', args=[self.monitor.pk]), {'status': 'has_issue'})
        self.refresh(self.pc)
        self.assertIn('marked Has issue', ' '.join(t for _, t in blockers(self.pc.pk)))
        self.assertEqual(self.pc.condition, 'issue')
        self.client.post(reverse('inventory_status_update', args=[self.monitor.pk]), {'status': 'in_service'})
        self.refresh(self.pc, self.monitor)
        self.assertEqual((self.monitor.status, self.pc.condition), ('in_service', ''))

    def test_optional_equipment_has_issue_does_not_restrict_pc(self):
        self.login(self.admin)
        self.client.post(reverse('inventory_status_update', args=[self.avr.pk]), {'status': 'has_issue'})
        self.refresh(self.pc)
        self.assertEqual(self.pc.condition, '')
        self.assertTrue(self.api()['PC 01']['has_issue'])                   # still indicated
