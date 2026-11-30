"""Lab In-Charge dashboard: eight linked cards and the full-width PC Status Map.

Clock frozen at Fri 2026-11-13 10:00 Asia/Manila (the project timezone).
Lab 01 belongs to the In-Charge; Lab 02 has PCs, bookings, issues and checks
too and must never show up. Every expected number is worked out by hand from
the fixture below, then compared with the page each card opens.
"""
import re
from contextlib import contextmanager
from datetime import date, datetime, time
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from issues.models import Issue
from labs.incharge_dashboard import dashboard_data
from labs.models import PC, InventoryItem, Lab, MaintenanceLog
from scheduling.models import ClassRoster, ManualAttendanceRecord, RosterStudent, Session, SessionRequest

User = get_user_model()
MANILA = ZoneInfo('Asia/Manila')
NOW = datetime(2026, 11, 13, 10, 0, tzinfo=MANILA)
TODAY = NOW.date()
YESTERDAY = date(2026, 11, 12)
CARD_ORDER = ['available', 'in_use', 'offline', 'restricted', 'reservations', 'attendance', 'issues', 'checks']


@contextmanager
def frozen(at=NOW):
    with patch('django.utils.timezone.now', return_value=at.astimezone(ZoneInfo('UTC'))):
        yield


def at(hh, mm, day=TODAY):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=MANILA)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   CLOUD_SYNC_ROLE='edge')
class InchargeDashboardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with frozen():
            cls._build()

    @classmethod
    def _build(cls):
        cls.lab = Lab.objects.create(name='Lab 01', opening_time=time(6), closing_time=time(22))
        cls.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(6), closing_time=time(22))
        cls.empty_lab = Lab.objects.create(name='Lab 03', opening_time=time(6), closing_time=time(22))
        mk = lambda u: User.objects.create_user(password='pw-12345678', email_verified=True, **u)
        cls.ic = mk({'email': 'dash-ic@x.test', 'role': 'incharge', 'assigned_lab': cls.lab})
        cls.ic2 = mk({'email': 'dash-ic2@x.test', 'role': 'incharge', 'assigned_lab': cls.lab2})
        cls.ic_empty = mk({'email': 'dash-ic3@x.test', 'role': 'incharge', 'assigned_lab': cls.empty_lab})
        cls.ic_none = mk({'email': 'dash-ic4@x.test', 'role': 'incharge'})
        cls.admin = mk({'email': 'dash-admin@x.test', 'role': 'admin'})
        cls.inst = mk({'email': 'dash-inst@x.test', 'role': 'instructor'})

        pc = lambda lab, name, status, n: PC.objects.create(lab=lab, pc_id=name, status=status,
                                                            ip_address=f'192.0.2.{n}')
        cls.p = {
            'P01': pc(cls.lab, 'PC 01', 'online', 1),     # available
            'P02': pc(cls.lab, 'PC 02', 'online', 2),     # blocking issue on the PC
            'P03': pc(cls.lab, 'PC 03', 'in_use', 3),     # in use
            'P04': pc(cls.lab, 'PC 04', 'offline', 4),    # offline + active maintenance
            'P05': pc(cls.lab, 'PC 05', 'online', 5),     # NON-blocking issue only -> still available
            'P06': pc(cls.lab, 'PC 06', 'online', 6),     # required keyboard Missing
            'P07': pc(cls.lab, 'PC 07', 'online', 7),     # two blockers (issue + maintenance)
            'P08': pc(cls.lab, 'PC 08', 'online', 8),     # linked monitor Under maintenance
            'P09': pc(cls.lab, 'PC 09', 'online', 9),     # retired mouse, no replacement
        }
        cls.other = [pc(cls.lab2, 'PC 21', 'online', 21), pc(cls.lab2, 'PC 22', 'in_use', 22),
                     pc(cls.lab2, 'PC 23', 'offline', 23)]
        item = lambda pc_, kind, tag, **kw: InventoryItem.objects.create(
            lab=pc_.lab, assigned_pc=pc_, asset_type=kind, asset_tag=tag, name=kind.title(), quantity=1,
            condition=kw.pop('condition', 'good'), **kw)
        issue = lambda lab, title, **kw: Issue.objects.create(lab=lab, title=title, reported_by=cls.admin, **kw)

        cls.i_p02 = issue(cls.lab, 'Will not boot', pc=cls.p['P02'], blocks_pc_use=True)
        cls.m_p04 = MaintenanceLog.objects.create(pc=cls.p['P04'], maintenance_date=TODAY, problem='PSU',
                                                  started_on=TODAY)
        cls.i_p05 = issue(cls.lab, 'Scratched case', pc=cls.p['P05'], blocks_pc_use=False, status='in_progress')
        item(cls.p['P06'], 'keyboard', 'KB-06', status='missing')
        cls.i_p07 = issue(cls.lab, 'Fan noise', pc=cls.p['P07'], blocks_pc_use=True)
        cls.m_p07 = MaintenanceLog.objects.create(pc=cls.p['P07'], maintenance_date=TODAY, problem='Fan',
                                                  started_on=TODAY)
        item(cls.p['P08'], 'monitor', 'MON-08', status='under_maintenance')
        item(cls.p['P09'], 'mouse', 'MS-09', status='retired')
        # unresolved report on equipment AND its PC: one report, counted once
        kb = item(cls.p['P01'], 'keyboard', 'KB-01')
        issue(cls.lab, 'Sticky key', pc=cls.p['P01'], asset=kb, blocks_pc_use=False)
        issue(cls.lab, 'Old fixed issue', pc=cls.p['P01'], status='resolved', resolved_at=timezone.now())
        archived = issue(cls.lab, 'Archived report', status='open')
        Issue.objects.filter(pk=archived.pk).update(archived_at=timezone.now())   # hidden from the active list
        issue(cls.lab2, 'Other lab', pc=cls.other[0], blocks_pc_use=True)
        # open issues in Lab 01 (not resolved, not archived): P02, P05, P07, Sticky key = 4

        # equipment checks: scheduled, not completed
        MaintenanceLog.objects.create(equipment=kb, maintenance_date=TODAY, problem='Clean')          # due today
        MaintenanceLog.objects.create(equipment=kb, maintenance_date=TODAY, problem='Done', completed=True)
        MaintenanceLog.objects.create(equipment=kb, maintenance_date=YESTERDAY, problem='Late')       # overdue
        MaintenanceLog.objects.create(pc=cls.other[0], maintenance_date=TODAY, problem='Other lab')
        # due today in Lab 01: Clean + the active P04 and P07 logs (planned today) = 3; overdue = 1

        # ---- bookings and classes ----
        students = {f'S-{i}': User.objects.create_user(email=None, password=None, role='student',
                                                       id_number=f'S-{i}', first_name=f'Stu{i}')
                    for i in range(1, 7)}

        def roster(code, members, lab=cls.lab):
            r = ClassRoster.objects.create(course_code=code, subject=code, lab=lab, instructor=cls.inst,
                                           approval_status='approved')
            for sid in members:
                RosterStudent.objects.create(roster=r, student=students[sid])
            return r

        def session(start, end, roster=None, lab=cls.lab, **kw):
            return Session.objects.create(lab=lab, date=TODAY, start_time=time(*start), end_time=time(*end),
                                          roster=roster, instructor=cls.inst, subject='Class', **kw)

        def unlock(ident, when, pc_=None):
            log = ActivityLog.objects.create(action='pc_unlock', target_identifier=ident, pc=pc_ or cls.p['P03'])
            ActivityLog.objects.filter(pk=log.pk).update(created_at=when)

        r1 = roster('R1', ['S-1', 'S-2', 'S-3'])
        r2 = roster('R2', ['S-1', 'S-4', 'S-5'])            # S-1 attends two classes today
        # ended 07:00-08:00: S-1 logged in AND marked present (one record), S-2 present by hand
        # (no PC), S-3 absent -> 2 of 3
        cls.e1 = session((7, 0), (8, 0), r1)
        unlock('S-1', at(7, 5))
        ManualAttendanceRecord.objects.create(session=cls.e1, id_number='S-1', status='present')
        ManualAttendanceRecord.objects.create(session=cls.e1, id_number='S-2', status='present')
        # running 09:30-10:30: S-1 and S-4 logged in, S-5 not yet -> 2 of 3
        cls.running_class = session((9, 30), (10, 30), r2)
        unlock('S-1', at(9, 35))
        unlock('S-4', at(9, 40))
        # upcoming class 13:00 and an individual booking 15:00 (no roster)
        session((13, 0), (14, 0), r1)
        session((15, 0), (16, 0), requester_type='student', requester_name='S-6')
        # other lab, and requests that never became bookings
        session((8, 0), (9, 0), roster('R9', ['S-6'], lab=cls.lab2), lab=cls.lab2)
        for status in ('pending', 'declined'):
            SessionRequest.objects.create(lab=cls.lab, subject='Req', date=TODAY, start_time=time(11),
                                          end_time=time(12), status=status)
        # Lab 01 today: 4 bookings (2 finished/running, 2 upcoming); attendance 4 of 6 = 67%, 2 classes

    # ------------------------------------------------------------------ helpers
    def get(self, user, name, **params):
        self.client.force_login(user)
        with frozen():
            r = self.client.get(reverse(name), params)
        self.assertEqual(r.status_code, 200, name)
        return r

    def open_url(self, user, url):
        self.client.force_login(user)
        with frozen():
            r = self.client.get(url)
        self.assertEqual(r.status_code, 200, url)
        return r

    def data(self, user=None):
        with frozen():
            return dashboard_data(user or self.ic)

    # ------------------------------------------------------------------ layout
    def test_exactly_eight_cards_in_order_and_old_panels_gone(self):
        html = self.get(self.ic, 'incharge_dashboard').content.decode()
        self.assertEqual(re.findall(r'<a class="ic3-card[^"]*" data-card="(\w+)"', html), CARD_ORDER)
        labels = re.findall(r'<span class="ic3-label">([^<]+)</span>', html)
        self.assertEqual(labels, ['PCs Available', 'PCs In Use', 'PCs Offline', 'Restricted PCs',
                                  'Today&rsquo;s Reservations', 'Attendance Rate', 'Open Issues', 'Equipment Checks'])
        for gone in ('Walk-ins Today', 'Active Users', "Today's Lab Schedule", 'Today&#x27;s Lab Schedule'):
            self.assertNotIn(gone, html)
        self.assertIn('PC Status Map', html)
        for gone in ('PC Monitoring', 'Laboratory Operations', 'ic3-more', ' labels</span>',
                     'View available PCs'):
            self.assertNotIn(gone, html)                    # one grid, no repeated "View ..." text, no legend
        self.assertEqual(html.count('class="ic3-cards"'), 1)
        self.assertIn(f'href="{reverse("lab_schedule")}?date_from={TODAY}&amp;date_to={TODAY}"', html)
        self.assertIn('View All PCs', html)
        self.assertIn('href="#icon-power"', html)          # sidebar Lab entries are unchanged
        self.assertIn(reverse('lab_schedule'), html)

    # ------------------------------------------------------------------ PC cards
    def test_pc_cards_match_their_filtered_lists(self):
        d = self.data()
        self.assertEqual((d['available'], d['in_use'], d['offline'], d['restricted']), (2, 1, 1, 6))
        for key in ('available', 'in_use', 'offline', 'restricted'):
            ctx = self.open_url(self.ic, d['urls'][key]).context
            self.assertEqual(ctx['total_filtered'], d[key], key)
        names = lambda key: sorted(pc.pc_id for pc in self.open_url(self.ic, d['urls'][key]).context['page_obj'].object_list)
        self.assertEqual(names('available'), ['PC 01', 'PC 05'])
        self.assertEqual(names('restricted'), ['PC 02', 'PC 04', 'PC 06', 'PC 07', 'PC 08', 'PC 09'])

    def test_restriction_rules_and_clearing(self):
        from labs.pc_restrictions import refresh_pc
        d = self.data()
        tile = {t['pc'].pc_id: (t['label'], [b['label'] for b in t['badges']]) for t in d['tiles']}
        self.assertEqual(tile['PC 05'], ('Reserved', ['Has issue']))                  # non-blocking issue alone
        self.assertEqual(tile['PC 02'], ('Online', ['Restricted · Blocking issue']))
        self.assertEqual(tile['PC 07'], ('Online', ['Restricted · Under maintenance · Blocking issue']))  # once
        self.assertEqual(tile['PC 08'], ('Online', ['Restricted · Under maintenance']))  # linked monitor
        self.assertEqual(tile['PC 06'], ('Online', ['Restricted · Required keyboard missing']))  # keyboard Missing
        self.assertEqual(tile['PC 09'], ('Online', ['Restricted · Missing required mouse']))     # retired, not replaced
        self.assertEqual(tile['PC 01'], ('Reserved', ['Has issue']))                  # non-blocking keyboard report
        other = {t['pc'].pc_id: (t['label'], t['badges']) for t in self.data(self.ic2)['tiles']}
        self.assertEqual(other['PC 23'], ('Offline', []))                             # offline, nothing else
        # clear one of two blockers (through the existing refresh): still restricted
        Issue.objects.filter(pk=self.i_p07.pk).update(status='resolved')
        refresh_pc(self.p['P07'].pk, None)
        self.assertEqual(self.data()['restricted'], 6)
        # clear the last one: the automatic refresh lifts it and the dashboard follows
        MaintenanceLog.objects.filter(pk=self.m_p07.pk).update(completed=True)
        refresh_pc(self.p['P07'].pk, None)
        self.p['P07'].refresh_from_db()
        self.assertEqual(self.p['P07'].condition, '')
        d = self.data()
        self.assertEqual((d['restricted'], d['available']), (5, 3))
        self.assertEqual(self.open_url(self.ic, d['urls']['restricted']).context['total_filtered'], 5)

    def test_dashboard_never_writes_power_status(self):
        before = list(PC.objects.order_by('pk').values_list('status', 'condition'))
        self.get(self.ic, 'incharge_dashboard')
        self.assertEqual(list(PC.objects.order_by('pk').values_list('status', 'condition')), before)

    # ------------------------------------------------------------------ operations cards
    def test_reservations_today_and_upcoming(self):
        d = self.data()
        self.assertEqual((d['reservations_today'], d['reservations_upcoming']), (4, 2))
        html = self.open_url(self.ic, d['urls']['reservations']).content.decode()
        ctx = self.open_url(self.ic, d['urls']['reservations']).context
        self.assertEqual(len(list(ctx['sessions'])), 4)
        self.assertTrue(all(s.lab_id == self.lab.pk and s.date == TODAY for s in ctx['sessions']))

    def test_attendance_dedup_two_classes_and_report_agreement(self):
        a = self.data()['attendance']
        self.assertEqual((a['attended'], a['expected'], a['eligible'], a['pct'], a['state']), (4, 6, 2, 67, 'ok'))
        html = self.get(self.ic, 'incharge_dashboard').content.decode()
        self.assertIn('67%', html)
        self.assertIn('4 of 6 present &middot; 2 classes', html)
        self.assertIn('class="ic3-bar"', html)
        report = self.open_url(self.ic, self.data()['urls']['attendance']).context
        self.assertEqual(report['attendance_rate'], 67)                 # same records, same rule
        self.assertEqual((report['date_from'], report['date_to']), (TODAY, TODAY))

    def test_attendance_states(self):
        # before any class starts
        with frozen(at(6, 30)):
            a = dashboard_data(self.ic)['attendance']
        self.assertEqual((a['state'], a['message'], a['pct']), ('na', 'N/A — Classes not yet started', None))
        # a lab with no classes today
        with frozen():
            a = dashboard_data(self.ic_empty)['attendance']
        self.assertEqual(a['message'], 'N/A — No classes today')
        html = self.get(self.ic_empty, 'incharge_dashboard').content.decode()
        self.assertIn('N/A — No classes today', html)
        self.assertNotIn('class="ic3-bar"', html)
        # a genuine 0%: started class with expected students, nobody came
        r = ClassRoster.objects.create(course_code='Z', subject='Z', lab=self.empty_lab, instructor=self.inst,
                                       approval_status='approved')
        RosterStudent.objects.create(roster=r, student=User.objects.get(id_number='S-6'))
        Session.objects.create(lab=self.empty_lab, date=TODAY, start_time=time(9), end_time=time(9, 50),
                               roster=r, instructor=self.inst, subject='Z')
        with frozen():
            a = dashboard_data(self.ic_empty)['attendance']
        self.assertEqual((a['pct'], a['attended'], a['expected'], a['state']), (0, 0, 1, 'ok'))
        # zero expected students: the shared rule's 0 (no division by zero), bar hidden
        RosterStudent.objects.filter(roster=r).delete()
        with frozen():
            a = dashboard_data(self.ic_empty)['attendance']
        self.assertEqual((a['pct'], a['expected'], a['state']), (0, 0, 'no_expected'))
        html = self.get(self.ic_empty, 'incharge_dashboard').content.decode()
        self.assertIn('No expected students', html)
        self.assertNotIn('class="ic3-bar"', html)
        report = self.get(self.ic_empty, 'analytics', range='custom', date_from=str(TODAY), date_to=str(TODAY))
        self.assertEqual(report.context['attendance_rate'], 0)

    def test_open_issues_and_checks_match_their_lists(self):
        d = self.data()
        self.assertEqual(d['open_issues'], 4)
        issues = self.open_url(self.ic, d['urls']['issues']).context
        self.assertEqual(issues['paginator'].count if issues.get('paginator') else len(issues['issues']), 4)
        self.assertTrue(all(i.lab_id == self.lab.pk and i.status != 'resolved' for i in issues['issues']))
        self.assertEqual((d['checks_today'], d['checks_overdue']), (3, 1))
        logs = self.open_url(self.ic, d['urls']['checks']).context
        self.assertEqual(logs['paginator'].count, 3)
        self.assertEqual(self.open_url(self.ic, d['urls']['checks_overdue']).context['paginator'].count, 1)
        html = self.get(self.ic, 'incharge_dashboard').content.decode()
        self.assertIn('Needs attention.', html)
        self.assertIn('1 overdue', html)
        empty = self.get(self.ic_empty, 'incharge_dashboard').content.decode()
        self.assertIn('No unresolved issues.', empty)
        self.assertIn('No checks due today.', empty)

    # ------------------------------------------------------------------ every card link
    def test_all_eight_links_open_authorized_filtered_pages(self):
        html = self.get(self.ic, 'incharge_dashboard').content.decode()
        hrefs = dict(re.findall(r'data-card="(\w+)" href="([^"]+)"', html))
        self.assertEqual(list(hrefs), CARD_ORDER)
        for key, href in hrefs.items():
            r = self.open_url(self.ic, href.replace('&amp;', '&'))
            body = r.content.decode()
            self.assertNotIn('PC 21', body, key)                       # nothing from Lab 02
        self.assertIn('?status=available', hrefs['available'])
        self.assertIn('?status=restricted', hrefs['restricted'])
        self.assertIn('status=unresolved', hrefs['issues'])
        self.assertIn('due=today', hrefs['checks'])

    # ------------------------------------------------------------------ scope
    def test_two_labs_no_lab_and_tampered_requests(self):
        d2 = self.data(self.ic2)
        self.assertEqual((d2['available'], d2['in_use'], d2['offline'], d2['restricted']), (0, 1, 1, 1))
        self.assertEqual((d2['reservations_today'], d2['open_issues']), (1, 1))
        html = self.get(self.ic_none, 'incharge_dashboard').content.decode()
        self.assertIn('No laboratory assigned.', html)
        self.assertNotIn('data-card=', html)
        self.assertNotIn('PC 01', html)
        # another lab in the address bar changes nothing
        r = self.get(self.ic, 'pc_status', status='restricted', lab=self.lab2.pk)
        self.assertEqual(r.context['total_filtered'], 6)
        r = self.get(self.ic, 'issues', status='unresolved', lab=self.lab2.pk)
        self.assertTrue(all(i.lab_id == self.lab.pk for i in r.context['issues']))
        r = self.get(self.ic, 'maintenance_logs', due='today', lab=self.lab2.pk)
        self.assertEqual(r.context['paginator'].count, 3)
        r = self.get(self.ic, 'analytics', range='custom', date_from=str(TODAY), date_to=str(TODAY), lab=self.lab2.pk)
        self.assertEqual(r.context['attendance_rate'], 67)                 # still Lab 01
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('incharge_dashboard')).status_code, 403)

    # ------------------------------------------------------------------ map
    def test_map_one_tile_per_pc_with_combined_indicators(self):
        d = self.data()
        ids = [t['pc'].pc_id for t in d['tiles']]
        self.assertEqual(ids, sorted(set(ids)))
        self.assertEqual(len(ids), 9)
        p04 = next(t for t in d['tiles'] if t['pc'].pc_id == 'PC 04')
        self.assertEqual((p04['label'], [b['label'] for b in p04['badges']]),
                         ('Offline', ['Restricted · Under maintenance']))
        self.assertEqual(d['map_summary'], '9 PCs · 1 in use · 2 reserved · 5 online · 1 offline · 6 restricted')
        html = self.get(self.ic, 'incharge_dashboard').content.decode()
        self.assertEqual(html.count('data-pc="PC 04"'), 1)
        self.assertIn('Reserved', html)                                    # a booking is running at 10:00
        self.assertIn('data-role="map-summary">9 PCs · 1 in use', html)
        empty = self.get(self.ic_empty, 'incharge_dashboard').content.decode()
        self.assertIn('No PCs are registered in Lab 03 yet.', empty)

    def test_queries_do_not_grow_with_pcs(self):
        def count():
            with frozen(), CaptureQueriesContext(connection) as q:
                dashboard_data(self.ic)
            return len(q.captured_queries)
        before = count()
        for n in range(10):
            p = PC.objects.create(lab=self.lab, pc_id=f'PC X{n}', status='online')
            Issue.objects.create(lab=self.lab, title='x', pc=p, blocks_pc_use=bool(n % 2), reported_by=self.admin)
            MaintenanceLog.objects.create(pc=p, maintenance_date=TODAY, started_on=TODAY)
        self.assertEqual(count(), before)

    # ------------------------------------------------------------------ presentation
    def test_header_and_card_palettes(self):
        html = self.get(self.ic, 'incharge_dashboard').content.decode()
        self.assertIn('<header class="ic3-hero">', html)
        from django.templatetags.static import static
        self.assertIn(f'url("{static("img/login-bg.jpg")}")', html)             # the login page's photo
        self.assertIn('filter:blur(2px)', html)
        self.assertIn('<span data-greeting>Hello</span>, ', html)
        self.assertIn(f'Lab In-Charge &middot; Lab 01 &middot; {TODAY:%A}, {TODAY:%B} {TODAY.day}, {TODAY.year}', html)
        tone = dict(re.findall(r'<a class="ic3-card (c-\w+)" data-card="(\w+)"', html)[i][::-1] for i in range(8))
        self.assertEqual(tone, {'available': 'c-available', 'in_use': 'c-in_use', 'offline': 'c-offline',
                                'restricted': 'c-restricted', 'reservations': 'c-reservations',
                                'attendance': 'c-attendance', 'issues': 'c-issues', 'checks': 'c-checks'})
        for css in ('background:#115E59; color:#fff;', 'rgba(17,94,89,.95) 0%', 'c-available{ --bg:#ECFDF5; --accent:#047857; }',
                    'c-restricted{ --bg:#FFF7ED; --accent:#9A3412; }', 'c-attendance{ --bg:#F0FDFA; --accent:#0F766E; }',
                    'c-issues{ --bg:#FEF2F2; --accent:#B91C1C; }', 'c-checks{ --bg:#FFFBEB; --accent:#92400E; }',
                    'c-neutral{ --bg:#F1F5F9; --accent:#475569; }'):
            self.assertIn(css, html)
        # nothing to act on -> neutral slate for Restricted, Open Issues and Equipment Checks
        empty = self.get(self.ic_empty, 'incharge_dashboard').content.decode()
        tone = dict((card, cls) for cls, card in re.findall(r'<a class="ic3-card (c-\w+)" data-card="(\w+)"', empty))
        self.assertEqual((tone['restricted'], tone['issues'], tone['checks']), ('c-neutral', 'c-neutral', 'c-neutral'))
        none = self.get(self.ic_none, 'incharge_dashboard').content.decode()
        self.assertIn('Lab In-Charge &middot; No laboratory assigned', none)

    def test_tile_dots_and_the_three_examples(self):
        """Offline only; offline with a restriction; available with a non-blocking issue."""
        # offline only: Lab 02's PC 23
        self.client.force_login(self.ic2)
        with frozen():
            html = self.client.get(reverse('incharge_dashboard')).content.decode()
        tile = html[html.index('data-pc="PC 23"'):]
        tile = tile[:tile.index('</a>')]
        self.assertIn('<span class="ic3-dot offline" aria-hidden="true"></span>Offline</span>', tile)
        self.assertNotIn('ic3-badge', tile)
        # offline with a restriction, and the real reason: PC 04 (active maintenance) and an
        # offline PC with a retired keyboard that was never replaced
        kb_pc = PC.objects.create(lab=self.lab, pc_id='PC 10', status='offline')
        InventoryItem.objects.create(lab=self.lab, assigned_pc=kb_pc, asset_type='keyboard', asset_tag='KB-10',
                                     name='Keyboard', quantity=1, condition='good', status='retired')
        # 12:00: between classes, so a free PC reads Available (not Reserved)
        self.client.force_login(self.ic)
        with frozen(at(12, 0)):
            html = self.client.get(reverse('incharge_dashboard')).content.decode()

        def tile_of(name):
            t = html[html.index(f'data-pc="{name}"'):]
            return t[:t.index('</a>')]
        for name, badge in (('PC 04', 'Restricted · Under maintenance'), ('PC 10', 'Restricted · Missing required keyboard')):
            t = tile_of(name)
            self.assertIn('<span class="ic3-dot offline" aria-hidden="true"></span>Offline</span>', t)
            self.assertIn(f'>{badge}</span>', t)
        # available with a non-blocking issue: green dot, "Available", "Has issue" only
        t = tile_of('PC 05')
        self.assertIn('<span class="ic3-dot available" aria-hidden="true"></span>Available</span>', t)
        self.assertIn('>Has issue</span>', t)
        self.assertNotIn('Restricted', t)
        # in use -> blue dot class, reserved -> amber dot class (a class is running at 10:00)
        with frozen():
            html = self.client.get(reverse('incharge_dashboard')).content.decode()
        self.assertIn('<span class="ic3-dot in_use" aria-hidden="true"></span>In Use</span>', tile_of('PC 03'))
        self.assertIn('<span class="ic3-dot reserved" aria-hidden="true"></span>Reserved</span>', tile_of('PC 01'))
        # map header: summary, then the four-entry status key (always all four), then the tiles
        self.assertIn('data-role="map-summary"', html)
        self.assertIn('View All PCs', html)
        legend = html[html.index('<ul class="ic3-legend"'):html.index('</ul>', html.index('<ul class="ic3-legend"'))]
        self.assertEqual(re.findall(r'<span class="ic3-dot (\w+)" aria-hidden="true"></span>(\w[\w ]*)</li>', legend),
                         [('available', 'Available'), ('in_use', 'In Use'), ('reserved', 'Reserved'), ('offline', 'Offline')])
        self.assertIn('>PC status</li>', legend)
        for condition in ('Restricted', 'Under maintenance', 'Has issue'):
            self.assertNotIn(condition, legend)                    # condition badges stay on the tiles only
        summary_at, legend_at, tiles_at = (html.index('data-role="map-summary"'), html.index('<ul class="ic3-legend"'),
                                          html.index('<div class="ic3-tiles">'))
        self.assertTrue(summary_at < legend_at < tiles_at)
        # all four entries even when a status has no PC: Lab 02 has nothing Reserved at 12:00
        self.client.force_login(self.ic2)
        with frozen(at(12, 0)):
            other = self.client.get(reverse('incharge_dashboard')).content.decode()
        self.assertEqual(other.count('<li><span class="ic3-dot '), 4)
