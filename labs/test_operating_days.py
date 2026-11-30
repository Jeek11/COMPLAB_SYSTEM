"""Configurable laboratory operating days (labs.operating_schedule).

Covers: the shared open/closed rule (days + hours + timezone, inclusive
boundaries), the Add/Edit Laboratory form (Mon–Fri default for new labs,
server-side validation, existing labs never silently closed), the data
migration backfill, the warning when a day is closed under existing
bookings, PC check-in / lock-screen info / PC Power Status pill / auto-lock,
the authorized Override and Manual Unlock exceptions, and utilization
capacity on the dashboard, analytics, reports and exports."""
from datetime import date, datetime, time, timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from labs import operating_schedule as sched
from labs.forms import LabForm, PCForm
from labs.models import PC, Lab
from notifications.models import Notification
from scheduling.models import ClassRoster, Session, SessionCheckIn

User = get_user_model()
SECRET = 'test-agent-secret-1234567890'
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
WEEKDAYS = 'mon,tue,wed,thu,fri'


def next_monday(min_days=7):
    d = timezone.localdate() + timedelta(days=min_days)
    return d + timedelta(days=(7 - d.weekday()) % 7)


def aware(d, t):
    return timezone.make_aware(datetime.combine(d, t), timezone.get_current_timezone())


def today_key():
    return sched.DAY_KEYS[timezone.localdate().weekday()]


def all_days_except_today():
    return ','.join(k for k in sched.DAY_KEYS if k != today_key())


# ---------------------------------------------------------------------------
# The shared rule
# ---------------------------------------------------------------------------
class OperatingScheduleServiceTests(SimpleTestCase):
    MON = date(2026, 11, 30)  # a Monday
    SAT = MON + timedelta(days=5)
    SUN = MON + timedelta(days=6)

    def lab(self, days=WEEKDAYS, opening=time(7), closing=time(21)):
        return Lab(name='Svc Lab', operating_days=days, opening_time=opening, closing_time=closing)

    def test_parse_and_normalize(self):
        self.assertEqual(sched.parse_days('sat, MON,xyz,mon'), ['mon', 'sat'])
        self.assertEqual(sched.normalize_days(['sun', 'fri', 'mon']), 'mon,fri,sun')
        self.assertEqual(sched.parse_days(''), [])
        self.assertEqual(sched.parse_days(None), [])

    def test_labels(self):
        self.assertEqual(sched.days_label(WEEKDAYS), 'Mon–Fri')
        self.assertEqual(sched.days_label(sched.ALL_DAYS), 'Every day')
        self.assertEqual(sched.days_label('mon,wed,fri'), 'Mon, Wed, Fri')
        self.assertEqual(sched.days_label('mon,tue,wed,thu,fri,sat'), 'Mon–Sat')
        self.assertEqual(sched.days_label(''), 'No operating days')
        self.assertEqual(sched.schedule_label(self.lab()), 'Mon–Fri · 7:00 AM–9:00 PM')

    def test_open_on_operating_day_within_hours_inclusive_boundaries(self):
        lab = self.lab()
        self.assertTrue(sched.is_lab_open(lab, aware(self.MON, time(12))))
        self.assertTrue(sched.is_lab_open(lab, aware(self.MON, time(7))))       # exactly opening
        self.assertTrue(sched.is_lab_open(lab, aware(self.MON, time(21))))      # exactly closing
        self.assertFalse(sched.is_lab_open(lab, aware(self.MON, time(6, 59))))
        self.assertFalse(sched.is_lab_open(lab, aware(self.MON, time(21, 1))))

    def test_closed_on_weekend_unless_enabled(self):
        self.assertFalse(sched.is_lab_open(self.lab(), aware(self.SAT, time(12))))
        self.assertFalse(sched.is_lab_open(self.lab(), aware(self.SUN, time(12))))
        weekend = self.lab(days=WEEKDAYS + ',sat,sun')
        self.assertTrue(sched.is_lab_open(weekend, aware(self.SAT, time(12))))
        self.assertTrue(sched.is_lab_open(weekend, aware(self.SUN, time(12))))

    def test_uses_local_date_of_django_timezone(self):
        # 23:30 UTC on Friday is already Saturday in Asia/Manila (UTC+8).
        from datetime import timezone as dt_tz
        with self.settings(TIME_ZONE='Asia/Manila'):
            fri_late_utc = datetime(2026, 12, 4, 23, 30, tzinfo=dt_tz.utc)
            self.assertEqual(timezone.localtime(fri_late_utc).weekday(), 5)
            lab = self.lab(opening=time(0), closing=time(23, 59))
            self.assertFalse(sched.is_lab_open(lab, fri_late_utc))
            self.assertIn('Saturday', sched.closed_reason(lab, fri_late_utc))

    def test_closed_day_error_and_closed_days_in(self):
        lab = self.lab()
        self.assertEqual(sched.closed_day_error(lab, self.SAT), sched.CLOSED_DAY_MESSAGE)
        self.assertIsNone(sched.closed_day_error(lab, self.MON))
        self.assertEqual(sched.closed_days_in(lab, 'mon,sat,sun'), ['sat', 'sun'])

    def test_operating_day_count_matches_brute_force(self):
        for days in (WEEKDAYS, sched.ALL_DAYS, 'sat', 'mon,thu,sun', ''):
            lab = self.lab(days=days)
            for start_offset in range(7):
                for length in (1, 3, 7, 10, 31):
                    a = self.MON + timedelta(days=start_offset)
                    b = a + timedelta(days=length - 1)
                    expected = sum(1 for i in range(length)
                                   if lab.is_operating_day(a + timedelta(days=i)))
                    self.assertEqual(sched.operating_day_count(lab, a, b), expected, (days, a, b))
        self.assertEqual(sched.operating_day_count(self.lab(), self.MON, self.MON - timedelta(days=1)), 0)

    def test_capacity_excludes_closed_days_and_handles_zero(self):
        week_end = self.MON + timedelta(days=6)
        self.assertEqual(sched.capacity_hours(self.lab(), self.MON, week_end), 14 * 5)
        self.assertEqual(sched.capacity_hours(self.lab(days=sched.ALL_DAYS), self.MON, week_end), 14 * 7)
        self.assertEqual(sched.capacity_hours(self.lab(days=''), self.MON, week_end), 0)
        self.assertEqual(sched.capacity_hours(self.lab(opening=time(9), closing=time(9)), self.MON, week_end), 0)
        self.assertEqual(sched.capacity_hours(self.lab(), self.SAT, self.SUN), 0)
        self.assertEqual(sched.utilization_pct(5, 0), 0)          # no division by zero
        self.assertEqual(sched.utilization_pct(7, 70), 10)
        labs = [self.lab(), self.lab(days=sched.ALL_DAYS, opening=time(8), closing=time(17))]
        self.assertEqual(sched.capacity_hours_on(labs, self.MON), 14 + 9)
        self.assertEqual(sched.capacity_hours_on(labs, self.SAT), 9)


