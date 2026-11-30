"""Run with: python manage.py test scheduling.test_offline_reservations

Requires a disposable test database. Do not run against production database.
"""
from datetime import date, time, timedelta

from django.test import TestCase

from issues.models import Issue
from labs.models import Lab, PC
from scheduling.allocation import allocation_plan, eligible_pc_ids
from scheduling.models import Session
from scheduling.utils import capacity_error, cap_student_count, lab_pc_capacity


class OfflineAllocationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Test Lab')
        cls.date = date.today() + timedelta(days=7)
        # Phase 4: 'maintenance' / 'issue' are the manual PC Condition (the
        # automatic status of those two is offline).
        cls.pcs = [
            PC.objects.create(lab=cls.lab, pc_id=f'QA-{i:02}',
                              status='offline' if status in ('maintenance', 'issue') else status,
                              condition=status if status in ('maintenance', 'issue') else '')
            for i, status in enumerate([
                'online', 'offline', 'in_use', 'offline',
                'offline', 'offline', 'offline', 'maintenance', 'issue',
            ], start=1)
        ]

    def plan(self, start=time(9, 0), end=time(10, 0), kind='walk_in', requested=8):
        return allocation_plan(self.lab, self.date, start, end, kind, requested)

    def make_session(self, start=time(9, 0), end=time(10, 0), **kwargs):
        return Session.objects.create(
            lab=self.lab, subject='Test', date=self.date,
            start_time=start, end_time=end, requester_type='walk_in',
            pcs_requested=1, **kwargs,
        )

    def test_offline_and_in_use_pcs_are_eligible_future_reservations(self):
        plan = self.plan()
        self.assertEqual(plan['total'], 7)
        self.assertEqual(plan['granted'], 7)
        eligible = eligible_pc_ids(self.lab)
        self.assertIn(self.pcs[1].pk, eligible)
        self.assertIn(self.pcs[2].pk, eligible)
        self.assertNotIn(self.pcs[7].pk, eligible)
        self.assertNotIn(self.pcs[8].pk, eligible)

    def test_open_issue_excludes_pc_even_when_status_offline(self):
        # Phase 4: only an open issue that BLOCKS use takes the PC out of use.
        Issue.objects.create(
            lab=self.lab, pc=self.pcs[1],
            title='Broken monitor', status='open', blocks_pc_use=True,
        )
        self.assertEqual(self.plan()['total'], 6)
        self.assertNotIn(self.pcs[1].pk, eligible_pc_ids(self.lab))

    def test_open_non_blocking_issue_keeps_pc_eligible(self):
        Issue.objects.create(lab=self.lab, pc=self.pcs[1], title='Sticky key', status='open', blocks_pc_use=False)
        self.assertEqual(self.plan()['total'], 7)
        self.assertIn(self.pcs[1].pk, eligible_pc_ids(self.lab))

    def test_resolved_issue_does_not_block_eligible_pc(self):
        Issue.objects.create(
            lab=self.lab, pc=self.pcs[1],
            title='Resolved fault', status='resolved',
        )
        self.assertIn(self.pcs[1].pk, eligible_pc_ids(self.lab))

    def test_reserved_quantity_prevents_double_booking(self):
        first = self.make_session()
        first.pcs_requested = 3
        first.save(update_fields=['pcs_requested'])
        next_plan = self.plan(requested=5)
        self.assertEqual(next_plan['reserved'], 3)
        self.assertEqual(next_plan['available'], 4)
        self.assertEqual(next_plan['granted'], 4)
        self.assertFalse(first.pc_allocations.exists())        # quantity only, no pinned PCs
        self.assertIsNone(capacity_error('walk_in', self.lab, self.date, time(9), time(10), 5))

    def test_full_slot_says_no_available_pc(self):
        full = self.make_session()
        full.pcs_requested = 7
        full.save(update_fields=['pcs_requested'])
        self.assertEqual(self.plan()['granted'], 0)
        self.assertIn('No available PC', capacity_error(
            'walk_in', self.lab, self.date, time(9), time(10), 1,
        ))

    def test_legacy_capacity_reservation_without_allocation_counts(self):
        existing = self.make_session()
        existing.pcs_requested = 3
        existing.save(update_fields=['pcs_requested'])
        self.assertEqual(lab_pc_capacity(self.lab, self.date, time(9), time(10)), (7, 3, 4))
        self.assertEqual(self.plan(requested=8)['granted'], 4)

    def test_exclusive_existing_session_occupies_room(self):
        existing = self.make_session()
        existing.requester_type = 'instructor'
        existing.save(update_fields=['requester_type'])
        self.assertEqual(self.plan(requested=8)['available'], 0)

    def test_adjacent_slot_can_reuse_same_pc(self):
        self.make_session()
        self.assertEqual(self.plan()['available'], 6)
        self.assertEqual(self.plan(start=time(10), end=time(11))['available'], 7)

    def test_group_count_is_kept_and_note_counts_reservable_pcs(self):
        # Reservations are never limited by PCs (students share PCs): a Group
        # keeps its headcount; the note counts the 7 reservable PCs (offline
        # count, maintenance/issue do not).
        self.assertEqual(cap_student_count(self.lab, 9, 'group'),
                         (9, '9 students, 7 PCs: some students will need to share PCs.'))

    def test_class_headcount_is_never_cut_to_pc_count(self):
        count, note = cap_student_count(self.lab, 9, 'instructor')
        self.assertEqual(count, 9)
        self.assertIn('some students will need to share PCs', note)


