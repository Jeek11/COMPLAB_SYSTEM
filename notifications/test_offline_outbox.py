"""Offline-then-online email delivery.

Run with: python manage.py test notifications.test_offline_outbox

Scenario: the Internet is down while an admin adds a user. The account is
created, the email is stored in the outbox, and it is sent exactly once when
the Internet comes back.
"""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.views import send_student_welcome_email
from notifications.email_queue import queue_email, send_due_emails
from notifications.models import QueuedEmail

User = get_user_model()
SEND = 'notifications.email_queue.EmailMultiAlternatives.send'


def make_due():
    """Skip the retry waiting time (15s..10min) so the test need not sleep."""
    QueuedEmail.objects.filter(status='pending').update(next_attempt_at=timezone.now() - timedelta(seconds=1))


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    EMAIL_KICK_ON_QUEUE=False,  # tests drive the worker by hand
)
class OfflineOutboxTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            email='admin@example.invalid', password='testpass', role='admin',
            email_verified=True,
        )

    def go_offline_then_online(self, expected_subject):
        """Shared checks: offline -> pending, online -> sent once."""
        self.assertEqual(QueuedEmail.objects.count(), 1)
        job = QueuedEmail.objects.get()
        self.assertEqual(job.status, 'pending')
        self.assertEqual(len(mail.outbox), 0)

        # Still offline: worker retries, nothing is lost or sent.
        with patch(SEND, side_effect=OSError('Network is unreachable')):
            for _ in range(3):
                make_due()
                self.assertEqual(send_due_emails(), (0, 1))
        job.refresh_from_db()
        self.assertEqual(job.status, 'pending')
        self.assertEqual(job.attempts, 3)
        self.assertIn('unreachable', job.last_error)
        self.assertEqual(len(mail.outbox), 0)

        # Internet is back: delivered, exactly once.
        make_due()
        self.assertEqual(send_due_emails(), (1, 0))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, expected_subject)
        job.refresh_from_db()
        self.assertEqual(job.status, 'sent')

        # More worker runs never resend it.
        make_due()
        self.assertEqual(send_due_emails(), (0, 0))
        self.assertEqual(len(mail.outbox), 1)

    def test_add_instructor_offline_sends_one_verification_email_later(self):
        self.client.force_login(self.admin)
        with patch(SEND, side_effect=OSError('Network is unreachable')):
            response = self.client.post(reverse('user_create'), {
                'first_name': 'Ina', 'last_name': 'Instructor',
                'email': 'ina@example.invalid', 'id_number': 'INS-1',
                'role': 'instructor', 'password1': 'S0me-Strong-Pass!',
                'password2': 'S0me-Strong-Pass!',
            })
        self.assertTrue(User.objects.filter(email='ina@example.invalid').exists(),
                        getattr(getattr(response, 'context', None), 'get', lambda k: None)('form'))
        self.assertEqual(response.status_code, 302)  # no crash while offline
        self.go_offline_then_online('Verify your email · CompuLab')

    def test_add_student_offline_sends_one_welcome_email_later(self):
        student = User.objects.create(
            email='stu@example.invalid', id_number='S-1', role='student',
        )
        send_student_welcome_email(student)
        send_student_welcome_email(student)  # accidental double call
        self.go_offline_then_online('Welcome to CompuLab · CompuLab')

    def test_online_email_is_delivered_by_worker_without_loss(self):
        queue_email(recipient='x@example.invalid', subject='Hi', text_body='Body')
        self.assertEqual(send_due_emails(), (1, 0))
        self.assertEqual(len(mail.outbox), 1)

    def test_same_dedupe_key_is_queued_once(self):
        for _ in range(3):
            queue_email(recipient='x@example.invalid', subject='Hi',
                        text_body='Body', dedupe_key='event:1')
        self.assertEqual(QueuedEmail.objects.count(), 1)

    def test_no_recipient_is_ignored(self):
        self.assertFalse(queue_email(recipient='', subject='Hi', text_body='Body'))
        self.assertEqual(QueuedEmail.objects.count(), 0)

    def test_forgot_password_offline_does_not_crash_and_sends_later(self):
        user = User.objects.create_user(
            email='forgot@example.invalid', password='old-pass-123', role='instructor',
            email_verified=True, id_number='INS-2',
        )
        with patch(SEND, side_effect=OSError('Network is unreachable')):
            response = self.client.post(reverse('password_reset'), {'email': user.email})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(QueuedEmail.objects.filter(recipient=user.email).count(), 1)
        make_due()
        self.assertEqual(send_due_emails(), (1, 0))
        self.assertEqual(len(mail.outbox), 1)


