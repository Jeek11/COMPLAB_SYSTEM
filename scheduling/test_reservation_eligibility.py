"""Reservation eligibility is separate from check-in assignment.

Reservable  = registered + serviceable (no maintenance, no blocking issue,
              not retired / decommissioned / explicitly unusable). The
              connection status (Online, Offline, Agent Disconnected) never
              changes it.
Check-in    = serviceable + Online with a current agent heartbeat + not in use.

Run with: python manage.py test scheduling.test_reservation_eligibility --noinput
"""
from datetime import date, time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cloud_sync.models import AgentState
from issues.models import Issue
from labs.models import InventoryItem, Lab, PC
from labs.pc_state import checkin_ready, connection_block_reason, reservable
from scheduling.allocation import allocation_plan, eligible_pc_ids
from scheduling.models import Session, SessionRequest
from scheduling.utils import cap_student_count, capacity_error, lab_pc_capacity

TIMEOUT = 60


def fresh():
    return timezone.now()


def expired():
    return timezone.now() - timedelta(seconds=TIMEOUT * 10)


def make_pc(lab, pc_id, kind):
    """kind: online | offline | disconnected | in_use | maintenance | issue_flag | blocking_issue"""
    status = {'online': 'online', 'in_use': 'in_use', 'disconnected': 'online'}.get(kind, 'offline')
    condition = {'maintenance': 'maintenance', 'issue_flag': 'issue'}.get(kind, '')
    pc = PC.objects.create(lab=lab, pc_id=pc_id, status=status, condition=condition)
    if kind in ('online', 'in_use'):
        AgentState.objects.create(pc=pc, last_heartbeat=fresh())
    elif kind == 'disconnected':
        # Stored status still says Online, but the agent's heartbeat expired:
        # labs.pc_monitor shows it Offline ("Agent Disconnected").
        AgentState.objects.create(pc=pc, last_heartbeat=expired())
    elif kind == 'blocking_issue':
        Issue.objects.create(lab=lab, pc=pc, title='Dead PSU', status='open', blocks_pc_use=True)
    return pc


