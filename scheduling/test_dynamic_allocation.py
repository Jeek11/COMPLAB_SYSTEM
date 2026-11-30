"""Quantity-based reservations + PC allocation at check-in.

  * class rosters are never limited by PCs (30 students, 20 PCs is fine);
  * approval reserves a NUMBER of reservable PCs, never PC numbers;
  * check-in assigns a PC only if it is registered, serviceable, Online with
    a current agent heartbeat and free; partial availability never cancels a
    reservation or fabricates an assignment;
  * students without a PC stay in the roster and attendance;
  * concurrent approvals cannot exceed capacity (Lab row lock).

Run with: python manage.py test scheduling.test_dynamic_allocation --noinput
"""
import threading
from datetime import date, time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cloud_sync.models import AgentState
from issues.models import Issue
from labs.models import Lab, PC
from scheduling.allocation import allocation_plan
from scheduling.models import ClassRoster, RosterStudent, Session, SessionCheckIn, SessionRequest
from scheduling.utils import capacity_error, lab_pc_capacity

User = get_user_model()
TIMEOUT = 60
EDGE = dict(AGENT_HEARTBEAT_TIMEOUT_SECONDS=TIMEOUT, CLOUD_SYNC_ROLE='edge',
            EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)


def add_pc(lab, pc_id, kind='online', n=0):
    """kind: online | offline | disconnected | maintenance"""
    pc = PC.objects.create(lab=lab, pc_id=pc_id, ip_address=f'198.51.100.{n or 1}',
                           status='offline' if kind in ('offline', 'maintenance') else 'online',
                           condition='maintenance' if kind == 'maintenance' else '')
    if kind == 'online':
        AgentState.objects.create(pc=pc, last_heartbeat=timezone.now())
    elif kind == 'disconnected':
        AgentState.objects.create(pc=pc, last_heartbeat=timezone.now() - timedelta(seconds=TIMEOUT * 10))
    return pc


def reconnect(pc):
    PC.objects.filter(pk=pc.pk).update(status='online')
    AgentState.objects.update_or_create(pc=pc, defaults={'last_heartbeat': timezone.now()})
    pc.refresh_from_db()


def check_in(pc, id_number, code):
    from labs.views import verify_reservation_and_check_in
    return verify_reservation_and_check_in(pc.ip_address, id_number, code, pc=pc)


def all_day_lab(name):
    return Lab.objects.create(name=name, opening_time=time(0, 0), closing_time=time(23, 59, 59))


