"""Admin Dashboard: class attendance vs PC unlock activity.

"Today's Attendance" and the "Daily Attendance Trend" chart use per-class
session attendance (verified automatic PC logins plus authorized manual
marks; one record per student per class). PC unlock activity is reported
separately as "Today's PC Unlocks". Guest and override unlocks are never
class attendance. Expected values are worked out by hand; the clock is frozen
at Fri 2026-11-13 10:00 Asia/Manila; isolated test database only.
"""
import json
from contextlib import contextmanager
from datetime import date, datetime, time
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.attendance.services import _instructor_session_attendance
from accounts.models import ActivityLog
from labs.models import Lab, PC
from scheduling.models import ClassRoster, ManualAttendanceRecord, RosterStudent, Session, SessionCheckIn

User = get_user_model()
MANILA = ZoneInfo('Asia/Manila')
NOW = datetime(2026, 11, 13, 10, 0, tzinfo=MANILA)   # Friday
TODAY, MONDAY = NOW.date(), date(2026, 11, 9)


@contextmanager
def frozen():
    with patch('django.utils.timezone.now', return_value=NOW.astimezone(ZoneInfo('UTC'))):
        yield


def at(day, hh, mm):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=MANILA)


class AdminClassAttendanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with frozen():
            cls._build()

    @classmethod
    def _build(cls):
        cls.lab = Lab.objects.create(name='Adm Att Lab', opening_time=time(6), closing_time=time(22))
        cls.pc = PC.objects.create(lab=cls.lab, pc_id='AD-1')
        cls.admin = User.objects.create_user(email='adm-att@example.test', password='x', role='admin',
                                             email_verified=True, first_name='Ada')
        cls.incharge = User.objects.create_user(email='adm-att-inch@example.test', password='x', role='incharge',
                                                email_verified=True, assigned_lab=cls.lab)
        cls.inst = User.objects.create_user(email='adm-att-inst@example.test', password='x', role='instructor',
                                            email_verified=True)
        students = {f'S-{i}': User.objects.create_user(email=None, password=None, role='student',
                                                       id_number=f'S-{i}', first_name=f'Stu{i}')
                    for i in (1, 2, 3)}
        roster = ClassRoster.objects.create(course_code='ADM', subject='ADM', lab=cls.lab, instructor=cls.inst,
                                            approval_status='approved')
        for student in students.values():
            RosterStudent.objects.create(roster=roster, student=student)

        def cls_session(day, start, end):
            return Session.objects.create(lab=cls.lab, roster=roster, instructor=cls.inst, subject='ADM',
                                          date=day, start_time=time(*start), end_time=time(*end))

        def unlock(ident, when, details='checked in with reservation'):
            log = ActivityLog.objects.create(action='pc_unlock', target_identifier=ident, pc=cls.pc, details=details,
                                             actor=None)
            ActivityLog.objects.filter(pk=log.pk).update(created_at=when)

        # Monday M1 09:00-10:00 (ended): S-1 verified login (present); S-2 manual
        # Late (attended); S-3 only an Admin OVERRIDE unlock -> absent. => 2 of 3
        cls.m1 = cls_session(MONDAY, (9, 0), (10, 0))
        unlock('S-1', at(MONDAY, 9, 5))
        ManualAttendanceRecord.objects.create(session=cls.m1, id_number='S-2', status='late')
        unlock('S-3', at(MONDAY, 9, 10), details='Override by Ada: granted Stu3 access to AD-1 for 60 min.')

        # Today T1 07:00-08:00 (ended): S-1 logs in at 07:02 Manila (= Nov 12 in
        # UTC) and again at 07:30 (duplicate); S-2 only a FAILED timed override;
        # a guest unlock; S-3 manual Present. => 2 of 3 (S-1, S-3)
        cls.t1 = cls_session(TODAY, (7, 0), (8, 0))
        unlock('S-1', at(TODAY, 7, 2))
        unlock('S-1', at(TODAY, 7, 30))
        unlock('S-2', at(TODAY, 7, 10), details='Timed override to Stu2 failed: agent offline')
        unlock('GUEST-AD-1-1', at(TODAY, 7, 15), details='Manual Unlock by Ada: walk-in guest "Pat" granted')
        ManualAttendanceRecord.objects.create(session=cls.t1, id_number='S-3', status='present')

        # Today T2 09:30-10:30 (running): S-3 logged in; S-1, S-2 not yet. => 1 of 3
        cls.t2 = cls_session(TODAY, (9, 30), (10, 30))
        unlock('S-3', at(TODAY, 9, 31))

        # Today, a walk-in booking without a roster: never class attendance.
        walk = Session.objects.create(lab=cls.lab, requester_type='walk_in', subject='Walk-in', date=TODAY,
                                      start_time=time(8, 0), end_time=time(12, 0), student_count=5)
        SessionCheckIn.objects.create(session=walk, id_number='W-1', checkin_type='walk_in')
        unlock('W-1', at(TODAY, 8, 5))

    def dashboard(self, user=None, name='admin_dashboard', **params):
        self.client.force_login(user or self.admin)
        with frozen():
            response = self.client.get(reverse(name), params)
        self.assertEqual(response.status_code, 200)
        return response

    def test_todays_attendance_card_is_class_attendance(self):
        c = self.dashboard().context
        # T1 2/3 + T2 1/3 -> 3 attended of 6 expected -> 50 %
        self.assertEqual((c['todays_attendance'], c['todays_attendance_expected'], c['todays_attendance_pct']),
                         (3, 6, 50))

    def test_daily_attendance_chart_uses_class_records_on_manila_dates(self):
        c = self.dashboard().context
        # Mon: M1 2 attended. Fri: T1 2 + T2 1 = 3 (the 07:02 login is Thu in UTC).
        self.assertEqual(json.loads(c['attendance_trend_data']), [2, 0, 0, 0, 3, 0, 0])
        self.assertEqual(json.loads(c['attendance_trend_labels']), ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'])

    def test_pc_unlocks_metric_is_separate_and_unchanged(self):
        c = self.dashboard().context
        # Distinct identifiers with a pc_unlock entry today: S-1, S-2 (failed
        # override), GUEST-AD-1-1, S-3, W-1 -> 5
        self.assertEqual(c['todays_pc_unlocks'], 5)

    def test_override_guest_and_duplicates_never_count(self):
        with frozen():
            m1 = _instructor_session_attendance(self.m1)
            t1 = _instructor_session_attendance(self.t1)
        self.assertEqual({p['id_number'] for p in m1['present'] + m1['late']}, {'S-1', 'S-2'})
        self.assertEqual({a['id_number'] for a in m1['absent']}, {'S-3'})              # override excluded
        self.assertEqual([p['id_number'] for p in t1['present']].count('S-1'), 1)      # duplicate login once
        self.assertEqual({p['id_number'] for p in t1['present'] + t1['late']}, {'S-1', 'S-3'})
        self.assertEqual({a['id_number'] for a in t1['absent']}, {'S-2'})              # failed override excluded

    def test_rendered_card_and_chart_show_the_same_numbers(self):
        html = self.dashboard().content.decode()
        self.assertIn("Today's PC Unlocks", html)
        self.assertIn('50% of 6 expected', html)
        self.assertIn('[2, 0, 0, 0, 3, 0, 0]', html)

    def test_all_dashboards_agree(self):
        admin = self.dashboard().context
        incharge = self.dashboard(self.incharge, 'incharge_dashboard').context
        instructor = self.dashboard(self.inst, 'instructor_dashboard').context
        analytics_week = self.dashboard(self.admin, 'analytics', range='this_week').context
        self.assertEqual(admin['todays_attendance_pct'], 50)
        self.assertEqual(incharge['attendance_rate'], 50)            # same lab, same classes
        self.assertEqual(instructor['todays_attendance_pct'], 50)
        self.assertEqual(instructor['todays_attendance_present'] + instructor['todays_attendance_late'],
                         admin['todays_attendance'])
        # This week: M1 2/3 + T1 2/3 + T2 1/3 = 5/9 -> 56 %, and the admin chart sums to 5.
        self.assertEqual(analytics_week['attendance_rate'], 56)
        self.assertEqual(sum(json.loads(admin['attendance_trend_data'])), 5)