@override_settings(AGENT_HEARTBEAT_TIMEOUT_SECONDS=TIMEOUT, CLOUD_SYNC_ROLE='edge')
class ReservationEligibilityTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Eligibility Lab')
        self.date = date.today() + timedelta(days=7)

    def ids(self):
        return set(eligible_pc_ids(self.lab))

    # 1-3: connection status never affects eligibility -------------------
    def test_online_working_pc_is_reservable(self):
        pc = make_pc(self.lab, 'E-01', 'online')
        self.assertIn(pc.pk, self.ids())

    def test_offline_working_pc_is_reservable(self):
        never_reported = make_pc(self.lab, 'E-01', 'offline')
        stale_offline = make_pc(self.lab, 'E-02', 'offline')
        AgentState.objects.create(pc=stale_offline, last_heartbeat=expired())
        self.assertEqual(self.ids(), {never_reported.pk, stale_offline.pk})

    def test_agent_disconnected_working_pc_is_reservable(self):
        pc = make_pc(self.lab, 'E-01', 'disconnected')
        self.assertIsNotNone(connection_block_reason(pc))          # really disconnected
        self.assertIn(pc.pk, self.ids())
        self.assertEqual(lab_pc_capacity(self.lab, self.date, time(9), time(10)), (1, 0, 1))

    def test_offline_pc_is_not_classified_as_having_an_issue(self):
        pc = make_pc(self.lab, 'E-01', 'disconnected')
        pc.refresh_from_db()
        self.assertEqual(pc.condition, '')
        self.assertFalse(Issue.objects.filter(pc=pc).exists())

    # 4-6: exclusions ----------------------------------------------------
    def test_under_maintenance_is_excluded_even_when_online(self):
        pc = make_pc(self.lab, 'E-01', 'maintenance')
        pc.status = 'online'
        pc.save(update_fields=['status'])
        AgentState.objects.create(pc=pc, last_heartbeat=fresh())
        self.assertNotIn(pc.pk, self.ids())

    def test_blocking_issue_is_excluded_but_non_blocking_issue_is_not(self):
        blocked = make_pc(self.lab, 'E-01', 'blocking_issue')
        flagged = make_pc(self.lab, 'E-02', 'issue_flag')          # explicitly unusable, no record
        minor = make_pc(self.lab, 'E-03', 'offline')
        Issue.objects.create(lab=self.lab, pc=minor, title='Sticky key', status='open', blocks_pc_use=False)
        self.assertEqual(self.ids(), {minor.pk})
        self.assertNotIn(blocked.pk, self.ids())
        self.assertNotIn(flagged.pk, self.ids())

    def test_retired_or_decommissioned_pc_is_excluded(self):
        for n, unit_status in enumerate(('retired', 'disposed', 'for_disposal', 'missing'), start=1):
            pc = make_pc(self.lab, f'E-{n:02}', 'offline')
            unit = InventoryItem.objects.create(
                lab=self.lab, name=f'Unit {n}', category='System Unit', asset_type='system_unit',
                asset_tag=f'SU-EL-{n}', quantity=1, condition='good', assigned_pc=pc)
            InventoryItem.objects.filter(pk=unit.pk).update(status=unit_status)
            self.assertNotIn(pc.pk, self.ids(), unit_status)
        self.assertEqual(self.ids(), set())

    def test_unregistered_pcs_are_not_counted(self):
        mine = make_pc(self.lab, 'E-01', 'offline')
        other_lab = Lab.objects.create(name='Other Lab')
        make_pc(other_lab, 'X-01', 'online')
        # An agent with no PC row cannot exist (AgentState needs a PC), so the
        # only PCs that can ever count are registered rows of THIS lab.
        self.assertEqual(self.ids(), {mine.pk})

    # The business example -------------------------------------------------
    def test_example_20_registered_17_reservable(self):
        kinds = (['online'] * 10 + ['offline'] * 4 + ['disconnected'] * 3
                 + ['maintenance'] * 2 + ['blocking_issue'])
        for n, kind in enumerate(kinds, start=1):
            make_pc(self.lab, f'L-{n:02}', kind)
        self.assertEqual(PC.objects.filter(lab=self.lab).count(), 20)
        self.assertEqual(len(eligible_pc_ids(self.lab)), 17)
        self.assertEqual(reservable(PC.objects.filter(lab=self.lab)).count(), 17)
        self.assertEqual(lab_pc_capacity(self.lab, self.date, time(9), time(10)), (17, 0, 17))
        self.assertEqual(cap_student_count(self.lab, 30, 'group')[0], 30)      # never cut: students share PCs
        self.assertEqual(cap_student_count(self.lab, 30, 'instructor')[0], 30)  # class headcount never cut
        self.assertIsNone(capacity_error('walk_in', self.lab, self.date, time(9), time(10), 17))
        full = allocation_plan(self.lab, self.date, time(9), time(10), 'walk_in', 17)
        self.assertEqual(full['granted'], 17)
        partial = allocation_plan(self.lab, self.date, time(9), time(10), 'walk_in', 18)
        self.assertEqual(partial['granted'], 17)                  # existing partial-allocation rule
        whole_room = allocation_plan(self.lab, self.date, time(9), time(10), 'instructor')
        self.assertEqual(whole_room['granted'], 17)

    # 8: overlapping approved reservations ---------------------------------
    def test_capacity_accounts_for_overlapping_approved_reservations(self):
        for n in range(1, 6):
            make_pc(self.lab, f'O-{n:02}', 'online')
        for n in range(6, 11):
            make_pc(self.lab, f'O-{n:02}', 'disconnected')
        first = Session.objects.create(
            lab=self.lab, subject='First', date=self.date, start_time=time(9), end_time=time(11),
            requester_type='walk_in', pcs_requested=6)
        # Overlapping slot: 10 reservable - 6 taken = 4 left.
        self.assertEqual(lab_pc_capacity(self.lab, self.date, time(10), time(12)), (10, 6, 4))
        plan = allocation_plan(self.lab, self.date, time(10), time(12), 'walk_in', 8)
        self.assertEqual(plan['granted'], 4)
        # Several overlapping walk-ins share the slot up to the reservable total.
        Session.objects.create(lab=self.lab, subject='Second', date=self.date, start_time=time(10),
                               end_time=time(12), requester_type='override', pcs_requested=4)
        self.assertEqual(lab_pc_capacity(self.lab, self.date, time(10), time(11)), (10, 10, 0))
        self.assertIn('No available PC', capacity_error('walk_in', self.lab, self.date, time(10), time(11), 1))
        # Back-to-back slot does not overlap: full capacity again.
        self.assertEqual(lab_pc_capacity(self.lab, self.date, time(12), time(13)), (10, 0, 10))
        # Exclusive (class) booking in the slot leaves nothing for a walk-in.
        Session.objects.create(lab=self.lab, subject='Class', date=self.date, start_time=time(13),
                               end_time=time(14), requester_type='instructor')
        self.assertIn('No available PC', capacity_error('walk_in', self.lab, self.date, time(13), time(14), 1))

    # 9: an agent disconnecting does not reduce capacity ----------------------
    def test_agent_disconnect_does_not_reduce_capacity(self):
        pcs = [make_pc(self.lab, f'D-{n:02}', 'online') for n in range(1, 5)]
        before = lab_pc_capacity(self.lab, self.date, time(9), time(10))
        # Heartbeats expire, then the background checker stores Offline too.
        AgentState.objects.filter(pc__in=pcs[:3]).update(last_heartbeat=expired())
        self.assertEqual(lab_pc_capacity(self.lab, self.date, time(9), time(10)), before)
        PC.objects.filter(pk__in=[p.pk for p in pcs[:3]]).update(status='offline')
        self.assertEqual(lab_pc_capacity(self.lab, self.date, time(9), time(10)), before)
        self.assertEqual(before, (4, 0, 4))


