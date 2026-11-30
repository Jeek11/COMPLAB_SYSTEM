"""Regression tests for Instructor Attendance module compatibility."""

from datetime import datetime, timedelta, time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone

from accounts.attendance.services import (
    _norm_id, _pc_detected_attendance, _is_successful_pc_unlock,
    _session_other_login_rows, _unlock_category, _recorded_logout,
)
from accounts import views as public_views


class AttendanceOrganizationTests(SimpleTestCase):
    def test_normalized_student_id(self):
        self.assertEqual(_norm_id('  BSIS-001  '), 'bsis-001')

    def test_existing_urls_remain_compatible(self):
        self.assertEqual(reverse('attendance'), '/accounts/attendance/')
        self.assertTrue(reverse('attendance_class_log', args=['7']).endswith('/attendance/class/7/'))
        self.assertIsNotNone(public_views.AttendanceView)
        self.assertIsNotNone(public_views.session_attendance_mark)

    def test_templates_load_including_registered_audit_tag(self):
        for name in (
            'accounts/attendance.html',
            'accounts/attendance/partials/summary.html',
            'accounts/attendance/partials/class_cards.html',
            'accounts/attendance/partials/history.html',
            'accounts/attendance/partials/pagination.html',
            'labs/pc_activity_log.html',
        ):
            with self.subTest(template=name):
                self.assertIsNotNone(get_template(name))

    @patch('scheduling.models.SessionCheckIn.objects.filter')
    @patch('accounts.attendance.services.ActivityLog.objects.filter')
    def test_non_roster_pc_unlock_is_not_class_present(self, mock_unlocks, mock_checkins):
        # Database-free test: actual PC access may be allowed, but the
        # Instructor's roster attendance must count enrolled IDs only.
        roster = SimpleNamespace(students=SimpleNamespace(all=lambda: [
            SimpleNamespace(id_number='BSIS-001', full_name='Roster Student'),
        ]))
        session = SimpleNamespace(
            date=timezone.localdate() - timedelta(days=1),
            start_time=time(8, 0), end_time=time(9, 0), pk=4,
            roster_id=3, roster=roster, lab_id=1,
            student_count=1, requester_name='Instructor',
        )
        pc = SimpleNamespace(pc_id='PC 01')
        event_time = timezone.make_aware(datetime.combine(session.date, time(8, 5)))
        rows = [
            SimpleNamespace(target_identifier='bsis-001', pc=pc, created_at=event_time),
            SimpleNamespace(target_identifier='NON-ROSTER', pc=pc, created_at=event_time),
        ]
        mock_unlocks.return_value.select_related.return_value.order_by.return_value = rows
        checkins = MagicMock()
        checkins.values_list.return_value = []
        checkins.select_related.return_value = checkins
        checkins.first.return_value = None
        mock_checkins.return_value = checkins

        data = _pc_detected_attendance(session)
        self.assertEqual(data['present_count'], 1)
        self.assertEqual(data['expected_count'], 1)
        self.assertEqual(data['absent_count'], 0)
        self.assertEqual([r['id_number'] for r in data['present']], ['BSIS-001'])

    def test_failed_unlock_is_never_session_login(self):
        failed = SimpleNamespace(details=(
            'student was verified for PC 01, but the unlock command did not run. '
            'No check-in was recorded.'
        ))
        successful = SimpleNamespace(details='Student checked in and unlocked PC 01')
        self.assertFalse(_is_successful_pc_unlock(failed))
        self.assertTrue(_is_successful_pc_unlock(successful))

    @patch('django.contrib.auth.get_user_model')
    @patch('scheduling.models.SessionCheckIn.objects.filter')
    @patch('accounts.attendance.services.ActivityLog.objects.filter')
    def test_non_roster_successful_login_is_inside_its_session(self, mock_unlocks, mock_checkins, mock_get_user):
        mock_get_user.return_value.objects.filter.return_value = []
        now = timezone.now()
        roster = SimpleNamespace(students=SimpleNamespace(all=lambda: [
            SimpleNamespace(id_number='BSIS-001', full_name='Enrolled Student'),
        ]))
        session = SimpleNamespace(
            pk=7, date=timezone.localdate(),
            start_time=time(8, 0), end_time=time(9, 0),
            roster_id=3, roster=roster, lab_id=1,
        )
        pc = SimpleNamespace(pc_id='PC 01')
        logs = [
            SimpleNamespace(
                target_identifier='BSIS-001', pc=pc, pc_id=11,
                created_at=now, details='PC unlocked',
            ),
            SimpleNamespace(
                target_identifier='OTHER-002', pc=pc, pc_id=11,
                created_at=now, details='[NOT_IN_SESSION:session=7] Not in session',
            ),
            SimpleNamespace(
                target_identifier='FAILED-003', pc=pc, pc_id=11,
                created_at=now, details='but the unlock command did not run',
            ),
        ]
        mock_unlocks.return_value.select_related.return_value.order_by.return_value = logs
        mock_checkins.return_value.select_related.return_value = []

        other = _session_other_login_rows(
            session, [{'id_number': 'BSIS-001'}]
        )
        self.assertEqual(len(other), 1)
        self.assertEqual(other[0]['id_number'], 'OTHER-002')
        self.assertEqual(other[0]['pc'], 'PC 01')
        self.assertEqual(other[0]['time'], now)
        self.assertEqual(other[0]['status'], 'not_in_session')

    @patch('scheduling.models.RosterStudent.objects.filter')
    @patch('accounts.attendance.views._instructor_summary_rows', return_value=[])
    @patch('scheduling.models.Session.objects.filter')
    def test_overview_lists_only_class_rosters(self, mock_filter, mock_summary, mock_students):
        mock_students.return_value.values.return_value.distinct.return_value.count.return_value = 3
        from accounts.attendance.views import AttendanceView

        user = SimpleNamespace(role='instructor')
        roster = SimpleNamespace(name='CAPS 102 — Capstone 2')
        roster_session = SimpleNamespace(pk=10, roster_id=7, roster=roster, subject='Capstone 2', date=timezone.localdate())
        mock_filter.return_value.select_related.return_value.order_by.return_value = [roster_session]
        view = AttendanceView()
        view.request = SimpleNamespace(user=user, GET={})
        view.kwargs = {}
        ctx = view.get_context_data()

        mock_filter.assert_called_once_with(instructor=user, roster__isnull=False)
        self.assertEqual(len(ctx['class_cards']), 1)
        self.assertEqual(ctx['class_cards'][0]['roster_key'], '7')
        self.assertEqual(ctx['overview_stats'], {'subjects': 1, 'students': 3, 'sessions': 1, 'today': 1})

    def test_activity_labels_reservation_guest_not_enrolled(self):
        session = SimpleNamespace(pk=7, reservation_code='CLASS123')
        reservation_login = SimpleNamespace(details='User checked in with reservation OTHER456, unlocked PC 03')
        class_login = SimpleNamespace(details='User checked in with reservation CLASS123, unlocked PC 02')
        guest_login = SimpleNamespace(details='Manual unlock: walk-in guest "Guest Name" granted access')
        self.assertEqual(_unlock_category(reservation_login, None, session), 'Reservation')
        self.assertEqual(_unlock_category(class_login, None, session), 'Not enrolled')
        self.assertEqual(_unlock_category(guest_login, None, session), 'Guest')
        guest_ci = SimpleNamespace(checkin_type='guest', guest_name='Ramon', session_id=None)
        self.assertEqual(_unlock_category(None, guest_ci, session), 'Guest')
        other_ci = SimpleNamespace(checkin_type='requester', guest_name='', session_id=12)
        self.assertEqual(_unlock_category(None, other_ci, session), 'Reservation')

    def test_only_actual_logout_is_shown_and_other_user_cannot_end_it(self):
        login = timezone.now()
        lock = SimpleNamespace(action='pc_lock', created_at=login + timedelta(minutes=45), details='PC locked')
        next_login = SimpleNamespace(action='pc_unlock', created_at=login + timedelta(minutes=20), details='Login successful')
        self.assertIsNone(_recorded_logout(login, 11, {11: [next_login, lock]}))
        self.assertEqual(_recorded_logout(login, 11, {11: [lock]}), lock.created_at)
        self.assertIsNone(_recorded_logout(login, 11, {11: []}))
        checkout = SimpleNamespace(checked_out_at=login + timedelta(minutes=12))
        self.assertEqual(_recorded_logout(login, 11, {11: []}, checkout), checkout.checked_out_at)

    def test_login_section_is_separate_from_roster_attendance(self):
        from pathlib import Path
        h = Path(get_template('accounts/attendance/partials/history.html').origin.name).read_text(encoding='utf-8')
        self.assertIn('Walk-in / Others', h)
        self.assertIn('group.other_rows', h)
        self.assertIn('First login', h)       # one row per person: first login,
        self.assertIn('Last logout', h)       # last logout and every PC used
        self.assertIn('PC(s) used', h)
        self.assertIn('Not recorded', h)
        main = Path(get_template('accounts/attendance.html').origin.name).read_text('utf8')
        self.assertIn('accounts/attendance/partials/class_cards.html', main)
        self.assertIn('accounts/attendance/partials/history.html', main)

    @patch('scheduling.models.RosterStudent.objects.filter')
    @patch('accounts.attendance.views._instructor_summary_rows', return_value=[])
    @patch('scheduling.models.Session.objects.filter')
    def test_empty_roster_subject_still_has_its_own_session_card(self, mock_filter, _summary, _students):
        _students.return_value.values.return_value.distinct.return_value.count.return_value = 0
        from accounts.attendance.views import AttendanceView
        user = SimpleNamespace(role='instructor')
        roster = SimpleNamespace(name='Empty Class')
        mock_filter.return_value.select_related.return_value.order_by.return_value = [
            SimpleNamespace(pk=8, roster_id=3, roster=roster, subject='Empty Class', date=timezone.localdate()),
        ]
        view = AttendanceView()
        view.request = SimpleNamespace(user=user, GET={})
        view.kwargs = {}
        self.assertEqual(len(view.get_context_data()['class_cards']), 1)

    @patch('scheduling.models.ManualAttendanceRecord.objects.filter')
    @patch('accounts.attendance.services._pc_detected_attendance')
    def test_historical_non_roster_manual_mark_does_not_inflate_present(self, detected, manual):
        from accounts.attendance.services import _instructor_session_attendance
        session = SimpleNamespace(
            roster_id=4,
            roster=SimpleNamespace(students=SimpleNamespace(all=lambda: [
                SimpleNamespace(id_number='ST-001'),
            ])),
        )
        detected.return_value = {
            'has_roster': True, 'present': [], 'absent': [
                {'id_number': 'ST-001', 'full_name': 'Enrolled Student'},
            ], 'present_count': 0, 'absent_count': 1,
            'expected_count': 1, 'not_started': False,
        }
        manual.return_value = [SimpleNamespace(
            id_number='NOT-ENROLLED', full_name='Other User', status='present',
        )]
        result = _instructor_session_attendance(session)
        self.assertEqual(result['present_count'], 0)
        self.assertEqual(result['absent_count'], 1)
        self.assertFalse(result['manually_marked'])
