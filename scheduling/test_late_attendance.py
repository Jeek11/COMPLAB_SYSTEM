"""Focused Present / Late / Absent regressions for the instructor and reports."""
from datetime import datetime, date, time, timedelta
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, ActivityLog
from accounts.views import _instructor_session_attendance
from labs.models import Lab, PC
from scheduling.models import Session, ClassRoster, RosterStudent, ManualAttendanceRecord
from scheduling.attendance_status import checkin_status, session_start


@override_settings(LATE_GRACE_MINUTES=15)
class LateClassificationTests(SimpleTestCase):
    def setUp(self):
        from types import SimpleNamespace
        self.session = SimpleNamespace(date=date(2026, 11, 10), start_time=time(14, 30), end_time=time(16, 0))
        self.start = session_start(self.session)

    def test_before_start_is_not_attendance(self):
        self.assertIsNone(checkin_status(self.session, self.start - timedelta(seconds=1)))

    def test_start_and_grace_period_are_present(self):
        self.assertEqual(checkin_status(self.session, self.start), 'present')
        self.assertEqual(checkin_status(self.session, self.start + timedelta(minutes=15)), 'present')

    def test_after_grace_period_is_late(self):
        self.assertEqual(checkin_status(self.session, self.start + timedelta(minutes=15, seconds=1)), 'late')
        self.assertEqual(checkin_status(self.session, self.start + timedelta(minutes=40)), 'late')

    def test_after_end_is_not_attendance(self):
        self.assertIsNone(checkin_status(self.session, self.start + timedelta(minutes=91)))


@override_settings(LATE_GRACE_MINUTES=15)
class LateAttendanceWebTests(TestCase):
    def setUp(self):
        self.instructor = User.objects.create_user(email='teacher@example.test', password='Password123!', role='instructor')
        self.student = User.objects.create_user(email='student@example.test', password='Password123!', role='student', id_number='S-001', first_name='Alex', last_name='Santos')
        self.lab = Lab.objects.create(name='Test Lab')
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC01')
        self.roster = ClassRoster.objects.create(name='Demo Roster', instructor=self.instructor, lab=self.lab)
        RosterStudent.objects.create(roster=self.roster, student=self.student, id_number='S-001', full_name='Alex Santos')
        self.session = Session.objects.create(lab=self.lab, instructor=self.instructor, roster=self.roster, requester_name='Alex Santos', subject='Capstone', date=date(2026, 11, 10), start_time=time(14, 30), end_time=time(16, 0))
        self.start = session_start(self.session)
        self.url = reverse('session_attendance_mark', args=[self.session.pk])
        self.client.force_login(self.instructor)

    def at_time(self, offset_minutes):
        return patch('django.utils.timezone.now', return_value=self.start + timedelta(minutes=offset_minutes))

    def _pc_unlock(self, offset_minutes):
        log = ActivityLog.objects.create(action='pc_unlock', target_identifier='S-001', pc=self.pc, actor=self.student)
        # auto_now_add is real time at insert; replace with the simulated PC event time.
        ActivityLog.objects.filter(pk=log.pk).update(created_at=self.start + timedelta(minutes=offset_minutes))
        return log

    def test_late_radio_appears_in_form(self):
        with self.at_time(30):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Present / Late / Absent')
        self.assertContains(response, 'value="late"')

    def test_session_not_started_rejects_post(self):
        with self.at_time(-1):
            response = self.client.post(self.url, {'status_S-001': 'late'})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ManualAttendanceRecord.objects.filter(session=self.session).exists())

    def test_manual_late_status_persists_and_preselects(self):
        with self.at_time(30):
            response = self.client.post(self.url, {'status_S-001': 'late'})
            page = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ManualAttendanceRecord.objects.get(session=self.session, id_number='S-001').status, 'late')
        self.assertContains(page, 'value="late" checked')

    def test_automatic_pc_unlock_late_and_manual_overrides(self):
        self._pc_unlock(20)
        with self.at_time(40):
            detected = _instructor_session_attendance(self.session)
        self.assertEqual((detected['present_count'], detected['late_count'], detected['absent_count']), (0, 1, 0))
        with self.at_time(40):
            self.client.post(self.url, {'status_S-001': 'present'})
            merged = _instructor_session_attendance(self.session)
        self.assertEqual((merged['present_count'], merged['late_count'], merged['absent_count']), (0, 1, 0))
        self.assertEqual(ManualAttendanceRecord.objects.get(session=self.session, id_number='S-001').status, 'late')

    def test_automatic_pc_unlock_within_grace_present(self):
        self._pc_unlock(15)
        with self.at_time(40):
            detected = _instructor_session_attendance(self.session)
        self.assertEqual((detected['present_count'], detected['late_count'], detected['absent_count']), (1, 0, 0))

    def test_automatic_late_shows_as_selected_in_form(self):
        self._pc_unlock(20)
        with self.at_time(40):
            response = self.client.get(self.url)
        self.assertContains(response, 'value="late" checked')

    def test_add_student_rejects_invalid_status(self):
        with self.at_time(40):
            response = self.client.post(self.url, {
                'action': 'add_student', 'new_id_number': 'S-001', 'new_status': 'unknown',
            })
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ManualAttendanceRecord.objects.filter(session=self.session).exists())

    def test_manual_late_in_summary_and_admin_report(self):
        from labs.reports import _attendance_data
        from django.test import RequestFactory
        ManualAttendanceRecord.objects.create(session=self.session, id_number='S-001', full_name='Alex Santos', status='late', marked_by=self.instructor)
        with self.at_time(40):
            attendance = _instructor_session_attendance(self.session)
            request = RequestFactory().get('/labs/reports/attendance/', {'day': '2026-11-10'})
            request.user = self.instructor
            report = _attendance_data(request)['rows'][0]
        self.assertEqual(attendance['late_count'], 1)
        self.assertEqual((report['present_count'], report['late_count'], report['absent_count']), (0, 1, 0))
