"""Notification audit regression tests (Admin / Lab In-Charge / Instructor).

Root causes covered:
  * Admin's Notifications & Alerts page and dashboard widget listed EVERY
    user's copy of an event (one row per recipient), so one event showed
    2-3 times; the In-Charge dashboard listed all labs' / all users' alerts.
  * Concurrent PC status checks and reminder ticks could each create the
    same notification.
  * No stable event identity, so a retried/replayed event created new rows.
"""
import threading
from datetime import date, time, timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from labs.models import Lab, PC
from notifications import services
from notifications.models import Notification
from scheduling.models import Session, SessionRequest

User = get_user_model()
NO_KICK = mock.patch('notifications.email_queue._kick_worker', lambda: None)


def _users(lab_a, lab_b):
    mk = User.objects.create_user
    return dict(
        admin1=mk(email='a1@x.test', password='pw-12345678', role='admin', email_verified=True),
        admin2=mk(email='a2@x.test', password='pw-12345678', role='admin', email_verified=True),
        inch_a=mk(email='ia@x.test', password='pw-12345678', role='incharge', assigned_lab=lab_a, email_verified=True),
        inch_b=mk(email='ib@x.test', password='pw-12345678', role='incharge', assigned_lab=lab_b, email_verified=True),
        inst=mk(email='in@x.test', password='pw-12345678', role='instructor', email_verified=True),
        inst2=mk(email='in2@x.test', password='pw-12345678', role='instructor', email_verified=True),
    )


class Fixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab_a = Lab.objects.create(name='Lab A', opening_time=time(7), closing_time=time(21))
        cls.lab_b = Lab.objects.create(name='Lab B', opening_time=time(7), closing_time=time(21))
        cls.u = _users(cls.lab_a, cls.lab_b)
        cls.pc = PC.objects.create(lab=cls.lab_a, pc_id='A-01', ip_address='10.0.0.1', status='online')

    def make_request(self, subject='Prog 1', lab=None, who=None):
        return SessionRequest.objects.create(
            lab=lab or self.lab_a, instructor=who or self.u['inst'], subject=subject,
            date=date.today() + timedelta(days=3), start_time=time(9), end_time=time(10),
            requester_name='In Structor',
        )

    def rows(self, user, ntype=None):
        qs = Notification.objects.filter(user=user)
        return qs.filter(notification_type=ntype) if ntype else qs


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class RecipientsAndDedupeTests(Fixture):
    def test_lab_event_reaches_admins_and_that_labs_incharge_only(self):
        services.notify_pc_offline(self.pc)
        for name in ('admin1', 'admin2', 'inch_a'):
            self.assertEqual(self.rows(self.u[name], 'pc_offline').count(), 1, name)
        for name in ('inch_b', 'inst', 'inst2'):
            self.assertEqual(self.rows(self.u[name], 'pc_offline').count(), 0, name)

    def test_instructor_events_go_to_that_instructor_only(self):
        req = self.make_request()
        services.notify_reservation_approved(req, 'ABC123')
        self.assertEqual(self.rows(self.u['inst'], 'reservation_approved').count(), 1)
        self.assertEqual(Notification.objects.filter(notification_type='reservation_approved').count(), 1)

    def test_failed_login_alert_is_admin_only(self):
        services.notify_failed_login('x@x.test', 5)
        self.assertEqual(set(Notification.objects.values_list('user__email', flat=True)), {'a1@x.test', 'a2@x.test'})

    def test_repeated_processing_of_the_same_event_creates_one_row_per_recipient(self):
        req = self.make_request()
        for _ in range(3):  # retry / replayed cloud verdict / double call
            services.notify_reservation_submitted(req)
            services.notify_reservation_approved(req, 'ABC123')
            services.notify_reservation_declined(req)
        self.assertEqual(self.rows(self.u['admin1'], 'reservation_submitted').count(), 1)
        self.assertEqual(self.rows(self.u['inch_a'], 'reservation_submitted').count(), 1)
        self.assertEqual(self.rows(self.u['inst'], 'reservation_approved').count(), 1)
        self.assertEqual(self.rows(self.u['inst'], 'reservation_declined').count(), 1)

    def test_different_events_with_identical_text_are_all_kept(self):
        r1, r2 = self.make_request('Same'), self.make_request('Same')
        services.notify_reservation_submitted(r1)
        services.notify_reservation_submitted(r2)
        rows = self.rows(self.u['admin1'], 'reservation_submitted')
        self.assertEqual(rows.count(), 2)
        self.assertEqual(len(set(rows.values_list('title', 'message'))), 1)  # same text, two events

    def test_legitimately_repeating_events_are_not_suppressed(self):
        services.notify_pc_offline(self.pc)
        services.notify_pc_online(self.pc)
        services.notify_pc_offline(self.pc)  # really went offline again
        self.assertEqual(self.rows(self.u['admin1'], 'pc_offline').count(), 2)

    def test_duplicate_event_does_not_queue_a_second_email(self):
        from notifications.models import QueuedEmail
        req = self.make_request()
        with NO_KICK:
            for _ in range(3):  # same event processed three times
                services.notify_reservation_submitted(req)
                services.notify_reservation_approved(req, 'ABC123')
        for email in ('a1@x.test', 'a2@x.test', 'ia@x.test'):
            self.assertEqual(QueuedEmail.objects.filter(recipient=email).count(), 1, email)
        # instructor: one branded reservation-code email, no plain duplicate
        self.assertEqual(QueuedEmail.objects.filter(recipient='in@x.test').count(), 1)

    def test_compose_broadcast_reaches_each_recipient_once_and_not_the_sender(self):
        self.client.force_login(self.u['admin1'])
        self.client.post(reverse('notification_compose'), {
            'notification_type': 'system_announcement', 'target_audience': 'all',
            'announcement_text': 'Lab closed Friday',
        })
        counts = {n: self.rows(self.u[n], 'system_announcement').count() for n in self.u}
        self.assertEqual(counts.pop('admin1'), 0)
        self.assertTrue(all(c == 1 for c in counts.values()), counts)


