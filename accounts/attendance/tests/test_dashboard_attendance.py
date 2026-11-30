"""Instructor dashboard "Today's Attendance Summary" chart.

Reproduces the reported screen: 6:19 PM, Capstone 2 (8-9 AM, over, nobody
logged in) and IS Strategy (6:20 PM, starts in a minute). Students of the
class that has not started must NOT be counted as Absent.

Run: python manage.py test accounts.attendance.tests.test_dashboard_attendance
"""
from datetime import date, datetime, time, timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.attendance.dashboard import todays_attendance_summary
from accounts.attendance.services import _instructor_session_attendance
from accounts.models import ActivityLog, User
from labs.models import Lab, PC
from scheduling.models import ClassRoster, ManualAttendanceRecord, RosterStudent, Session

DAY = date(2026, 11, 11)


def local(h, m=0, s=0):
    return timezone.make_aware(datetime(2026, 11, 11, h, m, s))


@override_settings(LATE_GRACE_MINUTES=15)
class DashboardAttendanceTests(TestCase):
    def setUp(self):
        self.instructor = User.objects.create_user(
            email='teacher@example.test', password='Password123!', role='instructor')
        self.lab = Lab.objects.create(name='Lab 01')
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC01')
        self.users = {}
        self.capstone = self.make_class('Capstone 2', time(8), time(9), ['C-1', 'C-2', 'C-3'])
        self.strategy = self.make_class('IS Strategy', time(18, 20), time(19, 20), ['I-1', 'I-2'])
        self.client.force_login(self.instructor)

    def make_class(self, subject, start, end, ids):
        roster = ClassRoster.objects.create(name=subject, instructor=self.instructor, lab=self.lab)
        for sid in ids:
            user = User.objects.create_user(
                email=f'{sid.lower()}@example.test', password='Password123!', role='student',
                id_number=sid, first_name=sid, last_name='Student')
            self.users[sid] = user
            RosterStudent.objects.create(roster=roster, student=user, id_number=sid, full_name=f'{sid} Student')
        return Session.objects.create(
            lab=self.lab, instructor=self.instructor, roster=roster, requester_name=subject,
            subject=subject, date=DAY, start_time=start, end_time=end)

    def login(self, sid, when):
        log = ActivityLog.objects.create(action='pc_unlock', target_identifier=sid, pc=self.pc, actor=self.users[sid])
        ActivityLog.objects.filter(pk=log.pk).update(created_at=when)

    def at(self, h, m=0, s=0):
        return patch('django.utils.timezone.now', return_value=local(h, m, s))

    def summary(self, h, m=0, s=0):
        with self.at(h, m, s):
            return todays_attendance_summary(self.instructor, DAY)

    # -- the reported screen ---------------------------------------------
    def test_class_that_has_not_started_is_not_counted_as_absent(self):
        """6:19:06 PM: Capstone 2 is over (3 absent, correctly); IS Strategy starts at 6:20."""
        s = self.summary(18, 19, 6)
        self.assertEqual((s['present'], s['late'], s['pending'], s['absent']), (0, 0, 0, 3))
        self.assertEqual(s['total'], 3)               # was 5 before the fix
        self.assertEqual(s['upcoming_students'], 2)

    def test_dashboard_page_shows_three_not_five(self):
        with self.at(18, 19, 6):
            response = self.client.get(reverse('instructor_dashboard'))
        self.assertEqual(response.status_code, 200)
        ctx = response.context
        self.assertEqual((ctx['todays_attendance_total'], ctx['todays_attendance_absent']), (3, 3))
        self.assertContains(response, '2 students in upcoming classes not counted yet.')
        self.assertContains(response, '[0, 0, 0, 3]')   # donut data: present, late, pending, absent

    def test_only_upcoming_classes_means_no_chart_data(self):
        self.capstone.delete()
        with self.at(18, 19, 6):
            response = self.client.get(reverse('instructor_dashboard'))
        self.assertEqual(response.context['todays_attendance_total'], 0)
        self.assertContains(response, 'No attendance data yet')
        self.assertContains(response, 'will be counted when the class begins')
        self.assertNotContains(response, '<canvas id="attendanceDonut">')

    # -- the rules, minute by minute -------------------------------------
    def test_before_start_nobody_is_absent_or_late(self):
        s = self.summary(7, 59, 59)
        self.assertEqual((s['total'], s['absent'], s['late'], s['present'], s['pending']), (0, 0, 0, 0, 0))
        self.assertEqual(s['upcoming_students'], 5)

    def test_first_15_minutes_login_is_present(self):
        self.login('I-1', local(18, 30))                # 10 min after 6:20
        s = self.summary(18, 35)
        self.assertEqual((s['present'], s['late'], s['pending'], s['absent']), (1, 0, 1, 3))

    def test_login_after_15_minutes_is_late(self):
        self.login('I-1', local(18, 36))                # 16 min after 6:20
        s = self.summary(18, 40)
        self.assertEqual((s['present'], s['late'], s['pending'], s['absent']), (0, 1, 1, 3))

    def test_running_class_without_login_is_pending_never_absent(self):
        s = self.summary(18, 25)
        self.assertEqual((s['pending'], s['absent']), (2, 3))   # only Capstone's 3 (ended) are absent
        self.assertEqual(s['total'], 5)

    def test_absent_only_after_the_class_ends(self):
        self.login('I-1', local(18, 25))
        before_end = self.summary(19, 19, 59)
        after_end = self.summary(19, 20)
        self.assertEqual((before_end['absent'], before_end['pending']), (3, 1))
        self.assertEqual((after_end['absent'], after_end['pending'], after_end['present']), (4, 0, 1))

    def test_donut_data_and_legend_while_running(self):
        with self.at(18, 25):
            response = self.client.get(reverse('instructor_dashboard'))
        self.assertContains(response, '[0, 0, 2, 3]')
        self.assertContains(response, 'Not yet logged in')

    def test_explicit_manual_absent_counts_as_absent_while_running(self):
        ManualAttendanceRecord.objects.create(
            session=self.strategy, id_number='I-2', full_name='I-2 Student',
            status='absent', marked_by=self.instructor)
        s = self.summary(18, 25)
        self.assertEqual((s['pending'], s['absent']), (1, 4))

    def test_dashboard_matches_attendance_page_numbers(self):
        self.login('C-1', local(8, 5))
        self.login('C-2', local(8, 40))
        with self.at(18, 19, 6):
            page = _instructor_session_attendance(self.capstone)
            s = todays_attendance_summary(self.instructor, DAY)
        self.assertEqual((s['present'], s['late'], s['absent']),
                         (page['present_count'], page['late_count'], page['absent_count']))
        self.assertEqual((s['present'], s['late'], s['absent']), (1, 1, 1))

    # -- stray manual marks can never create Absent before the start ----
    def test_manual_mark_on_unstarted_session_never_makes_anyone_absent(self):
        ManualAttendanceRecord.objects.create(
            session=self.strategy, id_number='I-1', full_name='I-1 Student',
            status='absent', marked_by=self.instructor)
        with self.at(18, 19, 6):
            data = _instructor_session_attendance(self.strategy)
        self.assertTrue(data['not_started'])
        self.assertEqual((data['absent_count'], data['late_count']), (0, 0))