# --------------------------------------------------------------------------- A. class roster
@override_settings(**EDGE)
@patch('labs.network.unlock_pc', return_value=(True, 'ok'))
class ClassRosterIndependentOfPcsTests(TestCase):
    def setUp(self):
        self.lab = all_day_lab('Roster Lab')
        for n in range(1, 11):
            add_pc(self.lab, f'R-{n:02}', 'online', n)
        for n in range(11, 18):
            add_pc(self.lab, f'R-{n:02}', 'offline', n)
        add_pc(self.lab, 'R-18', 'disconnected', 18)
        add_pc(self.lab, 'R-19', 'maintenance', 19)
        add_pc(self.lab, 'R-20', 'maintenance', 20)          # 20 registered, 18 reservable
        self.admin = User.objects.create_user(email='ros-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.instructor = User.objects.create_user(email='ros-inst@x.test', password='pw-12345678',
                                                   role='instructor', email_verified=True, id_number='ROS-INST')
        self.students = [User.objects.create_user(
            email=f'ros-s{i}@x.test', password='pw-12345678', role='student', email_verified=True,
            id_number=f'ROS-{i:03}', first_name='Stu', last_name=f'{i:03}') for i in range(30)]
        today = timezone.localdate()
        self.roster = ClassRoster.objects.create(
            course_code='IT200', subject='Databases', section='A', lab=self.lab, instructor=self.instructor,
            schedule_days=ClassRoster.WEEKDAY_KEYS[today.weekday()],
            schedule_start_time=time(0, 0), schedule_end_time=time(23, 59, 59),
            schedule_valid_from=today, schedule_valid_until=today,
            status='active', approval_status='approved')
        self.client.force_login(self.admin)

    def enroll_all(self):
        with patch('scheduling.views.notify_service.notify_student_added_to_roster'):
            for s in self.students:
                self.client.post(reverse('roster_add_student', args=[self.roster.pk]), {'student_id': s.pk})

    def test_30_students_enroll_with_20_registered_pcs(self, _unlock):
        self.enroll_all()
        self.assertEqual(self.roster.students.count(), 30)

    def test_generated_session_keeps_full_headcount_and_pins_nothing(self, _unlock):
        self.enroll_all()
        created, skipped, capped = self.roster.generate_sessions()
        self.assertEqual((len(created), skipped), (1, []))
        session = created[0]
        self.assertEqual(session.student_count, 30)                 # never cut to the PC count
        self.assertFalse(session.pc_allocations.exists())
        self.assertEqual(len(capped), 1)                            # informational note only
        self.assertIn('30 students, 18 PCs: some students will need to share PCs.', capped[0][1])
        self.assertEqual(self.roster.students.count(), 30)          # nobody removed

    def test_students_without_a_pc_stay_in_attendance(self, _unlock):
        from accounts.attendance.services import _mark_candidates, _pc_detected_attendance
        self.enroll_all()
        session = self.roster.generate_sessions()[0][0]
        live = PC.objects.get(lab=self.lab, pc_id='R-01')
        self.assertTrue(check_in(live, 'ROS-000', session.reservation_code)['ok'])
        report = _pc_detected_attendance(session)
        self.assertEqual(report['expected_count'], 30)
        self.assertEqual(report['present_count'] + report['late_count'] + len(report['absent'] or []) + report['pending_count'], 30)
        self.assertEqual(len(report['present']) + len(report['late']), 1)
        self.assertEqual(len(_mark_candidates(session)), 30)       # all 30 can be marked manually


# --------------------------------------------------------------------------- C. approval by quantity
@override_settings(**EDGE)
@patch('scheduling.views.notify_service.notify_walkin_override_approved')
@patch('scheduling.views.notify_service.notify_reservation_approved')
class QuantityApprovalTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Quantity Lab')
        self.pcs = [add_pc(self.lab, 'Q-01', 'online', 1), add_pc(self.lab, 'Q-02', 'online', 2),
                    add_pc(self.lab, 'Q-03', 'offline', 3), add_pc(self.lab, 'Q-04', 'disconnected', 4)]
        self.admin = User.objects.create_user(email='q-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.inst = User.objects.create_user(email='q-inst@x.test', password='pw-12345678', role='instructor',
                                             email_verified=True, id_number='Q-INST')
        self.client.force_login(self.admin)
        self.day = date.today() + timedelta(days=7)

    def request(self, count, start=time(9), end=time(10), kind='walk_in'):
        return SessionRequest.objects.create(
            lab=self.lab, instructor=self.inst, requester_type=kind, requester_name='Req',
            requester_id_number='Q-INST', subject='Quantity', date=self.day, start_time=start,
            end_time=end, pcs_requested=count if kind in ('walk_in', 'override') else 0)

    def approve(self, req):
        self.client.post(reverse('approve_request', args=[req.pk]))
        req.refresh_from_db()
        return Session.objects.filter(reservation_code=req.reservation_code).first()

    def test_all_offline_pcs_still_reservable(self, *_):
        PC.objects.filter(lab=self.lab).update(status='offline')
        AgentState.objects.filter(pc__lab=self.lab).delete()
        session = self.approve(self.request(4))
        self.assertEqual(session.pcs_requested, 4)
        self.assertFalse(session.pc_allocations.exists())

    def test_overlapping_requests_share_quantity_and_never_overbook(self, *_):
        first = self.approve(self.request(3))
        second = self.approve(self.request(3, start=time(9, 30), end=time(11)))
        self.assertEqual((first.pcs_requested, second.pcs_requested), (3, 1))   # partial
        third = self.request(1, start=time(9, 45), end=time(10))
        self.client.post(reverse('approve_request', args=[third.pk]))
        third.refresh_from_db()
        self.assertEqual(third.status, 'pending')                            # rejected: no capacity
        self.assertEqual(lab_pc_capacity(self.lab, self.day, time(9, 30), time(10)), (4, 4, 0))

    def test_cancellation_frees_capacity_and_edit_revalidates(self, *_):
        first = self.approve(self.request(4))
        self.assertEqual(allocation_plan(self.lab, self.day, time(9), time(10), 'walk_in', 2)['granted'], 0)
        first.delete()                                                       # cancellation
        self.assertEqual(allocation_plan(self.lab, self.day, time(9), time(10), 'walk_in', 2)['granted'], 2)

    def test_maintenance_or_blocking_issue_after_approval_keeps_reservation(self, *_):
        session = self.approve(self.request(4))
        PC.objects.filter(pk=self.pcs[0].pk).update(condition='maintenance')
        Issue.objects.create(lab=self.lab, pc=self.pcs[1], title='No video', status='open', blocks_pc_use=True)
        session.refresh_from_db()
        self.assertEqual(session.pcs_requested, 4)                           # preserved
        self.assertEqual(lab_pc_capacity(self.lab, self.day, time(9), time(10)), (2, 2, 0))
        self.assertIn('No available PC', capacity_error('walk_in', self.lab, self.day, time(9), time(10), 1))

    def test_request_detail_shows_quantity_and_capacity(self, *_):
        req = self.request(2)
        detail = self.client.get(reverse('request_detail', args=[req.pk]))
        self.assertContains(detail, 'of 4 reservable PCs free')
        self.approve(req)
        detail = self.client.get(reverse('request_detail', args=[req.pk]))
        self.assertContains(detail, 'No PC numbers are assigned yet')


