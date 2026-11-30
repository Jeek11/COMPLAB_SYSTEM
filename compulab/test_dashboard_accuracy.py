"""Dashboard, chart and statistic accuracy against a known dataset.

Every expected value below was worked out by hand from the fixture (see the
comments), not by calling the code under test. The clock is frozen at
Friday 2026-11-13 10:00 Asia/Manila (02:00 UTC) so "today", "this week" and
"ongoing" are deterministic. Runs on Django's isolated test database only.
"""
import json
import re
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.models import ActivityLog
from issues.models import Issue
from labs.models import EquipmentIssue, InventoryItem, Lab, PC
from notifications.models import Notification
from scheduling.models import ClassRoster, RosterStudent, Session, SessionCheckIn, SessionRequest

User = get_user_model()
MANILA = ZoneInfo('Asia/Manila')
NOW = datetime(2026, 11, 13, 10, 0, tzinfo=MANILA)          # Friday
TODAY = NOW.date()
MONDAY = date(2026, 11, 9)


@contextmanager
def frozen(at=NOW):
    # The real timezone.now() returns a UTC datetime, so the frozen clock must
    # too; returning a Manila datetime would hide code that calls .date() on it.
    with patch('django.utils.timezone.now', return_value=at.astimezone(ZoneInfo('UTC'))):
        yield


def chart_data(html, canvas_label_list):
    """Return the `data: [...]` array that follows a given `labels: [...]`."""
    pattern = re.escape(canvas_label_list) + r"\s*,\s*datasets:\s*\[\{[^\]]*?data:\s*\[([^\]]*)\]"
    match = re.search(pattern, html, re.S)
    return [float(x) for x in match.group(1).split(',')] if match else None


class DashboardAccuracyBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        with frozen():
            cls._build()

    @classmethod
    def _build(cls):
        cls.lab_a = Lab.objects.create(name='Acc Lab A', opening_time=time(7), closing_time=time(21))   # 14 h/day
        cls.lab_b = Lab.objects.create(name='Acc Lab B', opening_time=time(8), closing_time=time(17))   # 9 h/day
        cls.admin = User.objects.create_user(email='acc-admin@example.test', password='x', role='admin', email_verified=True)
        cls.inch_a = User.objects.create_user(email='acc-inch-a@example.test', password='x', role='incharge',
                                              email_verified=True, assigned_lab=cls.lab_a)
        cls.inst1 = User.objects.create_user(email='acc-inst1@example.test', password='x', role='instructor',
                                             email_verified=True, id_number='T-1', first_name='Ina', last_name='One')
        cls.inst2 = User.objects.create_user(email='acc-inst2@example.test', password='x', role='instructor',
                                             email_verified=True, id_number='T-2')
        cls.students = [User.objects.create_user(email=None, password=None, role='student', id_number=f'S-{i}',
                                                 first_name=f'Stu{i}', last_name='Acc') for i in range(1, 5)]
        User.objects.filter(pk=cls.students[3].pk).update(date_joined=datetime(2026, 10, 1, tzinfo=MANILA))
        stu1, stu2 = cls.students[0], cls.students[1]

        # PCs: lab A -> 2 online, 1 in_use, 1 offline, 1 maintenance, 1 issue; lab B -> 1 online, 1 offline
        for pc_id, status in (('A1', 'online'), ('A2', 'online'), ('A3', 'in_use'), ('A4', 'offline'),
                              ('A5', 'maintenance'), ('A6', 'issue')):
            # Phase 4: maintenance / issue are the manual PC Condition (shown
            # instead of the automatic status, which is online here)
            PC.objects.create(lab=cls.lab_a, pc_id=pc_id,
                              status='online' if status in ('maintenance', 'issue') else status,
                              condition=status if status in ('maintenance', 'issue') else '',
                              current_user=stu1 if status == 'in_use' else None)
        for pc_id, status in (('B1', 'online'), ('B2', 'offline')):
            PC.objects.create(lab=cls.lab_b, pc_id=pc_id, status=status)

        roster = ClassRoster.objects.create(course_code='ACC1', subject='Accuracy', lab=cls.lab_a,
                                            instructor=cls.inst1, approval_status='approved')
        for s in (stu1, stu2):
            RosterStudent.objects.create(roster=roster, student=s)

        def session(lab, day, start, end, **kw):
            return Session.objects.create(lab=lab, date=day, start_time=time(*start), end_time=time(*end),
                                          subject=kw.pop('subject', 'S'), **kw)
        cls.s_done = session(cls.lab_a, TODAY, (7,), (8,), instructor=cls.inst1, roster=roster, student_count=2)     # 1 h
        cls.s_now = session(cls.lab_a, TODAY, (9, 30), (10, 30), instructor=cls.inst1, roster=roster, student_count=2)  # 1 h, ongoing
        cls.s_later = session(cls.lab_a, TODAY, (13,), (15,), instructor=cls.inst2)                               # 2 h
        cls.s_mon = session(cls.lab_a, MONDAY, (8,), (10,), instructor=cls.inst2)                                 # 2 h
        cls.s_b = session(cls.lab_b, TODAY, (8,), (12,), instructor=cls.inst2)                                    # 4 h, ongoing
        cls.s_oct = session(cls.lab_a, date(2026, 10, 20), (10,), (11,), instructor=cls.inst1)

        for status, inst in (('pending', cls.inst1), ('pending', cls.inst2), ('approved', cls.inst1)):
            SessionRequest.objects.create(lab=cls.lab_a, instructor=inst, subject='R', status=status,
                                          date=TODAY + timedelta(days=3), start_time=time(13), end_time=time(14))

        SessionCheckIn.objects.create(session=cls.s_now, id_number='S-1', checkin_type='roster', student=stu1)
        SessionCheckIn.objects.create(session=cls.s_now, id_number='S-2', checkin_type='roster', student=stu2)
        SessionCheckIn.objects.create(session=cls.s_done, id_number='S-1', checkin_type='roster', student=stu1)
        SessionCheckIn.objects.create(session=cls.s_now, id_number='W-1', checkin_type='walk_in')       # walk-in TODAY
        old = SessionCheckIn.objects.create(session=cls.s_mon, id_number='W-2', checkin_type='walk_in')
        SessionCheckIn.objects.filter(pk=old.pk).update(checked_in_at=datetime(2026, 11, 9, 9, tzinfo=MANILA))

        # PC unlocks: today S-1 twice + S-2 once (2 distinct); Monday S-3 once
        for ident in ('S-1', 'S-1', 'S-2'):
            ActivityLog.objects.create(action='pc_unlock', target_identifier=ident)
        mon = ActivityLog.objects.create(action='pc_unlock', target_identifier='S-3')
        ActivityLog.objects.filter(pk=mon.pk).update(created_at=datetime(2026, 11, 9, 9, tzinfo=MANILA))

        # Issues: lab A 2 open + 1 resolved today + 1 resolved yesterday; lab B 1 open
        Issue.objects.create(lab=cls.lab_a, title='open 1')
        Issue.objects.create(lab=cls.lab_a, title='open 2')
        Issue.objects.create(lab=cls.lab_a, title='fixed today', status='resolved', resolved_at=NOW - timedelta(hours=1))
        Issue.objects.create(lab=cls.lab_a, title='fixed yesterday', status='resolved', resolved_at=NOW - timedelta(days=1))
        Issue.objects.create(lab=cls.lab_b, title='open B')

        # One system alert delivered to two recipients (notify() stores one row per
        # recipient) + one personal notification for the admin.
        for recipient in (cls.admin, cls.inch_a):
            Notification.objects.create(user=recipient, title='PC A4 went offline', message='A4 offline',
                                        is_system_alert=True, notification_type='pc_offline')
        Notification.objects.create(user=cls.admin, title='Welcome', message='hi')
        yesterday_note = Notification.objects.create(user=cls.admin, title='Old', message='old')
        Notification.objects.filter(pk=yesterday_note.pk).update(created_at=NOW - timedelta(days=1))

        # Inventory: lab A Peripheral good / Display faulty / Peripheral needs_check+under_repair; lab B Network good
        InventoryItem.objects.create(lab=cls.lab_a, name='Mouse', category='Peripheral', quantity=5, condition='good')
        monitor = InventoryItem.objects.create(lab=cls.lab_a, name='Monitor', category='Display', quantity=2,
                                               condition='damaged')
        InventoryItem.objects.create(lab=cls.lab_a, name='Keyboard', category='Peripheral', quantity=4,
                                     condition='fair', needs_inspection=True, status='under_maintenance')
        InventoryItem.objects.create(lab=cls.lab_b, name='Router', category='Network', quantity=1, condition='good')
        EquipmentIssue.objects.create(equipment=monitor, description='flicker today')
        old_issue = EquipmentIssue.objects.create(equipment=monitor, description='flicker long ago')
        EquipmentIssue.objects.filter(pk=old_issue.pk).update(date_reported=datetime(2026, 9, 1, tzinfo=MANILA))

    def get(self, user, url, **params):
        self.client.force_login(user)
        with frozen():
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, url)
        return response


