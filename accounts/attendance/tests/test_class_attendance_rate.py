"""Per-class session attendance rate (the official attendance-rate definition).

Attendance Rate = attended records / expected records x 100, where every
enrolled roster student in every started class session is one expected
record, and Present or Late is an attended record. Expected values below are
worked out by hand from the fixture. Clock frozen at Fri 2026-11-13 10:00
Asia/Manila; runs only on Django's isolated test database.
"""
from contextlib import contextmanager
from datetime import date, datetime, time
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.attendance.dashboard import (
    class_attendance_rate, session_class_attendance, todays_attendance_summary,
)
from accounts.models import ActivityLog
from labs.models import Lab, PC
from scheduling.models import (
    ClassRoster, ManualAttendanceRecord, RosterStudent, Session, SessionCheckIn,
)

User = get_user_model()
MANILA = ZoneInfo('Asia/Manila')
NOW = datetime(2026, 11, 13, 10, 0, tzinfo=MANILA)
TODAY = NOW.date()
YESTERDAY = date(2026, 11, 12)


@contextmanager
def frozen(at=NOW):
    with patch('django.utils.timezone.now', return_value=at.astimezone(ZoneInfo('UTC'))):
        yield


def at(day, hh, mm):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=MANILA)


class ClassAttendanceRateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with frozen():
            cls._build()

    @classmethod
    def _build(cls):
        cls.lab_a = Lab.objects.create(name='Rate Lab A', opening_time=time(6), closing_time=time(22))
        cls.lab_b = Lab.objects.create(name='Rate Lab B', opening_time=time(6), closing_time=time(22))
        cls.pc_a = PC.objects.create(lab=cls.lab_a, pc_id='RA-1')
        cls.pc_b = PC.objects.create(lab=cls.lab_b, pc_id='RB-1')
        cls.admin = User.objects.create_user(email='rate-admin@example.test', password='x', role='admin',
                                             email_verified=True)
        cls.inch_a = User.objects.create_user(email='rate-inch@example.test', password='x', role='incharge',
                                              email_verified=True, assigned_lab=cls.lab_a)
        cls.inst1 = User.objects.create_user(email='rate-i1@example.test', password='x', role='instructor',
                                             email_verified=True)
        cls.inst2 = User.objects.create_user(email='rate-i2@example.test', password='x', role='instructor',
                                             email_verified=True)
        students = {f'S-{i}': User.objects.create_user(email=None, password=None, role='student',
                                                       id_number=f'S-{i}', first_name=f'Rate{i}')
                    for i in range(1, 8)}

        def roster(code, inst, lab, members):
            r = ClassRoster.objects.create(course_code=code, subject=code, lab=lab, instructor=inst,
                                           approval_status='approved')
            for sid in members:
                RosterStudent.objects.create(roster=r, student=students[sid])
            return r
        r1 = roster('R1', cls.inst1, cls.lab_a, ['S-1', 'S-2', 'S-3'])   # 3 students
        r2 = roster('R2', cls.inst2, cls.lab_a, ['S-4', 'S-5'])          # 2 students
        r3 = roster('R3', cls.inst2, cls.lab_b, ['S-6', 'S-7'])          # 2 students

        def session(lab, day, start, end, roster=None, inst=None, **kw):
            return Session.objects.create(lab=lab, date=day, start_time=time(*start), end_time=time(*end),
                                          roster=roster, instructor=inst, subject='C', **kw)

        def unlock(ident, when, pc=None):
            log = ActivityLog.objects.create(action='pc_unlock', target_identifier=ident, pc=pc or cls.pc_a)
            ActivityLog.objects.filter(pk=log.pk).update(created_at=when)

        # E1: ended 07:00-08:00, R1. S-1 on time (twice: a duplicate), S-2 late,
        # S-3 absent. A walk-in and a non-member also log in: neither counts.
        cls.e1 = session(cls.lab_a, TODAY, (7, 0), (8, 0), r1, cls.inst1)
        unlock('S-1', at(TODAY, 7, 5))
        unlock('S-1', at(TODAY, 7, 20))
        unlock('S-2', at(TODAY, 7, 40))
        unlock('W-9', at(TODAY, 7, 10))
        unlock('X-1', at(TODAY, 7, 12))
        SessionCheckIn.objects.create(session=cls.e1, id_number='W-9', checkin_type='walk_in')
        # -> attended 2 (S-1, S-2), expected 3

        # E2: ended 08:00-09:00, R1. S-1 marked Present manually, S-2 marked
        # Absent manually, S-3 never logged in. -> attended 1, expected 3
        cls.e2 = session(cls.lab_a, TODAY, (8, 0), (9, 0), r1, cls.inst1)
        ManualAttendanceRecord.objects.create(session=cls.e2, id_number='S-1', status='present')
        ManualAttendanceRecord.objects.create(session=cls.e2, id_number='S-2', status='absent')

        # RUN: running 09:30-10:30, R2. S-4 logged in, S-5 not yet (pending).
        # -> attended 1, expected 2
        cls.running = session(cls.lab_a, TODAY, (9, 30), (10, 30), r2, cls.inst2)
        unlock('S-4', at(TODAY, 9, 35))

        # UP: upcoming 13:00-14:00, R1 -> not counted (0, 0)
        cls.up = session(cls.lab_a, TODAY, (13, 0), (14, 0), r1, cls.inst1)
        # NR: no roster (walk-in booking of 10 PCs) -> no official attendees (0, 0)
        cls.nr = session(cls.lab_a, TODAY, (8, 0), (12, 0), requester_type='walk_in', student_count=10)
        SessionCheckIn.objects.create(session=cls.nr, id_number='W-1', checkin_type='walk_in')

        # B1: lab B yesterday, R3, nobody came. -> attended 0, expected 2
        cls.b1 = session(cls.lab_b, YESTERDAY, (9, 0), (10, 0), r3, cls.inst2)

    # ---------- the per-session building block ----------
    def test_per_session_records(self):
        with frozen():
            got = {name: session_class_attendance(getattr(self, name))
                   for name in ('e1', 'e2', 'running', 'up', 'nr', 'b1')}
        self.assertEqual(got, {'e1': (2, 3), 'e2': (1, 3), 'running': (1, 2),
                               'up': (0, 0), 'nr': (0, 0), 'b1': (0, 2)})

    def test_rate_formula_zero_and_cap(self):
        self.assertEqual(class_attendance_rate([]), 0)                    # nothing expected
        self.assertEqual(class_attendance_rate([(0, 0), (0, 0)]), 0)
        self.assertEqual(class_attendance_rate([(3, 6)]), 50)            # the example: 3 of 6
        self.assertEqual(class_attendance_rate([(2, 3), (1, 3)]), 50)
        self.assertEqual(class_attendance_rate([(5, 5)]), 100)
        self.assertLessEqual(class_attendance_rate([(9, 4)]), 100)       # defensive cap

    # ---------- dashboards ----------
    def get(self, user, name, **params):
        self.client.force_login(user)
        with frozen():
            response = self.client.get(reverse(name), params)
        self.assertEqual(response.status_code, 200)
        return response.context

    def test_incharge_dashboard_uses_per_class_rate(self):
        # lab A today: E1 2/3 + E2 1/3 + RUN 1/2 (UP and NR excluded) = 4/8
        self.assertEqual(self.get(self.inch_a, 'incharge_dashboard')['attendance_rate'], 50)

    def test_analytics_card_respects_lab_instructor_and_range(self):
        # this month, all labs: 4/8 + B1 0/2 = 4/10
        self.assertEqual(self.get(self.admin, 'analytics')['attendance_rate'], 40)
        self.assertEqual(self.get(self.admin, 'analytics', lab=self.lab_a.pk)['attendance_rate'], 50)
        self.assertEqual(self.get(self.admin, 'analytics', lab=self.lab_b.pk)['attendance_rate'], 0)
        # instructor 2: RUN 1/2 + B1 0/2 = 1/4
        self.assertEqual(self.get(self.admin, 'analytics', instructor=self.inst2.pk)['attendance_rate'], 25)
        # custom range = yesterday only: B1 0/2
        self.assertEqual(self.get(self.admin, 'analytics', range='custom', date_from=str(YESTERDAY),
                                  date_to=str(YESTERDAY))['attendance_rate'], 0)
        # In-Charge is scoped to lab A whatever ?lab= says
        self.assertEqual(self.get(self.inch_a, 'analytics', lab=self.lab_b.pk)['attendance_rate'], 50)

    def test_analytics_weekly_trend_uses_same_definition(self):
        trend = self.get(self.admin, 'analytics')['attendance_trend']
        # Nov 1-7: no classes -> 0; Nov 8-13: 4/10 -> 40
        self.assertEqual([(w['label'], w['pct']) for w in trend], [('Week 1', 0), ('Week 2', 40)])

    def test_instructor_dashboard_agrees_with_shared_definition(self):
        context = self.get(self.inst1, 'instructor_dashboard')
        # inst1 today: E1 (S-1 present, S-2 late, S-3 absent) + E2 (S-1 present, S-2, S-3 absent)
        self.assertEqual((context['todays_attendance_present'], context['todays_attendance_late'],
                          context['todays_attendance_absent']), (2, 1, 3))
        with frozen():
            shared = class_attendance_rate(session_class_attendance(s)
                                           for s in Session.objects.filter(instructor=self.inst1, date=TODAY))
            summary = todays_attendance_summary(self.inst1, TODAY)
        self.assertEqual(context['todays_attendance_pct'], 50)
        self.assertEqual(shared, summary['pct'])

    def test_no_started_classes_shows_zero_not_an_error(self):
        empty_lab = Lab.objects.create(name='Rate Empty Lab')
        incharge = User.objects.create_user(email='rate-empty@example.test', password='x', role='incharge',
                                            email_verified=True, assigned_lab=empty_lab)
        ctx = self.get(incharge, 'incharge_dashboard')
        # no classes today: the dashboard says so instead of showing a number
        self.assertIsNone(ctx['attendance_rate'])
        self.assertEqual(ctx['d']['attendance']['message'], 'N/A — No classes today')
        self.assertEqual(self.get(self.admin, 'analytics', range='custom', date_from='2026-01-01',
                                  date_to='2026-01-07')['attendance_rate'], 0)