# --------------------------------------------------------------------------- D. allocation at check-in
@override_settings(**EDGE)
@patch('labs.network.unlock_pc', return_value=(True, 'ok'))
class CheckInAllocationTests(TestCase):
    def setUp(self):
        self.lab = all_day_lab('Check-in Allocation Lab')
        self.a = add_pc(self.lab, 'K-01', 'online', 1)
        self.b = add_pc(self.lab, 'K-02', 'online', 2)
        self.c = add_pc(self.lab, 'K-03', 'disconnected', 3)
        self.d = add_pc(self.lab, 'K-04', 'offline', 4)
        self.inst = User.objects.create_user(email='k-inst@x.test', password='pw-12345678', role='instructor',
                                             email_verified=True, id_number='K-INST')
        self.session = Session.objects.create(
            lab=self.lab, instructor=self.inst, requester_type='walk_in', requester_name='K',
            requester_id_number='K-INST', reservation_code='KQTY01', subject='Walk-in',
            date=timezone.localdate(), start_time=time(0, 0), end_time=time(23, 59, 59), pcs_requested=3)

    def test_any_live_serviceable_pc_is_assigned_at_check_in(self, _unlock):
        # Pre-quantity pinned rows (history) no longer restrict which PC is used.
        from scheduling.models import SessionPCAllocation
        SessionPCAllocation.objects.create(session=self.session, pc=self.d)
        self.assertTrue(check_in(self.a, 'ID-1', 'KQTY01')['ok'])
        self.assertEqual(SessionCheckIn.objects.get(id_number='ID-1').pc, self.a)

    def test_fewer_online_pcs_than_reserved_is_partial_not_cancelled(self, _unlock):
        self.assertTrue(check_in(self.a, 'ID-1', 'KQTY01')['ok'])
        self.assertTrue(check_in(self.b, 'ID-2', 'KQTY01')['ok'])
        refused = check_in(self.c, 'ID-3', 'KQTY01')                     # agent disconnected
        self.assertFalse(refused['ok'])
        self.assertIn('not connected', refused['error'])
        self.assertFalse(check_in(self.d, 'ID-3', 'KQTY01')['ok'])       # offline
        self.session.refresh_from_db()
        self.assertEqual(self.session.pcs_requested, 3)                  # reservation kept
        self.assertEqual(SessionCheckIn.objects.filter(session=self.session).count(), 2)   # no fake rows
        self.c.refresh_from_db()
        self.assertEqual((self.c.status, self.c.condition), ('online', ''))  # not marked "Has issue"

    def test_reconnected_agent_makes_pc_assignable_again_up_to_the_cap(self, _unlock):
        self.assertTrue(check_in(self.a, 'ID-1', 'KQTY01')['ok'])
        self.assertTrue(check_in(self.b, 'ID-2', 'KQTY01')['ok'])
        reconnect(self.c)
        self.assertTrue(check_in(self.c, 'ID-3', 'KQTY01')['ok'])
        reconnect(self.d)
        over = check_in(self.d, 'ID-4', 'KQTY01')
        self.assertFalse(over['ok'])
        self.assertIn('check-in limit (3 PCs)', over['error'])

    def test_maintenance_or_blocking_issue_pc_is_never_assigned(self, _unlock):
        PC.objects.filter(pk=self.a.pk).update(condition='maintenance')
        Issue.objects.create(lab=self.lab, pc=self.b, title='Broken', status='open', blocks_pc_use=True)
        self.a.refresh_from_db()
        self.assertFalse(check_in(self.a, 'ID-1', 'KQTY01')['ok'])
        self.assertFalse(check_in(self.b, 'ID-1', 'KQTY01')['ok'])
        self.assertFalse(SessionCheckIn.objects.exists())

    def test_disconnect_during_session_keeps_history_and_capacity(self, _unlock):
        self.assertTrue(check_in(self.a, 'ID-1', 'KQTY01')['ok'])
        AgentState.objects.filter(pc=self.a).update(last_heartbeat=timezone.now() - timedelta(seconds=TIMEOUT * 10))
        self.assertTrue(SessionCheckIn.objects.filter(session=self.session, pc=self.a).exists())
        self.assertEqual(lab_pc_capacity(self.lab, timezone.localdate(), time(0), time(23, 59))[0], 4)

    @override_settings(CLOUD_SYNC_ROLE='cloud')
    def test_cloud_copy_does_not_refuse_on_mirrored_connection_status(self, _unlock):
        self.assertTrue(check_in(self.c, 'ID-1', 'KQTY01')['ok'])