class AdminDashboardAccuracyTests(DashboardAccuracyBase):
    def test_cards_and_pc_status_donut(self):
        r = self.get(self.admin, reverse('admin_dashboard'))
        c = r.context
        self.assertEqual((c['total_pcs'], c['online_count'], c['in_use_count'], c['offline_count'],
                          c['maintenance_count'], c['issue_count']), (8, 3, 1, 2, 1, 1))
        self.assertEqual((c['total_students'], c['new_students_this_week'], c['total_instructors'],
                          c['total_labs']), (4, 3, 2, 2))
        self.assertEqual(c['todays_sessions_count'], 4)       # s_done, s_now, s_later, s_b
        self.assertEqual(c['active_sessions_count'], 2)       # s_now (9:30-10:30) and s_b (8-12) at 10:00
        self.assertEqual(c['pending_reservations_count'], 2)
        self.assertEqual(c['open_issues_count'], 3)
        html = r.content.decode()
        self.assertEqual(chart_data(html, "labels: ['In Use', 'Available', 'Under Maintenance', 'Offline', 'Has Issue']"),
                         [1, 3, 1, 2, 1])
        # The online blocked PCs (A5 maintenance, A6 issue) are never Available
        # and the dashboard's buckets still add up to every PC.
        self.assertEqual(c['blocked_count'], 2)
        self.assertEqual(c['online_count'] + c['in_use_count'] + c['offline_count'] + c['maintenance_count']
                         + c['issue_count'], c['total_pcs'])
        self.assertContains(r, '<div class="ld-metric-sub">2 blocked</div>', html=True)

    def test_attendance_kpi_and_weekly_trend(self):
        c = self.get(self.admin, reverse('admin_dashboard')).context
        # Class attendance (per-class): this fixture's unlocks have no PC, so none
        # is a verified class login, and there are no manual marks. Rostered
        # classes today: s_done (2 enrolled) + s_now (2 pending) -> 0 of 4.
        self.assertEqual((c['todays_attendance'], c['todays_attendance_expected'],
                          c['todays_attendance_pct']), (0, 4, 0))
        self.assertEqual(json.loads(c['attendance_trend_data']), [0, 0, 0, 0, 0, 0, 0])   # Mon..Sun
        self.assertEqual(json.loads(c['attendance_trend_labels']), ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'])
        # PC unlock activity is kept as its own metric: distinct S-1, S-2 today.
        self.assertEqual(c['todays_pc_unlocks'], 2)

    def test_lab_usage_and_monthly_utilisation_charts(self):
        c = self.get(self.admin, reverse('admin_dashboard')).context
        # capacity 14 h + 9 h = 23 h/day; Monday 2 h -> 9 %; Friday 1+1+2+4 = 8 h -> 35 %
        self.assertEqual(json.loads(c['lab_usage_data']), [9, 0, 0, 0, 35, 0, 0])
        # this week 10 h of 161 h -> 6 %; the three earlier weeks: 0 h, 0 h, and the
        # week of Oct 19 has s_oct (1 h of 161 h -> 1 %)
        self.assertEqual(json.loads(c['monthly_util_data']), [1, 0, 0, 6])

    def test_recent_alerts_show_each_alert_once(self):
        alerts = list(self.get(self.admin, reverse('admin_dashboard')).context['recent_alerts'])
        keys = [(a.title, a.message) for a in alerts]
        self.assertEqual(len(keys), len(set(keys)), f'duplicate alerts on the dashboard: {keys}')


class InchargeDashboardAccuracyTests(DashboardAccuracyBase):
    def test_cards_are_scoped_to_assigned_lab(self):
        c = self.get(self.inch_a, reverse('incharge_dashboard')).context
        d = c['d']
        # A5 / A6 carry a saved restriction (Under maintenance / Has issue): not
        # available, restricted; their automatic status is still online.
        self.assertEqual((d['total_pcs'], d['available'], d['in_use'], d['offline'], d['restricted']), (6, 2, 1, 1, 2))
        self.assertEqual(d['open_issues'], 2)                  # lab B's open issue excluded
        self.assertEqual(d['reservations_today'], 3)           # lab A only
        self.assertTrue(d['running_now'])
        self.assertEqual(sorted(t['pc'].pc_id for t in d['tiles'] if t['state'] == 'reserved'), ['A1', 'A2'])
        # Per-class session attendance: attendance comes from PC logins and
        # manual marks, and this fixture has neither for lab A's classes.
        # s_done (ended, 2 enrolled) -> 0/2; s_now (running) -> 2 pending -> 0/2;
        # s_later has no roster -> not counted. 0/4 -> 0 %. Walk-in W-1 never counts.
        self.assertEqual(c['attendance_rate'], 0)

    def test_walk_ins_card_removed_but_walk_ins_kept(self):
        from scheduling.models import SessionCheckIn
        r = self.get(self.inch_a, reverse('incharge_dashboard'))
        self.assertNotIn('Walk-ins Today', r.content.decode())
        self.assertNotIn('walk_ins_today_count', r.context)
        self.assertTrue(SessionCheckIn.objects.filter(id_number='W-1', checkin_type='walk_in').exists())


class AnalyticsAccuracyTests(DashboardAccuracyBase):
    def test_this_month_cards_and_charts(self):
        r = self.get(self.admin, reverse('analytics'))
        c = r.context
        self.assertEqual((c['date_from'], c['date_to']), (date(2026, 11, 1), TODAY))
        self.assertEqual(c['total_reservations'], 5)           # every November session up to today
        # online+in_use / offline / maintenance / issue; offline is NOT damaged
        self.assertEqual(c['equipment_status'], {
            'working': 4, 'offline': 2, 'maintenance': 1, 'damaged': 1, 'unknown': 0, 'total': 8,
            'working_pct': 50, 'offline_pct': 25, 'maintenance_pct': 12, 'damaged_pct': 12,
            'unknown_pct': 0})
        self.assertEqual([m['label'] for m in c['reservations_trend']], ['Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov'])
        self.assertEqual([m['count'] for m in c['reservations_trend']], [0, 0, 0, 0, 1, 5])
        html = r.content.decode()
        self.assertEqual(chart_data(html, "labels: ['Working', 'Offline', 'Maintenance', 'Has issue', 'Unknown']"),
                         [4, 2, 1, 1, 0])

    def test_lab_filter_scopes_every_number(self):
        c = self.get(self.admin, reverse('analytics'), lab=self.lab_b.pk).context
        self.assertEqual((c['total_labs'], c['total_pcs'], c['total_reservations']), (1, 2, 1))

    def test_ranges_use_the_local_date_not_utc(self):
        early_morning = datetime(2026, 11, 14, 3, 0, tzinfo=MANILA)   # still Nov 13 in UTC
        self.client.force_login(self.admin)
        with frozen(early_morning):
            c = self.client.get(reverse('analytics'), {'range': 'last_7_days'}).context
        self.assertEqual((c['date_from'], c['date_to']), (date(2026, 11, 8), date(2026, 11, 14)))


class DateFilterAccuracyTests(DashboardAccuracyBase):
    """`datetime__date` lookups need MariaDB time-zone tables; these pages must
    still count today's records correctly without them."""

    def test_issues_page_resolved_today(self):
        self.assertEqual(self.get(self.admin, reverse('issues')).context['resolved_today'], 1)

    def test_notification_stats_today(self):
        stats = self.get(self.admin, reverse('notifications')).context['stats']
        self.assertEqual(stats['today'], 2)                    # alert + Welcome; "Old" was yesterday
        self.assertEqual(stats['total'], 3)

    def test_log_history_date_filter(self):
        logs = self.get(self.admin, reverse('log_history'), date_from=str(TODAY), date_to=str(TODAY)).context['logs']
        self.assertEqual(len(list(logs)), 3)                   # the three unlocks logged today

    def test_maintenance_report_counts_issues_in_range(self):
        from labs.reports import _maintenance_data
        from django.test import RequestFactory
        request = RequestFactory().get('/', {'date_from': str(TODAY - timedelta(days=1)), 'date_to': str(TODAY)})
        request.user = self.admin
        with frozen():
            data = _maintenance_data(request)
        issues = data.get('issues') if isinstance(data, dict) else None
        self.assertIsNotNone(issues, 'maintenance report data has no "issues" entry')
        self.assertEqual(len(list(issues)), 1)                 # only the issue reported today


class NotInSessionFlagDayFilterTests(DashboardAccuracyBase):
    """PC Activity's "not in session" records must survive the ?day= filter."""

    def test_day_filter_keeps_todays_records(self):
        from django.test import RequestFactory
        from accounts.templatetags.session_roster_flags import MARKER, _audit_context

        pc = PC.objects.get(pc_id='A1')
        with frozen():
            today_log = ActivityLog.objects.create(
                action='pc_unlock', target_identifier='S-1', pc=pc,
                details=f'{MARKER}{self.s_now.pk}] User: Stu1 Acc | not on roster')
        older = ActivityLog.objects.create(
            action='pc_unlock', target_identifier='S-2', pc=pc,
            details=f'{MARKER}{self.s_mon.pk}] User: Stu2 Acc | not on roster')
        ActivityLog.objects.filter(pk=older.pk).update(created_at=datetime(2026, 11, 9, 9, tzinfo=MANILA))

        def entries(day):
            request = RequestFactory().get('/', {'day': day} if day else {})
            request.user = self.admin
            with frozen():
                return _audit_context({'request': request})['entries']

        self.assertEqual({e['identifier'] for e in entries('')}, {'S-1', 'S-2'})
        self.assertEqual([e['identifier'] for e in entries(str(TODAY))], ['S-1'])
        self.assertEqual([e['identifier'] for e in entries('2026-11-09')], ['S-2'])
        self.assertTrue(today_log.pk)


class InvalidDateInputTests(DashboardAccuracyBase):
    def test_invalid_log_history_dates_are_ignored_not_500(self):
        logs = self.get(self.admin, reverse('log_history'), date_from='not-a-date', date_to='2026-13-45').context['logs']
        self.assertEqual(len(list(logs)), ActivityLog.objects.count())


class InventoryAndPcStatusAccuracyTests(DashboardAccuracyBase):
    def test_inventory_cards_and_donuts(self):
        c = self.get(self.admin, reverse('inventory')).context
        # Phase 1 cards: asset records; Serviceable = In service and Good/Fair
        # (Mouse, Router); the Damaged monitor and the keyboard under maintenance are not
        cards = c['cards']
        self.assertEqual((cards['total_assets'], cards['serviceable'], cards['under_maintenance'], cards['missing']),
                         (4, 2, 1, 0))
        self.assertEqual({r['category']: r['n'] for r in c['category_breakdown']},
                         {'Peripheral': 2, 'Display': 1, 'Network': 1})

    def test_pc_status_page_counts_and_donut(self):
        r = self.get(self.admin, reverse('pc_status'))
        html = r.content.decode()
        # The donut (labs.pc_state.connectivity_counts): In Use and Offline by
        # the automatic status; an ONLINE PC that is kept out of use counts as
        # Blocked, not Available. The 8 PCs add up: A3 in use; A1, A2, B1
        # available; A5 (maintenance) and A6 (issue) blocked; A4, B2 offline.
        self.assertEqual(chart_data(html, "labels: ['In Use', 'Available', 'Blocked', 'Offline']"), [1, 3, 2, 2])
        self.assertEqual((r.context['available_count'], r.context['blocked_count']), (3, 2))
        self.assertContains(r, '<span data-summary="blocked">2</span> blocked')


class EmptyStateTests(TestCase):
    """Dashboards render without errors or placeholder garbage when there is no data."""

    def test_dashboards_with_no_data(self):
        lab = Lab.objects.create(name='Empty Lab')
        users = {
            'admin': User.objects.create_user(email='e-admin@example.test', password='x', role='admin', email_verified=True),
            'incharge': User.objects.create_user(email='e-inch@example.test', password='x', role='incharge',
                                                 email_verified=True, assigned_lab=lab),
            'instructor': User.objects.create_user(email='e-inst@example.test', password='x', role='instructor',
                                                   email_verified=True),
        }
        pages = {
            'admin': ['admin_dashboard', 'analytics', 'pc_status', 'inventory', 'pc_activity_log', 'alerts',
                      'view_schedule', 'issues', 'log_history', 'users'],
            'incharge': ['incharge_dashboard', 'analytics', 'pc_status', 'inventory', 'lab_schedule', 'issues'],
            'instructor': ['instructor_dashboard', 'attendance', 'inst_schedule', 'my_issues', 'inst_alerts'],
        }
        for role, names in pages.items():
            self.client.force_login(users[role])
            for name in names:
                with self.subTest(role=role, page=name):
                    response = self.client.get(reverse(name))
                    self.assertEqual(response.status_code, 200)
                    html = response.content.decode()
                    for bad in ('NaN', 'undefined%', '>None<', 'data: [None', ', None,'):
                        self.assertNotIn(bad, html)


class DashboardRoleMatrixTests(TestCase):
    def test_each_dashboard_only_opens_for_its_role(self):
        lab = Lab.objects.create(name='Matrix Lab')
        users = {
            'admin': User.objects.create_user(email='m-admin@example.test', password='x', role='admin', email_verified=True),
            'incharge': User.objects.create_user(email='m-inch@example.test', password='x', role='incharge',
                                                 email_verified=True, assigned_lab=lab),
            'instructor': User.objects.create_user(email='m-inst@example.test', password='x', role='instructor',
                                                   email_verified=True),
        }
        owner = {'admin_dashboard': 'admin', 'incharge_dashboard': 'incharge', 'instructor_dashboard': 'instructor'}
        for url_name, allowed in owner.items():
            for role, user in users.items():
                self.client.force_login(user)
                with self.subTest(dashboard=url_name, role=role):
                    self.assertEqual(self.client.get(reverse(url_name)).status_code, 200 if role == allowed else 403)
            self.client.logout()
            response = self.client.get(reverse(url_name))
            self.assertEqual(response.status_code, 302)
            self.assertIn('/accounts/login/', response['Location'])