@override_settings(AGENT_HEARTBEAT_TIMEOUT_SECONDS=TIMEOUT, CLOUD_SYNC_ROLE='edge')
class ApprovalWithDisconnectedAgentsTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Approval Eligibility Lab')
        for n in range(1, 3):
            make_pc(self.lab, f'A-{n:02}', 'online')
        for n in range(3, 6):
            make_pc(self.lab, f'A-{n:02}', 'disconnected')
        make_pc(self.lab, 'A-06', 'maintenance')
        User = get_user_model()
        self.admin = User.objects.create_user(email='qa-elig-admin@example.invalid', password='x',
                                              role='admin', email_verified=True)
        self.instructor = User.objects.create_user(email='qa-elig-teacher@example.invalid', password='x',
                                                   role='instructor', email_verified=True, id_number='ELIG-001')
        self.client.force_login(self.admin)
        self.date = date.today() + timedelta(days=7)

    @patch('scheduling.views.notify_service.notify_reservation_approved')
    def test_approval_grants_disconnected_pcs_without_partial_cut(self, _notify):
        req = SessionRequest.objects.create(
            lab=self.lab, instructor=self.instructor, requester_type='walk_in', requester_name='Tester',
            requester_id_number='ELIG-001', subject='QA', date=self.date,
            start_time=time(9), end_time=time(10), pcs_requested=5)
        self.client.post(reverse('approve_request', args=[req.pk]))
        req.refresh_from_db()
        self.assertEqual(req.status, 'approved')
        session = Session.objects.get(reservation_code=req.reservation_code)
        self.assertEqual(session.pcs_requested, 5)                 # 2 online + 3 disconnected
        maintenance = PC.objects.get(lab=self.lab, pc_id='A-06')
        self.assertFalse(session.pc_allocations.filter(pc=maintenance).exists())


