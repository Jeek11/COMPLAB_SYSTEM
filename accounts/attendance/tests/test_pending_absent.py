"""Absent is final only after the class ends.

While the session is running, a roster student who has not logged in YET is
"Not yet logged in" (pending), never Absent: they can still log in and be
Present (within the grace period) or Late (after it).

Run: python manage.py test accounts.attendance.tests.test_pending_absent
"""
from datetime import date, time, timedelta
from types import SimpleNamespace as NS
from unittest import TestCase as PlainTestCase
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.attendance.policy import session_window
from accounts.attendance.services import (
    _instructor_log_groups, _instructor_session_attendance, _instructor_summary_rows,
    _mark_candidates, _pc_detected_attendance,
)
from accounts.attendance.summary_report import enrolled_summary_students, totals_caption
from accounts.models import ActivityLog, User
from labs.models import Lab, PC
from scheduling.models import ClassRoster, ManualAttendanceRecord, RosterStudent, Session


@override_settings(LATE_GRACE_MINUTES=15)
class PendingAbsentTests(TestCase):
    def setUp(self):
        self.instructor = User.objects.create_user(
            email='teacher@example.test', password='Password123!', role='instructor')
        self.lab = Lab.objects.create(name='Lab 01')
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC01')
        self.roster = ClassRoster.objects.create(name='Capstone 2', instructor=self.instructor, lab=self.lab)
        self.students = {}
        for sid, name in (('S-001', 'Ana Cruz'), ('S-002', 'Ben Reyes'), ('S-003', 'Cara Lim')):
            user = User.objects.create_user(
                email=f'{sid.lower()}@example.test', password='Password123!', role='student',
                id_number=sid, first_name=name.split()[0], last_name=name.split()[1])
            RosterStudent.objects.create(roster=self.roster, student=user, id_number=sid, full_name=name)
            self.students[sid] = user
        self.session = Session.objects.create(
            lab=self.lab, instructor=self.instructor, roster=self.roster,
            requester_name='Ana Cruz', subject='Capstone 2',
            date=date(2026, 11, 11), start_time=time(8), end_time=time(9))
        self.start, self.end = session_window(self.session)
        self.client.force_login(self.instructor)

    # -- helpers ---------------------------------------------------------
    def at(self, minutes):
        """Pretend 'now' is `minutes` after the scheduled start."""
        return patch('django.utils.timezone.now', return_value=self.start + timedelta(minutes=minutes))

    def login(self, sid, minutes):
        log = ActivityLog.objects.create(
            action='pc_unlock', target_identifier=sid, pc=self.pc, actor=self.students[sid])
        ActivityLog.objects.filter(pk=log.pk).update(created_at=self.start + timedelta(minutes=minutes))

    def counts(self, data):
        return {k: data[k] for k in ('present_count', 'late_count', 'absent_count', 'pending_count')}

    # -- the rule --------------------------------------------------------
    def test_running_with_no_login_is_pending_not_absent(self):
        """The reported bug: 8:16 AM, class 8:00-9:00, nobody logged in yet."""
        with self.at(16):
            data = _pc_detected_attendance(self.session)
        self.assertEqual(self.counts(data), {'present_count': 0, 'late_count': 0, 'absent_count': 0, 'pending_count': 3})
        self.assertEqual(data['absent'], [])
        self.assertTrue(data['in_progress'])
        self.assertFalse(data['not_started'])

    def test_login_within_grace_is_present(self):
        self.login('S-001', 10)
        with self.at(20):
            data = _pc_detected_attendance(self.session)
        self.assertEqual(self.counts(data), {'present_count': 1, 'late_count': 0, 'absent_count': 0, 'pending_count': 2})

    def test_login_exactly_at_grace_end_is_still_present(self):
        self.login('S-001', 15)
        with self.at(20):
            data = _pc_detected_attendance(self.session)
        self.assertEqual((data['present_count'], data['late_count']), (1, 0))

    def test_login_after_grace_while_running_is_late(self):
        self.login('S-001', 16)
        with self.at(17):
            data = _pc_detected_attendance(self.session)
        self.assertEqual(self.counts(data), {'present_count': 0, 'late_count': 1, 'absent_count': 0, 'pending_count': 2})

    def test_after_class_ends_no_login_is_absent(self):
        self.login('S-001', 10)
        self.login('S-002', 40)
        with self.at(61):
            data = _pc_detected_attendance(self.session)
        self.assertEqual(self.counts(data), {'present_count': 1, 'late_count': 1, 'absent_count': 1, 'pending_count': 0})
        self.assertEqual([a['id_number'] for a in data['absent']], ['S-003'])
        self.assertFalse(data['in_progress'])

    def test_late_student_is_not_downgraded_to_absent_after_class(self):
        self.login('S-001', 40)
        with self.at(75):
            data = _pc_detected_attendance(self.session)
        self.assertEqual(data['late_count'], 1)
        self.assertNotIn('S-001', [a['id_number'] for a in data['absent']])

    def test_not_started_is_unchanged(self):
        with self.at(-10):
            data = _pc_detected_attendance(self.session)
        self.assertTrue(data['not_started'])
        self.assertFalse(data['in_progress'])
        self.assertEqual((data['pending_count'], data['absent_count']), (0, 0))

    def test_exactly_at_end_the_class_is_over(self):
        with self.at(60):
            data = _pc_detected_attendance(self.session)
        self.assertEqual((data['absent_count'], data['pending_count']), (3, 0))

    # -- manual marks ----------------------------------------------------
    def mark(self, sid, status):
        ManualAttendanceRecord.objects.create(
            session=self.session, id_number=sid, full_name=self.students[sid].display_name,
            status=status, marked_by=self.instructor)

    def test_explicit_manual_absent_stays_absent_while_running(self):
        self.mark('S-002', 'absent')
        with self.at(20):
            data = _instructor_session_attendance(self.session)
        self.assertEqual([a['id_number'] for a in data['absent']], ['S-002'])
        self.assertEqual(sorted(a['id_number'] for a in data['pending']), ['S-001', 'S-003'])
        self.assertEqual((data['absent_count'], data['pending_count']), (1, 2))

    def test_manual_present_during_class_removes_student_from_pending(self):
        self.mark('S-003', 'present')
        with self.at(10):
            data = _instructor_session_attendance(self.session)
        self.assertEqual((data['present_count'], data['pending_count'], data['absent_count']), (1, 2, 0))

    def test_merged_after_class_ends_marks_unlogged_absent(self):
        self.mark('S-003', 'present')
        with self.at(61):
            data = _instructor_session_attendance(self.session)
        self.assertEqual((data['present_count'], data['pending_count'], data['absent_count']), (1, 0, 2))

    # -- marking page ----------------------------------------------------
    def test_mark_page_does_not_preselect_absent_while_running(self):
        with self.at(20):
            response = self.client.get(reverse('session_attendance_mark', args=[self.session.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([c['current_status'] for c in response.context['candidates']], [None, None, None])
        self.assertNotContains(response, 'value="absent" checked')

    def test_saving_untouched_mark_form_creates_no_absent_records(self):
        with self.at(20):
            response = self.client.post(reverse('session_attendance_mark', args=[self.session.pk]), {})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(ManualAttendanceRecord.objects.filter(session=self.session).exists())

    def test_mark_candidates_default_absent_only_after_class(self):
        with self.at(20):
            running = {c['id_number']: c['default_status'] for c in _mark_candidates(self.session)}
        with self.at(61):
            ended = {c['id_number']: c['default_status'] for c in _mark_candidates(self.session)}
        self.assertEqual(set(running.values()), {None})
        self.assertEqual(set(ended.values()), {'absent'})

    # -- summary page, logs, exports ------------------------------------
    def test_summary_students_are_labelled_not_yet_logged_in(self):
        self.login('S-001', 10)
        with self.at(20):
            rows = _instructor_summary_rows(self.instructor, self.session.date)
        statuses = {s['id_number']: (s['status'], s['status_label']) for s in rows[0]['students']}
        self.assertEqual(statuses['S-001'], ('present', 'Present'))
        self.assertEqual(statuses['S-002'], ('pending', 'Not yet logged in'))
        self.assertEqual(statuses['S-003'], ('pending', 'Not yet logged in'))

    def test_summary_students_become_absent_after_class(self):
        with self.at(61):
            rows = _instructor_summary_rows(self.instructor, self.session.date)
        self.assertEqual({s['status_label'] for s in rows[0]['students']}, {'Absent'})

    def test_summary_page_shows_notice_and_zero_absent(self):
        url = reverse('attendance_class_log', args=[self.roster.pk]) + '?summary_date=2026-11-11'
        with self.at(16):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Not yet logged in')
        self.assertContains(response, 'Class is ongoing.')
        self.assertContains(response, '3 students haven')
        self.assertNotContains(response, 'asum-status absent">Absent')

    def test_summary_page_after_class_shows_absent(self):
        url = reverse('attendance_class_log', args=[self.roster.pk]) + '?summary_date=2026-11-11'
        with self.at(61):
            response = self.client.get(url)
        self.assertContains(response, 'asum-status absent">Absent')
        self.assertNotContains(response, 'Class is ongoing.')

    def test_log_group_counts_pending_separately(self):
        with self.at(20):
            page, _ = _instructor_log_groups(self.instructor, session_id=self.session.pk)
        group = page.object_list[0]
        self.assertEqual((group['pending_count'], group['absent_count']), (3, 0))
        self.assertEqual({r['status'] for r in group['rows']}, {'pending'})

    def test_excel_export_while_running_says_not_yet_logged_in(self):
        from io import BytesIO
        from openpyxl import load_workbook
        with self.at(20):
            response = self.client.get(reverse('attendance_summary_export'), {
                'summary_date': '2026-11-11', 'roster_id': self.roster.pk, 'format': 'excel'})
        cells = [c.value for line in load_workbook(BytesIO(response.content)).active for c in line]
        self.assertEqual(cells.count('Not yet logged in'), 3)
        self.assertNotIn('Absent', cells)
        self.assertTrue(any(isinstance(v, str) and 'Not yet logged in: 3' in v for v in cells))

    # -- admin / in-charge report ---------------------------------------
    def admin_report(self, minutes, **extra):
        admin = User.objects.create_user(email='admin@example.test', password='Password123!', role='admin')
        self.client.force_login(admin)
        with self.at(minutes):
            return self.client.get(reverse('report_attendance'), {'day': '2026-11-11', **extra})

    def test_admin_report_while_running_has_no_premature_absent(self):
        response = self.admin_report(20)
        row = response.context['rows'][0]
        self.assertEqual((row['absent_count'], row['pending_count']), (0, 3))
        self.assertContains(response, 'Not yet logged in')

    def test_admin_report_after_class_counts_absent(self):
        response = self.admin_report(61)
        row = response.context['rows'][0]
        self.assertEqual((row['absent_count'], row['pending_count']), (3, 0))

    def test_admin_report_keeps_explicit_manual_absent_while_running(self):
        self.mark('S-002', 'absent')
        response = self.admin_report(20)
        row = response.context['rows'][0]
        self.assertEqual((row['absent_count'], row['pending_count']), (1, 2))


class SummaryReportUnitTests(PlainTestCase):
    """Database-free checks of the summary helpers."""

    def row(self, **extra):
        members = [NS(id_number='ST-01', full_name='Ana'), NS(id_number='ST-02', full_name='Ben')]
        session = NS(roster_id=1, roster=NS(students=NS(all=lambda: members)),
                     subject='X', lab=NS(name='L'), start_time=time(8), end_time=time(9))
        row = dict(session=session, not_started=False, present=[{'id_number': 'ST-01'}], late=[],
                   absent=[], present_count=1, late_count=0, absent_count=0, expected_count=2)
        row.update(extra)
        return row

    def test_unlisted_student_is_pending_while_running(self):
        students = enrolled_summary_students(self.row(in_progress=True))
        self.assertEqual([s['status'] for s in students], ['present', 'pending'])

    def test_unlisted_student_is_absent_when_not_running(self):
        students = enrolled_summary_students(self.row())
        self.assertEqual([s['status'] for s in students], ['present', 'absent'])

    def test_caption_mentions_pending_only_when_there_are_some(self):
        self.assertNotIn('Not yet logged in', totals_caption(self.row()))
        self.assertIn('Absent: 0 | Not yet logged in: 1 | Expected: 2',
                      totals_caption(self.row(pending_count=1)))