class FeedPageTests(Fixture):
    def setUp(self):
        services.notify_pc_offline(self.pc)                                  # admins + inch_a
        services.notify_failed_login('x@x.test', 5)                          # admins
        services.notify_reservation_approved(self.make_request(), 'SECRET1')  # inst
        services.notify_pc_offline(PC.objects.create(lab=self.lab_b, pc_id='B-01', status='online'))  # admins + inch_b

    def _page(self, user, name):
        self.client.force_login(user)
        return self.client.get(reverse(name))

    def test_admin_alerts_page_shows_each_event_once_and_only_own_rows(self):
        response = self._page(self.u['admin1'], 'alerts')
        alerts = list(response.context['alerts'])
        self.assertEqual(len(alerts), 3)  # 2x pc_offline (two labs) + failed login
        self.assertTrue(all(n.user_id == self.u['admin1'].pk for n in alerts))
        self.assertEqual(len({n.pk for n in alerts}), len(alerts))
        self.assertNotContains(response, 'SECRET1')

    def test_admin_dashboard_widget_is_own_inbox(self):
        response = self._page(self.u['admin1'], 'admin_dashboard')
        recent = response.context['recent_alerts']
        self.assertEqual(len(recent), 3)
        self.assertTrue(all(n.user_id == self.u['admin1'].pk for n in recent))

    def test_incharge_sees_only_own_lab_alerts_on_dashboard_and_alerts_page(self):
        for name in ('incharge_dashboard', 'alerts'):
            response = self._page(self.u['inch_a'], name)
            items = list(response.context['recent_alerts' if name == 'incharge_dashboard' else 'alerts'])
            self.assertEqual([n.title for n in items], ['A-01 is offline'], name)
            self.assertNotContains(response, 'B-01')
            self.assertNotContains(response, 'failed login')
            self.assertNotContains(response, 'SECRET1')

    def test_instructor_sees_only_own(self):
        response = self._page(self.u['inst'], 'inst_alerts')
        self.assertContains(response, 'SECRET1')
        self.assertNotContains(response, 'is offline')
        dash = self._page(self.u['inst'], 'instructor_dashboard').context['notifications']
        self.assertEqual([n.notification_type for n in dash], ['reservation_approved'])
        response = self._page(self.u['inst2'], 'inst_alerts')
        self.assertNotContains(response, 'SECRET1')

    def test_badge_and_page_counts_match_and_read_actions_work(self):
        admin = self.u['admin1']
        response = self._page(admin, 'alerts')
        self.assertEqual(response.context['unread_notifications_count'], 3)
        self.assertEqual(response.context['stats']['unread'], 3)
        self.assertEqual(response.context['stats']['total'], 3)
        first = Notification.objects.filter(user=admin).first()
        self.client.post(reverse('mark_read', args=[first.pk]))
        self.assertEqual(self._page(admin, 'alerts').context['unread_notifications_count'], 2)
        self.client.post(reverse('mark_all_read'))
        response = self._page(admin, 'alerts')
        self.assertEqual(response.context['unread_notifications_count'], 0)
        self.assertEqual(response.context['stats']['unread'], 0)
        # other users' unread state untouched
        self.assertEqual(self.rows(self.u['admin2']).filter(read=False).count(), 3)

    def test_cannot_read_or_change_another_users_notification(self):
        other = Notification.objects.filter(user=self.u['inst']).first()
        for user in (self.u['admin1'], self.u['inch_a'], self.u['inst2']):
            self.client.force_login(user)
            for name in ('mark_read', 'mark_unread', 'toggle_pin'):
                self.assertEqual(self.client.post(reverse(name, args=[other.pk])).status_code, 404)
        other.refresh_from_db()
        self.assertFalse(other.read)
        self.assertFalse(other.pinned)

    def test_refreshing_and_polling_never_create_or_duplicate_rows(self):
        before = Notification.objects.count()
        self.client.force_login(self.u['admin1'])
        for _ in range(3):
            self.client.get(reverse('alerts'))
            self.client.get(reverse('admin_dashboard'))
            self.client.get(reverse('pc_status_api'))
        self.assertEqual(Notification.objects.count(), before)

    def test_deleted_lab_target_is_handled(self):
        Lab.objects.filter(pk=self.lab_b.pk).delete()  # notification.lab -> NULL
        self.assertEqual(self._page(self.u['admin1'], 'alerts').status_code, 200)

    def test_ordering_is_stable_for_identical_timestamps(self):
        admin = self.u['admin1']
        stamp = timezone.now()
        Notification.objects.filter(user=admin).update(created_at=stamp)
        orders = {tuple(n.pk for n in self._page(admin, 'alerts').context['alerts']) for _ in range(3)}
        self.assertEqual(len(orders), 1)
        expected = sorted(Notification.objects.filter(user=admin).values_list('pk', flat=True), reverse=True)
        self.assertEqual(list(orders.pop()), expected)


