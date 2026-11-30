"""Boundary, roster authorization and UI regression tests for attendance policy."""

from contextlib import nullcontext
from datetime import datetime, date, time, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.utils import timezone

from accounts.attendance.policy import (
    LATE_GRACE_MINUTES, attendance_status_for_time, session_phase,
)
from accounts.attendance.services import _pc_detected_attendance
from accounts.attendance.views import session_attendance_mark


class ManualAttendanceAndLateTests(SimpleTestCase):
    def setUp(self):
        self.session_date = date(2026, 11, 9)
        self.start = timezone.make_aware(datetime.combine(self.session_date, time(8, 0)))
        student_account = SimpleNamespace(role='student')
        self.member = SimpleNamespace(
            id_number='ST-001', full_name='Enrolled Student', student=student_account,
        )
        students = SimpleNamespace(all=lambda: [self.member])
        self.session = SimpleNamespace(
            pk=7, date=self.session_date, start_time=time(8), end_time=time(9),
            lab_id=1, roster_id=5, roster=SimpleNamespace(students=students),
        )

    @override_settings(LATE_GRACE_MINUTES=15)
    def test_grace_boundary_present_through_815_then_late(self):
        self.assertEqual(LATE_GRACE_MINUTES, 15)
        for minute in (0, 5, 15):
            with self.subTest(minute=minute):
                self.assertEqual(
                    attendance_status_for_time(self.session, self.start + timedelta(minutes=minute)),
                    'present',
                )
        self.assertEqual(
            attendance_status_for_time(self.session, self.start + timedelta(minutes=15, seconds=1)),
            'late',
        )
        with self.assertRaises(ValueError):
            attendance_status_for_time(self.session, self.start - timedelta(seconds=1))
        with self.assertRaises(ValueError):
            attendance_status_for_time(self.session, self.start + timedelta(hours=1))

    @override_settings(LATE_GRACE_MINUTES=20)
    def test_grace_is_configurable(self):
        self.assertEqual(
            attendance_status_for_time(self.session, self.start + timedelta(minutes=19)),
            'present',
        )
        self.assertEqual(
            attendance_status_for_time(self.session, self.start + timedelta(minutes=21)),
            'late',
        )

    def test_session_exact_start_and_end_boundaries(self):
        self.assertEqual(session_phase(self.session, self.start - timedelta(seconds=1)), 'upcoming')
        self.assertEqual(session_phase(self.session, self.start), 'running')
        self.assertEqual(session_phase(self.session, self.start + timedelta(hours=1)), 'ended')

    def _request(self, fields):
        r = RequestFactory().post('/accounts/attendance/session/7/', data=fields)
        r.user = SimpleNamespace(is_authenticated=True, role='instructor')
        return r

    def _invoke(self, fields, at, existing=None):
        with patch('accounts.attendance.views.get_object_or_404', return_value=self.session), \
             patch('scheduling.models.Session.objects.filter'), \
             patch('django.utils.timezone.now', return_value=at), \
             patch('accounts.attendance.views.transaction.atomic', return_value=nullcontext()), \
             patch('accounts.attendance.views.messages.success'), \
             patch('accounts.attendance.views._pc_detected_attendance', return_value={'present': []}), \
             patch('scheduling.models.ManualAttendanceRecord.objects.filter') as existing_qs, \
             patch('scheduling.models.ManualAttendanceRecord.objects.update_or_create') as saved:
            existing_qs.return_value.first.return_value = existing
            response = session_attendance_mark(self._request(fields), self.session.pk)
            return response, saved

    def test_upcoming_and_ended_manual_post_are_forbidden(self):
        for at in (self.start - timedelta(seconds=1), self.start + timedelta(hours=1)):
            with self.subTest(at=at):
                response, saved = self._invoke({'status_ST-001': 'present'}, at)
                self.assertEqual(response.status_code, 403)
                saved.assert_not_called()

    def test_non_roster_and_invalid_status_are_forbidden(self):
        for data in ({'status_HACKED': 'present'}, {'status_ST-001': 'invalid'}):
            with self.subTest(data=data):
                response, saved = self._invoke(data, self.start + timedelta(minutes=20))
                self.assertEqual(response.status_code, 403)
                saved.assert_not_called()

    def test_explicit_manual_late_for_enrolled_student_is_allowed(self):
        response, saved = self._invoke(
            {'status_ST-001': 'late'}, self.start + timedelta(minutes=20),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(saved.call_args.kwargs['defaults']['status'], 'late')

    def test_server_saves_present_before_grace_and_late_after(self):
        for offset, expected in ((10, 'present'), (16, 'late')):
            with self.subTest(offset=offset):
                response, saved = self._invoke(
                    {'status_ST-001': 'present'}, self.start + timedelta(minutes=offset),
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(saved.call_args.kwargs['defaults']['status'], expected)

    def test_later_bulk_save_does_not_convert_earlier_present_into_late(self):
        existing = SimpleNamespace(status='present')
        response, saved = self._invoke(
            {'status_ST-001': 'present'}, self.start + timedelta(minutes=26), existing,
        )
        self.assertEqual(response.status_code, 302)
        saved.assert_not_called()

    def test_on_time_pc_login_stays_present_after_later_manual_save(self):
        # Instructor checking a student at 08:30 must not replace a
        # verified 08:05 PC login with Late.
        with patch('accounts.attendance.views.get_object_or_404', return_value=self.session), \
             patch('scheduling.models.Session.objects.filter'), \
             patch('django.utils.timezone.now', return_value=self.start + timedelta(minutes=30)), \
             patch('accounts.attendance.views._pc_detected_attendance', return_value={
                 'present': [{'id_number': 'ST-001'}],
             }), \
             patch('accounts.attendance.views.transaction.atomic', return_value=nullcontext()), \
             patch('accounts.attendance.views.messages.success'), \
             patch('scheduling.models.ManualAttendanceRecord.objects.filter') as old, \
             patch('scheduling.models.ManualAttendanceRecord.objects.update_or_create') as saved:
            old.return_value.first.return_value = None
            response = session_attendance_mark(
                self._request({'status_ST-001': 'present'}), self.session.pk,
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(saved.call_args.kwargs['defaults']['status'], 'present')

    def test_bulk_post_is_atomic_for_forged_id(self):
        response, saved = self._invoke({
            'status_ST-001': 'present', 'status_NOT-IN-ROSTER': 'present',
        }, self.start + timedelta(minutes=8))
        self.assertEqual(response.status_code, 403)
        saved.assert_not_called()

    def test_automatic_pc_logins_split_present_late_and_exclude_nonroster(self):
        roster = SimpleNamespace(students=SimpleNamespace(all=lambda: [
            SimpleNamespace(id_number='ST-001', full_name='First'),
            SimpleNamespace(id_number='ST-002', full_name='Second'),
        ]))
        session = SimpleNamespace(
            pk=7, date=self.session_date, start_time=time(8), end_time=time(9),
            roster_id=5, roster=roster, lab_id=1, student_count=2,
        )
        pc = SimpleNamespace(pc_id='PC 01')
        logs = [SimpleNamespace(
            target_identifier=identifier, created_at=self.start + timedelta(minutes=minute),
            pc=pc, details='',
        ) for identifier, minute in [('ST-001', 15), ('ST-002', 16), ('OUTSIDE', 5)]]
        with patch('accounts.attendance.services.ActivityLog.objects.filter') as activity, \
             patch('scheduling.models.SessionCheckIn.objects.filter') as checkins, \
             patch('django.utils.timezone.now', return_value=self.start + timedelta(hours=1)):
            activity.return_value.select_related.return_value.order_by.return_value = logs
            checkins.return_value.values_list.return_value = []
            checkins.return_value.select_related.return_value.first.return_value = None
            result = _pc_detected_attendance(session)
        self.assertEqual(result['present_count'], 1)
        self.assertEqual(result['late_count'], 1)
        self.assertEqual(result['absent_count'], 0)
        self.assertEqual(result['expected_count'], 2)

    def test_manual_ui_disables_inputs_when_not_active(self):
        from django.template.loader import get_template
        from pathlib import Path
        text = Path(get_template('accounts/session_attendance_mark.html').origin.name).read_text('utf8')
        self.assertIn("Session hasn't started yet.", text)
        self.assertIn('Session ended.', text)
        self.assertIn('{% if not attendance_editable %}disabled{% endif %}', text)