# ---------------------------------------------------------------------------
# Manage Labs -> Add/Edit Laboratory
# ---------------------------------------------------------------------------
@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class LabFormOperatingDaysTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(email='od-admin@x.test', password='pw-12345678', role='admin',
                                             email_verified=True)
        cls.lab = Lab.objects.create(name='Existing Lab', opening_time=time(7), closing_time=time(21))
        cls.incharge = User.objects.create_user(email='od-ic@x.test', password='pw-12345678', role='incharge',
                                                assigned_lab=cls.lab, email_verified=True)

    def setUp(self):
        self.client.force_login(self.admin)

    def post_lab(self, url, days=None, marker=True, **extra):
        data = {'name': extra.get('name', 'Lab X'), 'location': 'Bldg A',
                'opening_time': '07:00', 'closing_time': '21:00'}
        if marker:
            data['operating_days_submitted'] = '1'
        if days is not None:
            data['operating_days'] = days
        return self.client.post(url, data, **MODAL)

    def test_programmatic_and_existing_labs_keep_every_day(self):
        self.assertEqual(self.lab.operating_days, sched.ALL_DAYS)

    def test_new_lab_form_defaults_to_monday_to_friday(self):
        form = LabForm()
        self.assertEqual(form.initial['operating_days'], ['mon', 'tue', 'wed', 'thu', 'fri'])
        body = self.client.get(reverse('lab_create')).content.decode()
        for key in ('mon', 'tue', 'wed', 'thu', 'fri'):
            self.assertRegex(body, rf'<input[^>]*value="{key}"[^>]*checked', key)
        for key in ('sat', 'sun'):
            self.assertNotRegex(body, rf'<input[^>]*value="{key}"[^>]*checked', key)
        self.assertIn('Operating days', body)
        self.assertIn('name="opening_time"', body)
        self.assertIn('name="closing_time"', body)

    def test_create_lab_saves_selected_days(self):
        r = self.post_lab(reverse('lab_create'), days=['mon', 'wed', 'sat'], name='Sat Lab')
        self.assertEqual(r.json().get('success'), True)
        self.assertEqual(Lab.objects.get(name='Sat Lab').operating_days, 'mon,wed,sat')

    def test_create_without_the_field_gets_weekday_default(self):
        r = self.post_lab(reverse('lab_create'), days=None, marker=False, name='Legacy Lab')
        self.assertEqual(r.json().get('success'), True)
        self.assertEqual(Lab.objects.get(name='Legacy Lab').operating_days, WEEKDAYS)

    def test_edit_without_the_field_does_not_close_existing_lab(self):
        self.post_lab(reverse('lab_update', args=[self.lab.pk]), days=None, marker=False, name='Existing Lab')
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.operating_days, sched.ALL_DAYS)

    def test_edit_form_shows_current_days(self):
        self.lab.operating_days = 'mon,sat'
        self.lab.save()
        self.assertEqual(LabForm(instance=self.lab).initial['operating_days'], ['mon', 'sat'])

    def test_admin_can_enable_weekend(self):
        Lab.objects.filter(pk=self.lab.pk).update(operating_days=WEEKDAYS)
        self.post_lab(reverse('lab_update', args=[self.lab.pk]), days=list(sched.DAY_KEYS), name='Existing Lab')
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.operating_days, sched.ALL_DAYS)

    def test_server_rejects_invalid_or_empty_days(self):
        r = self.post_lab(reverse('lab_update', args=[self.lab.pk]), days=['mon', 'funday'], name='Existing Lab')
        self.assertNotEqual(r.status_code, 302)
        self.assertIn('funday', r.content.decode())
        r = self.post_lab(reverse('lab_update', args=[self.lab.pk]), days=[], name='Existing Lab')
        self.assertIn('Select at least one operating day.', r.content.decode())
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.operating_days, sched.ALL_DAYS)

    def test_only_admin_can_change_operating_days(self):
        self.client.force_login(self.incharge)
        self.post_lab(reverse('lab_update', args=[self.lab.pk]), days=['mon'], name='Existing Lab')
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.operating_days, sched.ALL_DAYS)

    def test_lab_list_shows_schedule(self):
        Lab.objects.filter(pk=self.lab.pk).update(operating_days=WEEKDAYS)
        body = self.client.get(reverse('lab_list')).content.decode()
        self.assertInHTML('<dd title="Mon–Fri">Mon–Fri</dd>', body)
        self.assertInHTML('<dd>7:00 AM – 9:00 PM</dd>', body)

    def test_lab_cards_badge_long_names_and_actions(self):
        long_name = 'Advanced Computing, Networking and Multimedia Research Laboratory - North Wing Annex Room 4B'
        self.assertLessEqual(len(long_name), 100)   # Lab.name max_length
        long_incharge = User.objects.create_user(
            email='od-long@x.test', password='pw-12345678', role='incharge', email_verified=True,
            first_name='Maximiliano Alejandro Bartholomew', last_name='Dela Cruz-Villanueva Santiago')
        open_lab = Lab.objects.create(name=long_name, location='Room 301, Engineering Building',
                                      opening_time=time(0), closing_time=time(23, 59, 59))
        long_incharge.assigned_lab = open_lab
        long_incharge.save()
        Lab.objects.filter(pk=self.lab.pk).update(operating_days=all_days_except_today())
        PC.objects.create(lab=open_lab, pc_id='CARD-01', ip_address='192.0.2.91', status='online')
        r = self.client.get(reverse('lab_list'))
        body = r.content.decode()
        cards = {c['lab'].pk: c for c in r.context['lab_cards']}
        self.assertTrue(cards[open_lab.pk]['is_open'])
        self.assertFalse(cards[self.lab.pk]['is_open'])
        self.assertEqual(body.count('class="ml-open-badge is-open"'), 1)
        self.assertEqual(body.count('class="ml-open-badge is-closed"'), 1)
        # long values are present in full (CSS clamps/ellipsizes, tooltip keeps the full text)
        self.assertIn(f'title="{long_name}"', body)
        self.assertIn(f'title="{long_incharge.display_name}"', body)
        self.assertIn('Room 301, Engineering Building', body)
        # counts unchanged, every action still there for every card
        self.assertEqual((cards[open_lab.pk]['total'], cards[open_lab.pk]['online']), (1, 1))
        for lab in (open_lab, self.lab):
            self.assertIn(f'href="{reverse("pc_status")}?lab={lab.pk}" class="ml-btn">View PCs', body)
            self.assertIn(f'href="{reverse("lab_update", args=[lab.pk])}" class="ml-btn js-modal-link">Edit Lab', body)
            self.assertIn(f'href="{reverse("pc_create")}?lab={lab.pk}" class="ml-btn js-modal-link">Add PC', body)
            self.assertIn(f'action="{reverse("lab_delete", args=[lab.pk])}"', body)
        # the Edit Lab modal still opens with the operating-days section
        modal = self.client.get(reverse('lab_update', args=[open_lab.pk]), **MODAL)
        self.assertEqual(modal.status_code, 200)
        self.assertIn('id="id_operating_days"', modal.content.decode())

    def test_closing_a_day_warns_about_existing_bookings_without_cancelling(self):
        sat = next_monday() + timedelta(days=5)
        session = Session.objects.create(lab=self.lab, subject='Saturday class', date=sat,
                                         start_time=time(9), end_time=time(10), reservation_code='SATX01')
        roster = ClassRoster.objects.create(name='Sat roster', course_code='S1', lab=self.lab,
                                            approval_status='approved', schedule_days='sat',
                                            schedule_start_time=time(9), schedule_end_time=time(10),
                                            schedule_valid_from=sat, schedule_valid_until=sat)
        r = self.client.post(reverse('lab_update', args=[self.lab.pk]), {
            'name': 'Existing Lab', 'location': '', 'opening_time': '07:00', 'closing_time': '21:00',
            'operating_days_submitted': '1', 'operating_days': ['mon', 'tue', 'wed', 'thu', 'fri']})
        self.assertEqual(r.status_code, 302)
        text = ' '.join(str(m) for m in get_messages(r.wsgi_request))
        self.assertIn('1 upcoming approved reservation(s) now fall on a closed day', text)
        self.assertIn('Sat roster', text)
        self.assertIn('NOT cancelled', text)
        self.assertTrue(Session.objects.filter(pk=session.pk).exists())     # never auto-deleted
        roster.refresh_from_db()
        self.assertEqual((roster.schedule_days, roster.approval_status), ('sat', 'approved'))
        self.assertTrue(Notification.objects.filter(notification_type='reservation_conflict',
                                                    user=self.admin).exists())

    def test_no_warning_when_no_booking_is_affected(self):
        r = self.client.post(reverse('lab_update', args=[self.lab.pk]), {
            'name': 'Existing Lab', 'location': '', 'opening_time': '07:00', 'closing_time': '21:00',
            'operating_days_submitted': '1', 'operating_days': ['mon', 'tue', 'wed', 'thu', 'fri']})
        self.assertNotIn('closed day', ' '.join(str(m) for m in get_messages(r.wsgi_request)))


