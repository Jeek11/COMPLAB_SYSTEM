"""One ID number = one PC at a time, across all labs and every login path.

Covers the lock-screen login (reservation / shared codes), Override check-in,
the race between two PCs, and how a session ends when a PC loses power, its
agent goes quiet, or staff force-release it."""
import json
import threading
import time as time_mod
from datetime import time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connections
from django.contrib.messages import get_messages
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from labs.models import PC, Lab, PCActivityLog
from scheduling.models import Session, SessionCheckIn

User = get_user_model()
SECRET = 'test-agent-secret-1234567890'
CODE = 'GRP777'
ID = 'AB-2026-01'


def make_world(test):
    """Two labs, PC-01/03/07, a group booking open all day today (any ID can
    use its code), a student account with ID AB-2026-01, an Admin."""
    test.lab = Lab.objects.create(name='Lab 01', opening_time=time(0, 0), closing_time=time(23, 59, 59))
    test.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(0, 0), closing_time=time(23, 59, 59))
    test.pc01 = PC.objects.create(lab=test.lab, pc_id='PC-01', ip_address='192.0.2.1', status='online')
    test.pc03 = PC.objects.create(lab=test.lab, pc_id='PC-03', ip_address='192.0.2.3', status='online')
    test.pc07 = PC.objects.create(lab=test.lab, pc_id='PC-07', ip_address='192.0.2.7', status='online')
    test.admin = User.objects.create_user(email='one-admin@x.test', password='pw-12345678', role='admin',
                                          email_verified=True)
    test.instructor = User.objects.create_user(email='one-inst@x.test', password='pw-12345678', role='instructor',
                                               email_verified=True, id_number='INS-1', first_name='Ina',
                                               last_name='Structor')
    test.student = User.objects.create_user(email='one-stu@x.test', password='pw-12345678', role='student',
                                            email_verified=True, id_number=ID, first_name='Stu', last_name='Dent')
    test.other = User.objects.create_user(email='one-oth@x.test', password='pw-12345678', role='student',
                                          email_verified=True, id_number='CD-2026-02', first_name='Oth',
                                          last_name='Er')
    test.session = Session.objects.create(
        lab=test.lab, instructor=test.instructor, requester_type='group', requester_name='Ina Structor',
        requester_id_number='INS-1', reservation_code=CODE, subject='Group work',
        date=timezone.localdate(), start_time=time(0, 0), end_time=time(23, 59, 59), student_count=30)


def login(pc, id_number=ID, code=CODE):
    from labs.views import verify_reservation_and_check_in
    return verify_reservation_and_check_in(pc.ip_address, id_number, code, pc=pc)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   PC_AGENT_SHARED_SECRET=SECRET, PC_AGENT_PREVIOUS_SECRETS=[], CLOUD_SYNC_ROLE='edge')