class PcTransitionRaceTests(Fixture):
    def test_two_checkers_with_the_same_stale_snapshot_notify_once(self):
        from labs.network import refresh_pc_statuses
        snapshot_1 = [PC.objects.get(pk=self.pc.pk)]
        snapshot_2 = [PC.objects.get(pk=self.pc.pk)]  # read before either saved
        with mock.patch('labs.network.check_pc', side_effect=lambda pc: (pc, False)):
            refresh_pc_statuses(snapshot_1)   # background checker
            refresh_pc_statuses(snapshot_2)   # "Refresh" click / 2nd process
        self.assertEqual(self.rows(self.u['admin1'], 'pc_offline').count(), 1)
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'offline')

    def test_checker_does_not_overwrite_a_change_made_while_pinging(self):
        from labs.network import refresh_pc_statuses
        stale = [PC.objects.get(pk=self.pc.pk)]
        PC.objects.filter(pk=self.pc.pk).update(status='in_use')  # student checked in meanwhile
        with mock.patch('labs.network.check_pc', side_effect=lambda pc: (pc, False)):
            refresh_pc_statuses(stale)
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'in_use')
        self.assertFalse(Notification.objects.filter(notification_type='pc_offline').exists())


class ReminderClaimTests(Fixture):
    def _session(self, **extra):
        start = timezone.localtime() + timedelta(minutes=12)
        return Session.objects.create(
            lab=self.lab_a, instructor=self.u['inst'], subject='Soon', date=start.date(),
            start_time=start.time().replace(microsecond=0), end_time=(start + timedelta(hours=1)).time(),
            reservation_code='RMD001', **extra,
        )

    def test_overlapping_reminder_ticks_send_once(self):
        from notifications import reminders
        if (timezone.localtime() + timedelta(minutes=16)).date() != timezone.localdate():
            self.skipTest('reminder window crosses midnight')
        self._session()
        real = services.notify_session_starting_soon
        calls = []

        def second_worker_runs_meanwhile(session):
            calls.append(session.pk)
            if len(calls) == 1:
                reminders.check_upcoming_sessions()  # another process' tick, mid-send
            real(session)

        with mock.patch.object(services, 'notify_session_starting_soon', side_effect=second_worker_runs_meanwhile):
            reminders.check_upcoming_sessions()
            reminders.check_upcoming_sessions()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.rows(self.u['inst'], 'session_reminder').count(), 1)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class ConcurrentNotifyTests(TransactionTestCase):
    """Real threads racing on the database unique constraint."""

    def test_parallel_calls_for_one_event_create_one_row_per_recipient(self):
        if connection.vendor == 'sqlite':
            self.skipTest('needs a server database for real concurrency')
        lab_a = Lab.objects.create(name='Lab A')
        lab_b = Lab.objects.create(name='Lab B')
        users = _users(lab_a, lab_b)
        req = SessionRequest.objects.create(
            lab=lab_a, instructor=users['inst'], subject='Race', date=date.today() + timedelta(days=2),
            start_time=time(9), end_time=time(10),
        )
        barrier = threading.Barrier(4)
        errors = []

        def worker():
            from django.db import connections
            try:
                barrier.wait()
                services.notify_reservation_submitted(SessionRequest.objects.get(pk=req.pk))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                connections.close_all()

        with NO_KICK:
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(errors, [])
        for name in ('admin1', 'admin2', 'inch_a'):
            self.assertEqual(Notification.objects.filter(
                user=users[name], notification_type='reservation_submitted').count(), 1, name)


class DuplicateReportCommandTests(Fixture):
    def test_report_is_read_only(self):
        services.notify_pc_offline(self.pc)
        services.notify_pc_offline(self.pc)  # historical-style pair, no event key
        before = list(Notification.objects.values_list('pk', 'read'))
        out = StringIO()
        call_command('report_duplicate_notifications', stdout=out)
        self.assertIn('DRY RUN', out.getvalue())
        self.assertIn('3 possible extra row(s)', out.getvalue())  # admin1, admin2, inch_a
        self.assertEqual(list(Notification.objects.values_list('pk', 'read')), before)