# ---------------------------------------------------------------------------
# Migration backfill
# ---------------------------------------------------------------------------
class OperatingDaysMigrationTests(TransactionTestCase):
    before = [('labs', '0028_maintenance_list_hidden')]
    after = [('labs', '0029_lab_operating_days')]

    def test_existing_labs_keep_all_seven_days(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        old_apps = executor.loader.project_state(self.before).apps
        OldLab = old_apps.get_model('labs', 'Lab')
        OldLab.objects.create(name='Pre-existing Lab', opening_time=time(7), closing_time=time(21))

        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(self.after)
        new_apps = executor.loader.project_state(self.after).apps
        lab = new_apps.get_model('labs', 'Lab').objects.get(name='Pre-existing Lab')
        self.assertEqual(lab.operating_days, sched.ALL_DAYS)
        self.assertEqual((lab.opening_time, lab.closing_time), (time(7), time(21)))

        # leave the database fully migrated for the rest of the suite
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())


# ---------------------------------------------------------------------------
# PC check-in, lock screen, PC Power Status, auto-lock, exceptions
# ---------------------------------------------------------------------------
@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   PC_AGENT_SHARED_SECRET=SECRET, PC_AGENT_PREVIOUS_SECRETS=[], CLOUD_SYNC_ROLE='edge')
@patch('labs.network.unlock_pc', return_value=(True, 'ok'))
class CheckInOperatingDayTests(TestCase):
    """The lab is made closed on TODAY's weekday (whatever day the suite
    runs), so these never depend on the real calendar day."""

    def setUp(self):
        self.lab = Lab.objects.create(name='Check Lab', opening_time=time(0), closing_time=time(23, 59, 59))
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC-01', ip_address='192.0.2.41', status='online')
        self.pc2 = PC.objects.create(lab=self.lab, pc_id='PC-02', ip_address='192.0.2.42', status='online')
        self.admin = User.objects.create_user(email='ci-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.instructor = User.objects.create_user(email='ci-inst@x.test', password='pw-12345678',
                                                   role='instructor', email_verified=True, id_number='INS-CI',
                                                   first_name='Ina', last_name='Structor')
        self.student = User.objects.create_user(email='ci-stu@x.test', password='pw-12345678', role='student',
                                                email_verified=True, id_number='STU-CI', first_name='Stu',
                                                last_name='Dent')
        self.session = Session.objects.create(
            lab=self.lab, instructor=self.instructor, requester_type='group', requester_name='Ina Structor',
            requester_id_number='INS-CI', reservation_code='CIDAY1', subject='Group work',
            date=timezone.localdate(), start_time=time(0), end_time=time(23, 59, 59), student_count=30)

    def close_today(self):
        Lab.objects.filter(pk=self.lab.pk).update(operating_days=all_days_except_today())
        self.lab.refresh_from_db()

    def login(self, pc=None):
        from labs.views import verify_reservation_and_check_in
        pc = pc or self.pc
        return verify_reservation_and_check_in(pc.ip_address, 'STU-CI', 'CIDAY1', pc=pc)

    def test_check_in_allowed_on_operating_day(self, _unlock):
        self.assertTrue(self.login()['ok'])

    def test_check_in_blocked_on_closed_day_and_pc_status_untouched(self, _unlock):
        self.close_today()
        result = self.login()
        self.assertFalse(result['ok'])
        self.assertIn(f'{self.lab.name} is closed today', result['error'])
        _unlock.assert_not_called()
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.current_user), ('online', None))   # automatic status untouched
        self.assertFalse(SessionCheckIn.objects.exists())

    def test_check_in_via_agent_api_blocked_on_closed_day(self, _unlock):
        self.close_today()
        r = self.client.post(reverse('pc_agent_login_api'), data={
            'secret': SECRET, 'id_number': 'STU-CI', 'reservation_code': 'CIDAY1',
        }, content_type='application/json', REMOTE_ADDR=self.pc.ip_address)
        self.assertFalse(r.json()['ok'])
        self.assertIn('closed today', r.json()['error'])

    def test_lock_screen_info_reports_closed_day(self, _unlock):
        url = reverse('pc_agent_info_api')
        r = self.client.get(url, {'secret': SECRET}, REMOTE_ADDR=self.pc.ip_address).json()
        self.assertTrue(r['lab_is_open'])
        self.assertEqual(r['lab_closed_reason'], '')
        self.close_today()
        r = self.client.get(url, {'secret': SECRET}, REMOTE_ADDR=self.pc.ip_address).json()
        self.assertFalse(r['lab_is_open'])
        self.assertTrue(r['lab_closed_reason'].startswith('Closed on '))
        self.assertEqual(r['lab_hours'], '12:00 AM–11:59 PM')

    def test_pc_power_status_page_marks_closed_lab(self, _unlock):
        self.client.force_login(self.admin)
        r = self.client.get(reverse('pc_status'))
        self.assertNotIn(self.lab.pk, r.context['closed_lab_ids'])
        self.close_today()
        r = self.client.get(reverse('pc_status'))
        self.assertIn(self.lab.pk, r.context['closed_lab_ids'])

    def test_override_check_in_is_an_authorized_logged_exception(self, _unlock):
        self.close_today()
        self.client.force_login(self.admin)
        self.client.post(reverse('override_checkin'), {
            'pc': self.pc.pk, 'student_id': self.student.pk, 'lab': self.lab.pk, 'duration_minutes': '60'})
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.current_user), ('in_use', self.student))
        log = ActivityLog.objects.filter(action='pc_unlock', pc=self.pc).latest('created_at')
        self.assertIn('authorized exception', log.details)
        self.assertIn('was closed (Closed on', log.details)

    def test_manual_unlock_is_an_authorized_logged_exception(self, _unlock):
        self.close_today()
        self.client.force_login(self.admin)
        self.client.post(reverse('manual_unlock'), {
            'pc': self.pc2.pk, 'guest_name': 'Visiting Guest', 'lab': self.lab.pk, 'duration_minutes': '60'})
        self.pc2.refresh_from_db()
        self.assertEqual(self.pc2.current_guest_name, 'Visiting Guest')
        log = ActivityLog.objects.filter(action='pc_unlock', pc=self.pc2).latest('created_at')
        self.assertIn('authorized exception', log.details)

    def test_override_on_open_day_has_no_exception_note(self, _unlock):
        self.client.force_login(self.admin)
        self.client.post(reverse('override_checkin'), {
            'pc': self.pc.pk, 'student_id': self.student.pk, 'lab': self.lab.pk, 'duration_minutes': '60'})
        log = ActivityLog.objects.filter(action='pc_unlock', pc=self.pc).latest('created_at')
        self.assertNotIn('authorized exception', log.details)