@patch('labs.network.unlock_pc', return_value=(True, 'ok'))
class OneIdOnePcTests(TestCase):
    def setUp(self):
        make_world(self)

    # ---- lock-screen login ------------------------------------------------
    def test_second_pc_is_refused_and_stays_locked(self, _unlock):
        self.assertTrue(login(self.pc03)['ok'])
        before = (SessionCheckIn.objects.count(), PCActivityLog.objects.count())
        result = login(self.pc07)
        self.assertFalse(result['ok'])
        self.assertEqual(result['error'], (
            'This ID is already logged in on PC-03 (Lab 01). Please log out there first, or ask your '
            'Lab In-Charge for help if that session is stuck.'))
        self.pc07.refresh_from_db()
        self.assertEqual(self.pc07.status, 'online')
        self.assertIsNone(self.pc07.current_user)
        self.assertEqual((SessionCheckIn.objects.count(), PCActivityLog.objects.count()), before)
        self.assertTrue(ActivityLog.objects.filter(
            pc=self.pc07, details__startswith=f'Blocked second login for {ID} on PC-07 (already on PC-03)').exists())

    def test_case_and_space_variants_are_the_same_id(self, _unlock):
        self.assertTrue(login(self.pc03)['ok'])
        for variant in (ID.lower(), f'  {ID}  ', f' {ID.lower()}'):
            result = login(self.pc07, id_number=variant)
            self.assertFalse(result['ok'], variant)
            self.assertIn('already logged in on PC-03', result['error'])
        self.assertEqual(SessionCheckIn.objects.count(), 1)

    def test_same_pc_relogin_still_works(self, _unlock):
        self.assertTrue(login(self.pc03)['ok'])
        self.assertTrue(login(self.pc03)['ok'])                     # double click / refresh
        self.assertTrue(login(self.pc03, id_number=ID.lower())['ok'])
        self.assertEqual(SessionCheckIn.objects.count(), 1)

    def test_other_ids_and_other_pcs_are_not_affected(self, _unlock):
        self.assertTrue(login(self.pc03)['ok'])
        self.assertTrue(login(self.pc07, id_number='CD-2026-02')['ok'])

    def test_logging_out_frees_the_id(self, _unlock):
        self.assertTrue(login(self.pc03)['ok'])
        r = self.client.post(reverse('pc_agent_logout_api'), json.dumps(
            {'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': 'PC-03'}), content_type='application/json',
            REMOTE_ADDR='192.0.2.3')
        self.assertEqual(r.json()['ok'], True)
        self.assertIsNotNone(SessionCheckIn.objects.get(id_number=ID).checked_out_at)
        self.assertTrue(login(self.pc07)['ok'])
        self.assertIsNone(SessionCheckIn.objects.get(id_number=ID).checked_out_at)   # open again, on PC-07

    def test_previous_user_of_a_pc_is_not_blocked_by_the_next_user(self, _unlock):
        # AB logs in on PC-03 and leaves (agent logout); CD then uses PC-03.
        # AB must be free to log in on PC-07 (PC-03 is in use, but not by AB).
        self.assertTrue(login(self.pc03)['ok'])
        self.client.post(reverse('pc_agent_logout_api'), json.dumps(
            {'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': 'PC-03'}), content_type='application/json',
            REMOTE_ADDR='192.0.2.3')
        self.assertTrue(login(self.pc03, id_number='CD-2026-02')['ok'])
        self.assertTrue(login(self.pc07)['ok'])

    def test_group_member_does_not_lock_out_the_instructor(self, _unlock):
        # a group member with no account is shown under the instructor's
        # account on the PC; that must not count as the instructor's login
        self.assertTrue(login(self.pc03, id_number='NO-ACCOUNT-9')['ok'])
        self.assertTrue(login(self.pc07, id_number='INS-1')['ok'])

    # ---- Override check-in --------------------------------------------------
    def test_override_for_an_id_active_elsewhere_is_refused(self, _unlock):
        self.assertTrue(login(self.pc03)['ok'])
        self.client.force_login(self.admin)
        r = self.client.post(reverse('override_checkin'), {
            'pc': self.pc07.pk, 'student_id': self.student.pk, 'lab': self.lab.pk, 'duration_minutes': '60'})
        self.assertIn('Stu Dent is already logged in on PC-03 (Lab 01).',
                      ' '.join(str(m) for m in get_messages(r.wsgi_request)))
        self.pc07.refresh_from_db()
        self.assertEqual(self.pc07.status, 'online')
        self.assertEqual(SessionCheckIn.objects.filter(id_number__iexact=ID).count(), 1)
        self.assertTrue(ActivityLog.objects.filter(
            pc=self.pc07, details__startswith=f'Blocked second login for {ID} on PC-07 (already on PC-03)').exists())

    def test_override_on_an_occupied_pc_for_an_id_active_elsewhere_is_refused_before_the_warning(self, _unlock):
        self.assertTrue(login(self.pc03)['ok'])
        self.assertTrue(login(self.pc07, id_number='CD-2026-02')['ok'])
        self.client.force_login(self.admin)
        with patch('labs.network.send_override_warning', return_value=(True, 'ok')) as warn, \
                patch('labs.network.supports_timed_unlock', return_value=True):
            r = self.client.post(reverse('override_checkin'), {
                'pc': self.pc07.pk, 'student_id': self.student.pk, 'lab': self.lab.pk,
                'duration_minutes': '60', 'confirm_override': '1'})
        self.assertIn('already logged in on PC-03', ' '.join(str(m) for m in get_messages(r.wsgi_request)))
        warn.assert_not_called()
        self.pc07.refresh_from_db()
        self.assertEqual(self.pc07.status, 'in_use')                 # CD keeps PC-07

    def test_override_still_works_for_a_free_id(self, _unlock):
        self.client.force_login(self.admin)
        self.client.post(reverse('override_checkin'), {
            'pc': self.pc07.pk, 'student_id': self.student.pk, 'lab': self.lab.pk, 'duration_minutes': '60'})
        self.pc07.refresh_from_db()
        self.assertEqual((self.pc07.status, self.pc07.current_user), ('in_use', self.student))
        # ...and that override login now blocks the lock-screen login elsewhere
        result = login(self.pc03)
        self.assertFalse(result['ok'])
        self.assertIn('already logged in on PC-07', result['error'])

    def test_guest_manual_unlock_is_not_tied_to_an_id(self, _unlock):
        # guests have no ID number (each unlock gets its own GUEST-<pc>-<time>
        # record), so the rule does not apply to them
        self.assertTrue(login(self.pc03)['ok'])
        self.client.force_login(self.admin)
        self.client.post(reverse('manual_unlock'), {
            'pc': self.pc07.pk, 'guest_name': 'Visiting Guest', 'lab': self.lab.pk, 'duration_minutes': '60'})
        self.pc07.refresh_from_db()
        self.assertEqual((self.pc07.status, self.pc07.current_guest_name), ('in_use', 'Visiting Guest'))

    # ---- power cut / stale agent / force release ------------------------------
    def test_power_cut_closes_the_session_and_frees_the_id(self, _unlock):
        self.assertTrue(login(self.pc01)['ok'])
        # timeline: logged in 10 minutes ago, last agent activity 2 minutes ago
        logged_in = timezone.now() - timedelta(minutes=10)
        SessionCheckIn.objects.filter(id_number=ID).update(checked_in_at=logged_in)
        ActivityLog.objects.filter(pc=self.pc01, action='pc_unlock').update(created_at=logged_in)
        last = timezone.now() - timedelta(minutes=2)
        PC.objects.filter(pk=self.pc01.pk).update(last_active=last)
        from labs.network import refresh_pc_statuses
        with patch('labs.network.check_pc', side_effect=lambda pc: (pc, False)):     # power cord pulled
            refresh_pc_statuses(PC.objects.filter(pk=self.pc01.pk))
        self.pc01.refresh_from_db()
        self.assertEqual(self.pc01.status, 'offline')
        self.assertEqual((self.pc01.current_user, self.pc01.current_session, self.pc01.current_guest_name,
                          self.pc01.manual_access_expires_at, self.pc01.current_login_via_override),
                         (None, None, '', None, False))
        checkin = SessionCheckIn.objects.get(id_number=ID)
        self.assertEqual(checkin.checked_out_at, last)                            # logout = last known activity
        self.assertTrue(ActivityLog.objects.filter(
            pc=self.pc01, action='pc_lock',
            details__startswith='Session on PC-01 closed automatically (PC unreachable)').exists())
        # attendance shows that logout time, not an open session
        from accounts.attendance.services import _pc_logout_events, _recorded_logout
        events = _pc_logout_events(self.session, checkin.checked_in_at - timedelta(minutes=1), timezone.now())
        self.assertEqual(_recorded_logout(checkin.checked_in_at, self.pc01.pk, events, checkin), last)
        # the same ID can now log in on PC-07
        self.assertTrue(login(self.pc07)['ok'])
        # PC-01 powers on again and its agent reports: plain "Available", nobody on it,
        # nothing resumes (a ping reply alone would not be enough: labs.pc_monitor)
        from cloud_sync.models import AgentState
        AgentState.objects.update_or_create(pc=self.pc01, defaults={'last_heartbeat': timezone.now()})
        with patch('labs.network.check_pc', side_effect=lambda pc: (pc, True)):
            refresh_pc_statuses(PC.objects.filter(pk=self.pc01.pk))
        self.pc01.refresh_from_db()
        self.assertEqual((self.pc01.status, self.pc01.current_user), ('online', None))
        r = self.client.post(reverse('pc_agent_activity_api'), json.dumps(
            {'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': 'PC-01', 'window_title': 'Desktop'}),
            content_type='application/json', REMOTE_ADDR='192.0.2.1')
        self.assertEqual(r.json().get('skipped'), 'no active session for this PC')

    def test_quiet_agent_on_a_reachable_pc_is_released_after_the_heartbeat_window(self, _unlock):
        from django.conf import settings
        from labs.network import release_expired_pc_sessions
        minutes = settings.STALE_HEARTBEAT_MINUTES
        self.assertTrue(login(self.pc03)['ok'])
        PC.objects.filter(pk=self.pc03.pk).update(last_active=timezone.now() - timedelta(minutes=minutes - 1))
        self.assertEqual(release_expired_pc_sessions(), 0)                         # still within the window
        self.assertFalse(login(self.pc07)['ok'])
        last = timezone.now() - timedelta(minutes=minutes, seconds=10)
        PC.objects.filter(pk=self.pc03.pk).update(last_active=last)
        self.assertEqual(release_expired_pc_sessions(), 1)
        self.pc03.refresh_from_db()
        self.assertEqual((self.pc03.status, self.pc03.current_user), ('online', None))
        self.assertEqual(SessionCheckIn.objects.get(id_number=ID).checked_out_at, last)
        self.assertTrue(ActivityLog.objects.filter(
            pc=self.pc03, action='pc_lock', details__startswith='Session on PC-03 closed automatically').exists())
        self.assertTrue(login(self.pc07)['ok'])

    def test_agent_report_after_a_server_change_does_not_put_the_id_on_a_second_pc(self, _unlock):
        # cloud_sync: an agent that says "unlocked for AB" is normally adopted
        # by the server; not while AB is logged in on another PC
        from cloud_sync.agents import _reconcile_runtime
        self.assertTrue(login(self.pc03)['ok'])
        _reconcile_runtime(self.pc07, {'locked': False, 'user_id_number': ID}, timezone.now())
        self.pc07.refresh_from_db()
        self.assertEqual((self.pc07.status, self.pc07.current_user), ('online', None))
        self.assertTrue(ActivityLog.objects.filter(
            pc=self.pc07, details__startswith=f'Blocked second login for {ID} on PC-07 (already on PC-03)').exists())

    def test_force_release_frees_the_id_immediately(self, _unlock):
        self.assertTrue(login(self.pc03)['ok'])
        self.client.force_login(self.admin)
        # a normal, active session can't be force-released ...
        from labs.network import stuck_session_token
        self.pc03.refresh_from_db()
        r = self.client.post(reverse('pc_force_release', args=[self.pc03.pk]),
                             {'token': stuck_session_token(self.pc03)}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertFalse(r.json()['success'])
        # ... a confirmed stuck one (agent silent past STALE_HEARTBEAT_MINUTES) can
        PC.objects.filter(pk=self.pc03.pk).update(last_active=timezone.now() - timedelta(minutes=30))
        self.pc03.refresh_from_db()
        self.client.post(reverse('pc_force_release', args=[self.pc03.pk]), {'token': stuck_session_token(self.pc03)})
        self.pc03.refresh_from_db()
        self.assertEqual((self.pc03.status, self.pc03.current_user), ('online', None))
        checkin = SessionCheckIn.objects.get(id_number=ID)
        self.assertIsNotNone(checkin.checked_out_at)
        self.assertEqual(checkin.ended_by, self.admin)
        self.assertTrue(login(self.pc07)['ok'])


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   CLOUD_SYNC_ROLE='edge')
class SimultaneousLoginTests(TransactionTestCase):
    """Two PCs submit the same ID at the same moment: exactly one gets in."""

    def setUp(self):
        make_world(self)

    def test_two_simultaneous_attempts_exactly_one_succeeds(self):
        def slow_unlock(pc, duration_minutes=None):
            time_mod.sleep(0.6)            # the agent call takes a moment; widens the race window
            return True, 'ok'

        results, start = {}, threading.Barrier(2)

        def attempt(pc):
            try:
                start.wait()
                results[pc.pc_id] = login(pc)
            finally:
                connections.close_all()

        with patch('labs.network.unlock_pc', side_effect=slow_unlock):
            threads = [threading.Thread(target=attempt, args=(pc,)) for pc in (self.pc03, self.pc07)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(20)
        oks = [pc for pc, r in results.items() if r['ok']]
        self.assertEqual(len(results), 2)
        self.assertEqual(len(oks), 1, results)
        self.assertEqual(PC.objects.filter(status='in_use').count(), 1)
        self.assertEqual(SessionCheckIn.objects.filter(id_number__iexact=ID).count(), 1)
        loser = 'PC-07' if oks == ['PC-03'] else 'PC-03'
        self.assertIn('already logged in on', results[loser]['error'])
