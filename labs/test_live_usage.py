"""PC Power Status -> Live Lab Usage card (labs.live_usage).

Counts per segment use the same rules as the summary cards and the donut
(Blocked separate, Inactive / Retired excluded); the session line explains
who is logged in (every logged-in user is In Use in the bar whoever they
are) and never shows a student's name or ID; the refresh API returns the
very rows the page renders; In-Charge sees only their own lab.
Test database only."""
import json
from datetime import date, datetime, time
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from labs.live_usage import as_json, live_lab_usage
from labs.models import PC, Lab
from scheduling.models import ClassRoster, RosterStudent, Session, SessionCheckIn

User = get_user_model()
DAY = date(2026, 11, 30)
NOW = timezone.make_aware(datetime.combine(DAY, time(10, 0)))


def frozen():
    return mock.patch('django.utils.timezone.now', return_value=NOW)


@override_settings(CLOUD_SYNC_ROLE='edge', EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class LiveUsageBase(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Lab 01')
        self.inst = User.objects.create_user(email='lu-inst@x.test', password='pw-12345678', role='instructor',
                                             email_verified=True, first_name='Ana', last_name='Santos',
                                             id_number='INST-77')
        self.n = 0

    def pc(self, status='online', lab=None, **kw):
        self.n += 1
        return PC.objects.create(lab=lab or self.lab, pc_id=f'PC {self.n:02}', status=status, **kw)

    def occupy(self, kind, session=None, id_number=None, pc=None, **pc_fields):
        """A logged-in PC with its open check-in (kind=None: no check-in row)."""
        pc = pc or self.pc('in_use', **pc_fields)
        if kind:
            SessionCheckIn.objects.create(session=session, id_number=id_number or f'S-{pc.pk}', checkin_type=kind,
                                          pc=pc, guest_name='Guest Gary' if kind == 'guest' else '')
        return pc

    def klass(self, start=time(9), end=time(15), roster=True, **kw):
        r = None
        if roster:
            r = ClassRoster.objects.create(name='IS 401 IS Strategy', section='BSIS 4A', subject='IS Strategy',
                                           instructor=self.inst, lab=self.lab)
            RosterStudent.objects.create(roster=r, id_number='S-100', full_name='Zed Student')
        fields = dict(lab=self.lab, instructor=self.inst, roster=r, requester_type='instructor',
                      requester_name='Ana Santos', subject='IS Strategy', date=DAY, start_time=start, end_time=end)
        fields.update(kw)
        return Session.objects.create(**fields)

    def row(self, lab=None):
        return next(r for r in live_lab_usage(Lab.objects.order_by('name'), PC.objects.active(), now=NOW)
                    if r['lab_id'] == (lab or self.lab).pk)


class CountsTests(LiveUsageBase):
    def test_segments_match_the_card_rules(self):
        for _ in range(4):
            self.pc('in_use')
        self.pc('online'), self.pc('online')
        self.pc('online', condition='maintenance')                       # online but kept out of use: Blocked
        self.pc('offline')
        self.pc('in_use', lifecycle='inactive'), self.pc('in_use', lifecycle='retired')   # never counted
        row = self.row()
        self.assertEqual((row['total'], row['in_use'], row['available'], row['blocked'], row['offline'], row['pct']),
                         (8, 4, 2, 1, 1, 50))
        self.assertEqual([(s['key'], s['count'], s['width']) for s in row['segments']],
                         [('in_use', 4, 50.0), ('available', 2, 25.0), ('blocked', 1, 12.5), ('offline', 1, 12.5)])

        # the same numbers as the page's summary cards and donut for this lab
        admin = User.objects.create_user(email='lu-a@x.test', password='pw-12345678', role='admin', email_verified=True)
        self.client.force_login(admin)
        with frozen():
            c = self.client.get(reverse('pc_status'), {'lab': self.lab.pk}).context
        self.assertEqual((c['in_use_count'], c['available_count'], c['blocked_count'], c['offline_count'],
                          c['total_pcs'], c['in_use_pct']), (4, 2, 1, 1, 8, 50))

    def test_percent_is_rounded(self):
        self.pc('in_use'), self.pc('in_use'), self.pc('online')
        self.assertEqual(self.row()['pct'], 67)                          # 2 / 3
        PC.objects.filter(status='in_use').first().delete()
        self.assertEqual(self.row()['pct'], 50)
        self.pc('offline')
        self.assertEqual(self.row()['pct'], 33)                          # 1 / 3

    def test_lab_with_no_active_pcs_is_zero_percent(self):
        self.pc('in_use', lifecycle='retired')
        row = self.row()
        self.assertEqual((row['total'], row['in_use'], row['pct']), (0, 0, 0))
        self.assertEqual([s['count'] for s in row['segments']], [0, 0, 0, 0])
        self.assertEqual(row['session']['text'], 'No class right now')

    def test_all_offline(self):
        self.pc('offline'), self.pc('offline')
        row = self.row()
        self.assertEqual((row['offline'], row['available'], row['in_use'], row['pct']), (2, 0, 0, 0))


class SessionLineTests(LiveUsageBase):
    def assertLine(self, text, kind, in_use):
        row = self.row()
        self.assertEqual(row['session']['text'], text)
        self.assertEqual(row['session']['kind'], kind)
        self.assertEqual(row['in_use'], in_use)                          # everyone logged in is In Use
        self.assertEqual(row['segments'][0], {'key': 'in_use', 'label': 'in use', 'count': in_use,
                                              'width': round(in_use / row['total'] * 100, 3) if row['total'] else 0})
        return row

    def test_roster_class_only(self):
        s = self.klass()
        self.occupy('roster', s), self.occupy('roster', s), self.occupy('requester', s, 'INST-77')
        self.pc('online')
        row = self.assertLine('BSIS 4A · IS Strategy · Ana Santos · until 3:00 PM', 'class', 3)
        self.assertEqual(row['session']['icon'], 'play')
        self.assertEqual([p['muted'] for p in row['session']['parts']], [False, False, False, True])

    def test_class_plus_people_not_on_the_roster(self):
        s = self.klass()
        self.occupy('roster', s)
        self.occupy('walk_in', s)                                        # class code, not on the roster
        self.occupy('override', s)                                       # staff Override
        self.occupy('guest', s)                                          # Manual Unlock
        self.occupy(None, current_guest_name='Guest Gary')               # unlocked with no check-in row
        self.assertLine('BSIS 4A · IS Strategy · Ana Santos · until 3:00 PM · +4 not on roster', 'class', 5)

    def test_group_reservation(self):
        s = self.klass(roster=False, requester_type='group', requester_name='Juan Dela Cruz', instructor=None)
        for _ in range(3):
            self.occupy('group', s)
        self.pc('online')
        self.assertLine('Group of students · Juan Dela Cruz · until 3:00 PM · 3 users', 'reservation', 3)

    def test_walk_in_only(self):
        self.occupy('walk_in'), self.occupy('walk_in')
        self.pc('online')
        row = self.assertLine('Walk-in · 2 users', 'walk_in', 2)
        self.assertEqual(row['session']['icon'], 'users')

    def test_one_walk_in_is_one_user(self):
        self.occupy('walk_in')
        self.assertLine('Walk-in · 1 user', 'walk_in', 1)

    def test_staff_unlock_only(self):
        self.occupy('override')
        self.occupy(None, current_guest_name='Guest Gary')
        self.occupy(None, current_login_via_override=True)
        self.assertLine('Staff unlock · 3 users', 'staff', 3)

    def test_mixed_walk_in_and_staff_unlock(self):
        self.occupy('walk_in'), self.occupy('walk_in'), self.occupy('guest')
        self.assertLine('Walk-in · 3 users (1 via staff unlock)', 'walk_in', 3)

    def test_nobody_with_a_later_session_today(self):
        self.klass(start=time(7), end=time(9))                           # earlier, over
        self.klass(start=time(13), end=time(15), roster=False, subject='Networking 1', reservation_code='LU0001')
        self.pc('online')
        row = self.assertLine('No class right now · Next: 1:00 PM Networking 1', 'idle', 0)
        self.assertEqual(row['session']['icon'], 'clock')

    def test_nobody_and_nothing_later_today(self):
        self.klass(start=time(7), end=time(9))
        Session.objects.create(lab=self.lab, subject='Tomorrow', date=date(2026, 12, 1), start_time=time(13),
                               end_time=time(14))
        self.pc('online')
        self.assertLine('No class right now', 'idle', 0)

    def test_class_running_with_nobody_logged_in_yet(self):
        self.klass()
        self.pc('online')
        self.assertLine('BSIS 4A · IS Strategy · Ana Santos · until 3:00 PM', 'class', 0)

    def test_a_logged_in_pc_that_reads_offline_is_not_counted_twice(self):
        self.occupy('walk_in', pc=self.pc('offline'))                    # stale check-in on an offline PC
        self.assertLine('No class right now', 'idle', 0)

    def test_fixed_number_of_queries_for_many_labs(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        labs = [Lab.objects.create(name=f'Lab {i:02}') for i in range(2, 8)]
        for lab in labs:
            self.occupy('walk_in', pc=self.pc('in_use', lab=lab))
            self.pc('online', lab=lab, condition='maintenance')
            Session.objects.create(lab=lab, subject='Later', date=DAY, start_time=time(13), end_time=time(14))
        with CaptureQueriesContext(connection) as one:
            live_lab_usage(Lab.objects.filter(pk=labs[0].pk), PC.objects.active(), now=NOW)
        with self.assertNumQueries(len(one.captured_queries)):           # 6 labs: no more queries than 1
            live_lab_usage(Lab.objects.filter(pk__in=[lab.pk for lab in labs]), PC.objects.active(), now=NOW)


class PageAndApiTests(LiveUsageBase):
    def setUp(self):
        super().setUp()
        self.lab2 = Lab.objects.create(name='Lab 02')
        s = self.klass()
        self.student = User.objects.create_user(email='zed@x.test', password='pw-12345678', role='student',
                                                email_verified=True, first_name='Zed', last_name='Student',
                                                id_number='S-100')
        pc = self.occupy('roster', s, 'S-100')
        PC.objects.filter(pk=pc.pk).update(current_user=self.student, current_session=s)
        self.occupy('walk_in', s, 'S-999')
        self.occupy('guest', s)
        self.pc('online'), self.pc('offline')
        self.occupy('walk_in', pc=self.pc('in_use', lab=self.lab2), id_number='S-555')
        self.admin = User.objects.create_user(email='lu-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.incharge = User.objects.create_user(email='lu-ic@x.test', password='pw-12345678', role='incharge',
                                                 email_verified=True, assigned_lab=self.lab2)

    def get(self, user, name, **params):
        self.client.force_login(user)
        with frozen():
            r = self.client.get(reverse(name), params)
        self.assertEqual(r.status_code, 200)
        return r

    def card_html(self, page):
        html = page.content.decode()
        start = html.index('class="ld-card lu-card"')
        return html[start:html.index('PC Status Distribution', start)]

    def test_refresh_api_returns_the_same_rows_as_the_page(self):
        for params in ({}, {'lab': self.lab.pk}, {'lab': self.lab2.pk}):
            page = self.get(self.admin, 'pc_status', **params)
            api = self.get(self.admin, 'pc_status_api', **params).json()
            self.assertEqual(api['summary']['labs'], json.loads(json.dumps(as_json(page.context['lab_usage']))))
        labs = {r['name']: r for r in self.get(self.admin, 'pc_status_api').json()['summary']['labs']}
        self.assertEqual(labs['Lab 01']['session']['text'],
                         'BSIS 4A · IS Strategy · Ana Santos · until 3:00 PM · +2 not on roster')
        self.assertEqual((labs['Lab 01']['in_use'], labs['Lab 01']['total']), (3, 5))
        self.assertEqual(labs['Lab 02']['session']['text'], 'Walk-in · 1 user')

    def test_card_renders_bar_legend_session_and_lab_link(self):
        card = self.card_html(self.get(self.admin, 'pc_status'))
        self.assertIn('Live · 10s', card)
        self.assertIn('<b data-lu="ratio">3 / 5</b> in use · <span data-lu="pct">60</span>%', card)
        self.assertIn('data-seg="blocked" style="flex-grow:0" title="0 blocked" hidden', card)  # 0: omitted
        self.assertIn('title="3 in use"', card)
        self.assertIn('<span data-lu-count="blocked">0</span> blocked', card)           # legend keeps zeros
        self.assertIn(f'href="{reverse("pc_status")}?lab={self.lab.pk}#pc-list"', card)
        self.assertIn('+2 not on roster', card)
        self.assertIn('View all laboratories →</a>', self.get(self.admin, 'pc_status').content.decode())

    def test_no_student_names_or_ids_in_the_card_or_the_api(self):
        card = self.card_html(self.get(self.admin, 'pc_status'))
        api = json.dumps(self.get(self.admin, 'pc_status_api').json()['summary'], ensure_ascii=False)
        for secret in ('Zed', 'Student', 'S-100', 'S-999', 'S-555', 'Guest Gary', 'GUEST', 'zed@x.test'):
            self.assertNotIn(secret, card)
            self.assertNotIn(secret, api)

    def test_incharge_sees_only_their_own_lab(self):
        for params in ({}, {'lab': self.lab.pk}):                      # a tampered ?lab= is ignored
            page = self.get(self.incharge, 'pc_status', **params)
            self.assertEqual([r['name'] for r in page.context['lab_usage']], ['Lab 02'])
            api = self.get(self.incharge, 'pc_status_api', **params).json()
            self.assertEqual([r['name'] for r in api['summary']['labs']], ['Lab 02'])
            self.assertEqual(api['summary']['labs'], json.loads(json.dumps(as_json(page.context['lab_usage']))))
            self.assertNotIn('Lab 01', self.card_html(page))
            self.assertNotIn('<div class="ld-usage-list-footer">', page.content.decode())   # Manage Labs is admin-only