# 7: check-in assignment still needs a live, serviceable, free PC ----------------
@override_settings(AGENT_HEARTBEAT_TIMEOUT_SECONDS=TIMEOUT, CLOUD_SYNC_ROLE='edge')
class CheckInRequiresLiveAgentTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Check-in Lab')
        self.live = make_pc(self.lab, 'C-01', 'online')
        self.disconnected = make_pc(self.lab, 'C-02', 'disconnected')
        self.offline = make_pc(self.lab, 'C-03', 'offline')
        self.busy = make_pc(self.lab, 'C-04', 'in_use')
        self.maintenance = make_pc(self.lab, 'C-05', 'maintenance')
        PC.objects.filter(pk=self.maintenance.pk).update(status='online')
        AgentState.objects.create(pc=self.maintenance, last_heartbeat=fresh())
        self.blocked = make_pc(self.lab, 'C-06', 'blocking_issue')
        PC.objects.filter(pk=self.blocked.pk).update(status='online')
        AgentState.objects.create(pc=self.blocked, last_heartbeat=fresh())
        User = get_user_model()
        self.admin = User.objects.create_user(email='qa-ci-admin@example.invalid', password='x',
                                              role='admin', email_verified=True)
        self.student = User.objects.create_user(email='qa-ci-student@example.invalid', password='x',
                                                role='student', id_number='CI-STU-1', email_verified=True)
        self.client.force_login(self.admin)

    def test_checkin_ready_is_only_live_serviceable_free_pcs(self):
        ready = set(checkin_ready(PC.objects.filter(lab=self.lab)).values_list('pk', flat=True))
        self.assertEqual(ready, {self.live.pk})
        # ...while all six minus maintenance / blocking issue stay reservable.
        self.assertEqual(set(eligible_pc_ids(self.lab)),
                         {self.live.pk, self.disconnected.pk, self.offline.pk, self.busy.pk})

    def test_pickers_offer_only_live_pcs(self):
        for view in ('override_checkin', 'manual_unlock'):
            response = self.client.get(reverse(view) + f'?lab={self.lab.pk}')
            self.assertEqual(response.status_code, 200)
            offered = {pc.pk for pc in response.context['available_pcs']}
            self.assertEqual(offered, {self.live.pk}, view)
        busy = self.client.get(reverse('override_checkin') + f'?lab={self.lab.pk}').context['busy_pcs']
        self.assertEqual({pc.pk for pc in busy}, {self.busy.pk})

    @patch('labs.network.unlock_pc', return_value=(True, 'sent'))
    def test_override_refuses_agent_disconnected_pc(self, unlock):
        self.client.post(reverse('override_checkin'), {
            'lab': self.lab.pk, 'pc': self.disconnected.pk, 'student_id': self.student.pk,
            'confirm_override': 1, 'duration_minutes': '30'})
        unlock.assert_not_called()
        self.disconnected.refresh_from_db()
        self.assertIsNone(self.disconnected.current_user)
        self.assertEqual(self.disconnected.condition, '')          # still serviceable, not "Has issue"

    @patch('labs.network.unlock_pc', return_value=(True, 'sent'))
    def test_manual_unlock_refuses_agent_disconnected_pc(self, unlock):
        self.client.post(reverse('manual_unlock'), {
            'lab': self.lab.pk, 'pc': self.disconnected.pk, 'guest_name': 'Guest Person',
            'duration_minutes': '60'})
        unlock.assert_not_called()
        self.disconnected.refresh_from_db()
        self.assertEqual(self.disconnected.current_guest_name, '')

    @patch('labs.network.unlock_pc', return_value=(True, 'sent'))
    def test_live_pc_can_still_be_assigned(self, unlock):
        self.client.post(reverse('manual_unlock'), {
            'lab': self.lab.pk, 'pc': self.live.pk, 'guest_name': 'Guest Person', 'duration_minutes': '60'})
        unlock.assert_called_once()
        self.live.refresh_from_db()
        self.assertEqual(self.live.status, 'in_use')