@override_settings(PC_AGENT_SHARED_SECRET=SECRET, CLOUD_SYNC_ROLE='edge')
class AutoLockOperatingDayTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='al-stu@x.test', password='pw-12345678', role='student',
                                             email_verified=True, id_number='AL-1')

    def busy_pc(self, lab, pc_id):
        return PC.objects.create(lab=lab, pc_id=pc_id, ip_address=f'192.0.2.{60 + len(pc_id)}',
                                 status='in_use', current_user=self.user)

    @patch('labs.network.lock_pc', return_value=(True, 'ok'))
    def test_closed_day_session_is_not_cut_off_before_closing_time(self, lock):
        from labs.network import auto_lock_after_hours
        lab = Lab.objects.create(name='Continuity Lab', opening_time=time(0), closing_time=time(23, 59, 59),
                                 operating_days=all_days_except_today())
        self.busy_pc(lab, 'PC-A')
        self.assertEqual(auto_lock_after_hours(), 0)
        lock.assert_not_called()

    @patch('labs.network.lock_pc', return_value=(True, 'ok'))
    def test_after_closing_time_still_locks(self, lock):
        from labs.network import auto_lock_after_hours
        lab = Lab.objects.create(name='Closing Lab', opening_time=time(0), closing_time=time(0))
        self.busy_pc(lab, 'PC-B')
        self.assertEqual(auto_lock_after_hours(), 1)