class InServerWorkerTests(TestCase):
    """The worker that starts together with runserver/waitress."""

    def setUp(self):
        from notifications import email_queue
        self.eq = email_queue
        self.eq._worker_stop.set()      # make sure no earlier thread keeps running
        self.eq._worker_started = False
        self.addCleanup(self._stop_worker)

    def _stop_worker(self):
        self.eq._worker_stop.set()
        self.eq._worker_started = False

    def test_worker_thread_calls_send_due_emails_repeatedly(self):
        import threading
        ticks = threading.Event()
        calls = []

        def fake_send(**kwargs):
            calls.append(kwargs)
            if len(calls) >= 2:
                ticks.set()
            return (0, 0)

        with patch.object(self.eq, 'send_due_emails', fake_send):
            self.assertTrue(self.eq.start_background_email_worker(interval=0.05, startup_delay=0))
            self.assertTrue(ticks.wait(5), 'worker never ran')
            self._stop_worker()

    def test_worker_starts_only_once(self):
        with patch.object(self.eq, 'send_due_emails', lambda **k: (0, 0)):
            self.assertTrue(self.eq.start_background_email_worker(interval=0.05, startup_delay=0))
            self.assertFalse(self.eq.start_background_email_worker(interval=0.05, startup_delay=0))
            self._stop_worker()

    @override_settings(EMAIL_AUTO_WORKER=False)
    def test_worker_can_be_disabled(self):
        self.assertFalse(self.eq.start_background_email_worker(interval=0.05, startup_delay=0))

    def test_worker_survives_errors_and_keeps_running(self):
        import threading
        recovered = threading.Event()
        state = {'n': 0}

        def flaky(**kwargs):
            state['n'] += 1
            if state['n'] == 1:
                raise RuntimeError('database hiccup')
            recovered.set()
            return (0, 0)

        with patch.object(self.eq, 'send_due_emails', flaky):
            self.eq.start_background_email_worker(interval=0.05, startup_delay=0)
            self.assertTrue(recovered.wait(5), 'worker died after an error')
            self._stop_worker()

    def test_worker_does_not_start_for_test_or_migrate_commands(self):
        import sys
        from django.apps import apps
        with patch.object(sys, 'argv', ['manage.py', 'migrate']), \
                patch.object(self.eq, 'start_background_email_worker') as start, \
                patch('notifications.reminders.start_background_session_reminder_checker'):
            apps.get_app_config('notifications').ready()
            start.assert_not_called()

    def test_worker_starts_with_runserver_child_process(self):
        import os
        import sys
        from django.apps import apps
        with patch.object(sys, 'argv', ['manage.py', 'runserver', '0.0.0.0:8000']), \
                patch.dict(os.environ, {'RUN_MAIN': 'true'}), \
                patch.object(self.eq, 'start_background_email_worker') as start, \
                patch('notifications.reminders.start_background_session_reminder_checker'):
            apps.get_app_config('notifications').ready()
            start.assert_called_once()

    def test_runserver_reloader_parent_does_not_start_a_second_worker(self):
        import os
        import sys
        from django.apps import apps
        env = {k: v for k, v in os.environ.items() if k != 'RUN_MAIN'}
        with patch.object(sys, 'argv', ['manage.py', 'runserver']), \
                patch.dict(os.environ, env, clear=True), \
                patch.object(self.eq, 'start_background_email_worker') as start, \
                patch('notifications.reminders.start_background_session_reminder_checker'):
            apps.get_app_config('notifications').ready()
            start.assert_not_called()

    def test_worker_starts_with_runserver_noreload(self):
        """start_compulab.bat uses --noreload: that single process is the server."""
        import os
        import sys
        from django.apps import apps
        env = {k: v for k, v in os.environ.items() if k != 'RUN_MAIN'}
        with patch.object(sys, 'argv', ['manage.py', 'runserver', '0.0.0.0:8000', '--noreload']), \
                patch.dict(os.environ, env, clear=True), \
                patch.object(self.eq, 'start_background_email_worker') as start, \
                patch('notifications.reminders.start_background_session_reminder_checker'):
            apps.get_app_config('notifications').ready()
            start.assert_called_once()