from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.urls import reverse
from scheduling.models import SessionRequest


class ReservationApprovalFlowTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Approval QA')
        self.pcs = [
            PC.objects.create(lab=self.lab, pc_id=f'AP-{i:02}', status='offline')
            for i in range(1, 8)
        ]
        self.admin = get_user_model().objects.create_user(
            email='qa-admin@example.invalid', password='localtest', role='admin',
            email_verified=True,
        )
        self.instructor = get_user_model().objects.create_user(
            email='qa-teacher@example.invalid', password='localtest', role='instructor',
            email_verified=True, id_number='TEACH-001',
        )
        self.client.force_login(self.admin)
        self.date = date.today() + timedelta(days=7)

    def make_request(self, count):
        return SessionRequest.objects.create(
            lab=self.lab, instructor=self.instructor,
            requester_type='walk_in', requester_name='Tester',
            requester_id_number='TEACH-001', subject='Reservation QA',
            date=self.date, start_time=time(9), end_time=time(10),
            pcs_requested=count,
        )

    @patch('scheduling.views.notify_service.notify_reservation_approved')
    @patch('scheduling.views.notify_service.notify_walkin_override_approved')
    def test_partial_approval_saves_actual_pcs_and_original_request(self, _walkin, _approved):
        req = self.make_request(8)
        response = self.client.post(reverse('approve_request', args=[req.pk]))
        self.assertEqual(response.status_code, 302)
        req.refresh_from_db()
        self.assertEqual(req.status, 'approved')
        self.assertEqual(req.pcs_requested, 8)
        session = Session.objects.get(reservation_code=req.reservation_code)
        self.assertEqual(session.pcs_requested, 7)
        self.assertEqual(session.pcs_originally_requested, 8)
        self.assertFalse(session.pc_allocations.exists())      # no PC numbers pinned at approval
        self.assertTrue(_approved.called)
        self.assertIn('8 PC(s) requested', _approved.call_args.kwargs['allocation_note'])
        detail = self.client.get(reverse('request_detail', args=[req.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, '<strong>7</strong> granted PC(s)', html=False)
        self.assertContains(detail, 'No PC numbers are assigned yet')
        self.assertNotContains(detail, 'AP-01')

    @patch('scheduling.views.notify_service.notify_reservation_approved')
    @patch('scheduling.views.notify_service.notify_walkin_override_approved')
    def test_double_approval_does_not_duplicate_session(self, _walkin, _approved):
        req = self.make_request(3)
        url = reverse('approve_request', args=[req.pk])
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertEqual(Session.objects.filter(lab=self.lab).count(), 1)
        self.assertEqual(Session.objects.get().pcs_requested, 3)

    @patch('scheduling.views.notify_service.notify_reservation_approved')
    @patch('scheduling.views.notify_service.notify_walkin_override_approved')
    def test_second_approval_only_uses_remaining_registered_pcs(self, _walkin, _approved):
        first = self.make_request(3)
        second = self.make_request(8)
        self.client.post(reverse('approve_request', args=[first.pk]))
        self.client.post(reverse('approve_request', args=[second.pk]))
        sessions = list(Session.objects.order_by('pk'))
        self.assertEqual([s.pcs_requested for s in sessions], [3, 4])
        # Together they never exceed the 7 reservable PCs.
        self.assertLessEqual(sum(s.pcs_requested for s in sessions), 7)
        self.assertFalse(any(s.pc_allocations.exists() for s in sessions))

    def test_instructor_cannot_approve_requests(self):
        req = self.make_request(2)
        self.client.force_login(self.instructor)
        self.assertEqual(self.client.post(reverse('approve_request', args=[req.pk])).status_code, 403)
        self.assertEqual(Session.objects.count(), 0)


from scheduling.models import ClassRoster


class ClassRosterOfflineTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Roster QA', opening_time=time(7), closing_time=time(21))
        PC.objects.create(lab=self.lab, pc_id='RO-1', status='offline')
        PC.objects.create(lab=self.lab, pc_id='RO-2', status='offline')
        PC.objects.create(lab=self.lab, pc_id='RO-3', condition='maintenance')
        self.day = date.today() + timedelta(days=7)
        self.roster = ClassRoster.objects.create(
            lab=self.lab, subject='Test Offline Classroom', course_code='QA101',
            status='active', approval_status='approved',
            schedule_days=ClassRoster.WEEKDAY_KEYS[self.day.weekday()],
            schedule_start_time=time(9), schedule_end_time=time(10),
            schedule_valid_from=self.day, schedule_valid_until=self.day,
        )

    def test_auto_roster_counts_offline_pcs_and_not_maintenance_pc(self):
        created, skipped, capped = self.roster.generate_sessions()
        self.assertEqual((len(created), len(skipped)), (1, 0))
        self.assertFalse(created[0].pc_allocations.exists())   # PCs are picked at check-in
        plan = allocation_plan(self.lab, self.day, time(9), time(10), 'instructor',
                               exclude_session_pk=created[0].pk)
        self.assertEqual(plan['total'], 2)                      # RO-1, RO-2 offline count; RO-3 does not

    def test_auto_roster_skips_booked_slot(self):
        Session.objects.create(
            lab=self.lab, subject='Booked class', date=self.day,
            start_time=time(9), end_time=time(10), requester_type='instructor',
        )
        created, skipped, capped = self.roster.generate_sessions()
        self.assertFalse(created)
        self.assertEqual(len(skipped), 1)


class CloudEdgeAllocationTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Cloud Edge QA', opening_time=time(7), closing_time=time(21))
        for i in range(7):
            PC.objects.create(lab=self.lab, pc_id=f'CE-{i+1}', status='offline')
        self.day = date.today() + timedelta(days=7)

    def snapshot(self, code, requested):
        from uuid import uuid4
        return dict(
            sync_uuid=str(uuid4()), request_uuid=None, origin='cloud',
            lab_name=self.lab.name, instructor_email=None, roster=None,
            requester_type='walk_in', requester_name='Tester',
            requester_id_number='TESTER', reservation_code=code,
            subject='Cloud booking', date=self.day.isoformat(),
            start_time='09:00:00', end_time='10:00:00',
            student_count=0, pcs_requested=requested,
        )

    @patch('cloud_sync.conflicts._notify')
    def test_cloud_proposal_partial_on_edge_and_no_double_booking(self, _notify):
        from cloud_sync.conflicts import evaluate_proposal
        first = evaluate_proposal(self.snapshot('CLOUD01', 8))
        self.assertTrue(first['accepted'])
        self.assertEqual(first['pcs_requested'], 7)
        self.assertTrue(any('Partial allocation' in w for w in first['warnings']))
        s = Session.objects.get(reservation_code='CLOUD01')
        self.assertEqual(s.pcs_requested, 7)
        self.assertEqual(s.pcs_originally_requested, 8)
        self.assertFalse(s.pc_allocations.exists())
        second = evaluate_proposal(self.snapshot('CLOUD02', 1))
        self.assertFalse(second['accepted'])
        self.assertEqual(Session.objects.filter(lab=self.lab).count(), 1)


class CloudVerdictCountTests(TestCase):
    def test_cloud_provisional_count_updated_after_edge_partial_grant(self):
        import uuid
        from cloud_sync.models import SyncedBooking
        from cloud_sync.conflicts import apply_verdict
        lab = Lab.objects.create(name='Verdict QA', opening_time=time(7), closing_time=time(21))
        session = Session(
            lab=lab, requester_type='walk_in', subject='Cloud provisional',
            date=date.today() + timedelta(days=7),
            start_time=time(9), end_time=time(10), pcs_requested=8,
            reservation_code='PRV888',
        )
        # cloud_sync.signals is dormant in the running system, but other test
        # modules import it, which connects its post_save hook for the rest
        # of the test run and would auto-create this session's SyncedBooking
        # (making the create() below a duplicate). Skip that hook here so the
        # test behaves the same whatever order the suite runs in.
        session._sync_skip = True
        session.save()
        u = uuid.uuid4()
        SyncedBooking.objects.create(session=session, sync_uuid=u, origin='cloud', state='provisional')
        apply_verdict(dict(sync_uuid=str(u), accepted=True, pcs_requested=7,
                           reservation_code='PRV888', student_count=0))
        session.refresh_from_db()
        self.assertEqual(session.pcs_requested, 7)
        self.assertEqual(session.pcs_originally_requested, 8)