class PCPowerStatusStaysAutomaticTests(SimpleTestCase):
    def test_pc_form_has_no_manual_status_or_condition_fields(self):
        self.assertEqual(list(PCForm().fields), ['lab', 'pc_id', 'ip_address'])

    def test_lab_form_only_adds_operating_days(self):
        self.assertEqual(list(LabForm().fields),
                         ['name', 'location', 'operating_days', 'opening_time', 'closing_time',
                          'operating_days_submitted'])


# ---------------------------------------------------------------------------
# Utilization: dashboard, analytics, report + exports
# ---------------------------------------------------------------------------
@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class UtilizationCapacityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(email='ut-admin@x.test', password='pw-12345678', role='admin',
                                             email_verified=True)
        # A: Mon–Fri, 14 h/day -> 70 h/week.  B: every day, 9 h/day -> 63 h/week.
        cls.lab_a = Lab.objects.create(name='Util A', opening_time=time(7), closing_time=time(21),
                                       operating_days=WEEKDAYS)
        cls.lab_b = Lab.objects.create(name='Util B', opening_time=time(8), closing_time=time(17))
        cls.lab_zero = Lab.objects.create(name='Util Zero', opening_time=time(8), closing_time=time(17),
                                          operating_days='')
        cls.mon = next_monday(min_days=14)
        cls.sun = cls.mon + timedelta(days=6)
        Session.objects.create(lab=cls.lab_a, subject='A Monday', date=cls.mon, start_time=time(8),
                               end_time=time(15), reservation_code='UTA001')          # 7 h
        Session.objects.create(lab=cls.lab_b, subject='B Saturday', date=cls.mon + timedelta(days=5),
                               start_time=time(8), end_time=time(17), reservation_code='UTB001')  # 9 h
        Session.objects.create(lab=cls.lab_zero, subject='Zero day', date=cls.mon, start_time=time(8),
                               end_time=time(9), reservation_code='UTZ001')

    def setUp(self):
        self.client.force_login(self.admin)

    def params(self):
        return {'date_from': self.mon.isoformat(), 'date_to': self.sun.isoformat()}

    def test_report_capacity_counts_only_operating_days(self):
        rows = {r['lab'].name: r for r in
                self.client.get(reverse('report_lab_utilization'), self.params()).context['rows']}
        self.assertEqual(rows['Util A']['capacity_hours'], 70.0)
        self.assertEqual(rows['Util A']['utilization_pct'], 10.0)
        self.assertEqual(rows['Util B']['capacity_hours'], 63.0)
        self.assertEqual(rows['Util B']['utilization_pct'], round(9 / 63 * 100, 1))
        self.assertEqual(rows['Util Zero']['capacity_hours'], 0)
        self.assertEqual(rows['Util Zero']['utilization_pct'], 0)

    def test_report_respects_range_weekend_only(self):
        params = {'date_from': (self.mon + timedelta(days=5)).isoformat(), 'date_to': self.sun.isoformat()}
        rows = {r['lab'].name: r for r in
                self.client.get(reverse('report_lab_utilization'), params).context['rows']}
        self.assertEqual(rows['Util A']['capacity_hours'], 0)        # closed on weekends
        self.assertEqual(rows['Util B']['capacity_hours'], 18.0)

    def test_excel_export_uses_same_capacity(self):
        from openpyxl import load_workbook
        r = self.client.get(reverse('report_lab_utilization_export'), {**self.params(), 'format': 'excel'})
        values = [v for row in load_workbook(BytesIO(r.content)).active.iter_rows(values_only=True) for v in row]
        self.assertIn(70.0, values)
        self.assertIn(63.0, values)
        self.assertIn('10.0%', values)
        pdf = self.client.get(reverse('report_lab_utilization_export'), {**self.params(), 'format': 'pdf'})
        self.assertTrue(pdf.content.startswith(b'%PDF'))

    def test_analytics_matches_report(self):
        r = self.client.get(reverse('analytics'), {**self.params(), 'range': 'custom'})
        pct = {row['lab'].name: row['pct'] for row in r.context['utilization_rows']}
        self.assertEqual(pct['Util A'], 10)
        self.assertEqual(pct['Util B'], round(9 / 63 * 100))
        self.assertEqual(pct['Util Zero'], 0)

    def test_dashboard_weekly_capacity_uses_operating_days(self):
        import json
        # Current week, so it lands in the dashboard's "Week 4" bucket and its daily chart.
        Session.objects.all().delete()
        Lab.objects.exclude(pk=self.lab_a.pk).delete()
        today = timezone.localdate()
        week_mon = today - timedelta(days=today.weekday())
        Session.objects.create(lab=self.lab_a, subject='This Monday', date=week_mon, start_time=time(8),
                               end_time=time(15), reservation_code='DSH001')       # 7 of 70 h
        Session.objects.create(lab=self.lab_a, subject='This Saturday (closed)', date=week_mon + timedelta(days=5),
                               start_time=time(8), end_time=time(9), reservation_code='DSH002')
        ctx = self.client.get(reverse('admin_dashboard')).context
        monthly = json.loads(ctx['monthly_util_data'])
        self.assertEqual(monthly[-1], round(8 / 70 * 100))      # 7-day assumption would give round(8/98*100)
        daily = json.loads(ctx['lab_usage_data'])
        self.assertEqual(daily[0], 50)                         # Monday: 7 of 14 h
        self.assertEqual(daily[5], 0)                          # Saturday: closed, no capacity, no crash