# --------------------------------------------------------------------------- C. concurrency
@override_settings(**EDGE)
class ConcurrentApprovalTests(TransactionTestCase):
    """Two staff approve overlapping requests at the same moment. The Lab row
    lock (select_for_update) serializes them on MariaDB, so the total granted
    never exceeds the reservable PCs."""

    def test_simultaneous_approvals_cannot_exceed_capacity(self):
        lab = Lab.objects.create(name='Race Lab')
        for n in range(1, 6):
            add_pc(lab, f'X-{n}', 'offline', n)
        inst = User.objects.create_user(email='race-inst@x.test', password='pw-12345678', role='instructor',
                                        email_verified=True, id_number='RACE')
        admins = [User.objects.create_user(email=f'race-admin{i}@x.test', password='pw-12345678', role='admin',
                                           email_verified=True) for i in range(2)]
        day = date.today() + timedelta(days=7)
        reqs = [SessionRequest.objects.create(
            lab=lab, instructor=inst, requester_type='walk_in', requester_name='Race', requester_id_number='RACE',
            subject=f'Race {i}', date=day, start_time=time(9), end_time=time(10), pcs_requested=4)
            for i in range(2)]
        barrier = threading.Barrier(2)
        errors = []

        def approve(admin, req):
            try:
                client = Client()
                client.force_login(admin)
                barrier.wait(timeout=10)
                client.post(reverse('approve_request', args=[req.pk]))
            except Exception as exc:          # surfaced below
                errors.append(exc)
            finally:
                connections.close_all()

        with patch('scheduling.views.notify_service.notify_reservation_approved'), \
                patch('scheduling.views.notify_service.notify_walkin_override_approved'):
            threads = [threading.Thread(target=approve, args=(admins[i], reqs[i])) for i in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        self.assertEqual(errors, [])
        granted = sorted(Session.objects.filter(lab=lab).values_list('pcs_requested', flat=True))
        self.assertEqual(granted, [1, 4])                 # 5 reservable PCs, never 8
        self.assertFalse(any(s.pc_allocations.exists() for s in Session.objects.filter(lab=lab)))
