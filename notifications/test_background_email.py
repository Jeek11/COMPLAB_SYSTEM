"""Run with: python manage.py test notifications.test_background_email."""
from datetime import date, time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.contrib.messages import get_messages
from io import StringIO
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from labs.models import Lab, PC
from notifications import services
from notifications.email_queue import queue_email, send_due_emails
from notifications.models import Notification, QueuedEmail
from scheduling.models import SessionRequest, Session


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class BackgroundEmailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Email QA')
        PC.objects.create(lab=cls.lab, pc_id='E-PC-1', status='offline')
        cls.admin = get_user_model().objects.create_user(
            email='admin@example.invalid', password='testpass', role='admin',
            email_verified=True,
        )
        cls.instructor = get_user_model().objects.create_user(
            email='instructor@example.invalid', password='testpass', role='instructor',
            email_verified=True, id_number='E-T1',
        )

    def test_notify_creates_in_app_and_queue_without_sending_smtp(self):
        with patch('notifications.email_queue.EmailMultiAlternatives.send') as send:
            services.notify([self.admin, self.admin], 'Hello', 'Notification body', 'reservation_submitted', lab=self.lab)
            send.assert_not_called()
        self.assertEqual(Notification.objects.count(), 1)
        self.assertEqual(QueuedEmail.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 0)
        sent, retry = send_due_emails()
        self.assertEqual((sent, retry), (1, 0))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(QueuedEmail.objects.get().status, 'sent')
        self.assertEqual(QueuedEmail.objects.get().text_body, '')

    def test_approval_returns_without_smtp_and_worker_sends_approved_code(self):
        req = SessionRequest.objects.create(
            lab=self.lab, instructor=self.instructor,
            requester_type='walk_in', requester_name='QA',
            requester_id_number='E-T1', subject='Mail QA',
            date=date.today() + timedelta(days=7), start_time=time(9),
            end_time=time(10), pcs_requested=1,
        )
        self.client.force_login(self.admin)
        with patch('notifications.email_queue.EmailMultiAlternatives.send') as send:
            response = self.client.post(reverse('approve_request', args=[req.pk]))
            send.assert_not_called()
        self.assertEqual(response.status_code, 302)
        req.refresh_from_db()
        self.assertEqual(req.status, 'approved')
        self.assertEqual(Session.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 0)
        self.assertGreaterEqual(QueuedEmail.objects.count(), 1)
        self.assertTrue(QueuedEmail.objects.filter(recipient='instructor@example.invalid', html_body__contains='html').exists() or
                        QueuedEmail.objects.filter(recipient='instructor@example.invalid').exclude(html_body='').exists())
        sent, retry = send_due_emails()
        self.assertEqual(retry, 0)
        self.assertGreaterEqual(sent, 1)
        self.assertTrue(any(req.reservation_code in m.body for m in mail.outbox))
        self.assertEqual(QueuedEmail.objects.filter(status='pending').count(), 0)

    def test_smtp_failure_retries_without_losing_the_message(self):
        queue_email(recipient='recipient@example.invalid', subject='Retry', text_body='Still waiting')
        with patch('notifications.email_queue.EmailMultiAlternatives.send', side_effect=OSError('WAN offline')):
            sent, retried = send_due_emails()
        self.assertEqual((sent, retried), (0, 1))
        queued = QueuedEmail.objects.get()
        self.assertEqual(queued.status, 'pending')
        self.assertEqual(queued.attempts, 1)
        self.assertGreater(queued.next_attempt_at, timezone.now())
        queued.next_attempt_at = timezone.now() - timedelta(seconds=1)
        queued.save(update_fields=['next_attempt_at'])
        self.assertEqual(send_due_emails(), (1, 0))
        queued.refresh_from_db()
        self.assertEqual(queued.status, 'sent')
        self.assertEqual(len(mail.outbox), 1)


    def test_worker_command_once_delivers_queued_message(self):
        queue_email(recipient='recipient@example.invalid', subject='Worker', text_body='This is queued')
        out = StringIO()
        # The real worker runs in autocommit, where close_old_connections()
        # only drops stale connections. Inside TestCase's transaction it
        # would close the test connection itself, so it is stubbed here.
        with patch('notifications.management.commands.process_email_queue.close_old_connections'):
            call_command('process_email_queue', once=True, stdout=out)
        self.assertEqual(QueuedEmail.objects.get().status, 'sent')
        self.assertEqual(len(mail.outbox), 1)

    def test_console_backend_does_not_falsely_mark_as_sent(self):
        queue_email(recipient='recipient@example.invalid', subject='Worker', text_body='This is queued')
        with override_settings(EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend'):
            self.assertEqual(send_due_emails(), (0, 1))
        self.assertEqual(QueuedEmail.objects.get().status, 'pending')

    def test_partial_approval_only_queues_one_success_toast(self):
        req = SessionRequest.objects.create(
            lab=self.lab, instructor=self.instructor, requester_type='walk_in',
            requester_name='QA', requester_id_number='E-T1', subject='Partial QA',
            date=date.today() + timedelta(days=7), start_time=time(9),
            end_time=time(10), pcs_requested=2,
        )
        self.client.force_login(self.admin)
        response = self.client.post(reverse('approve_request', args=[req.pk]))
        self.assertEqual(response.status_code, 302)
        notes = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(len(notes), 1)
        self.assertIn('Partial allocation', notes[0])

    def test_dedupe_key_avoids_duplicate_emails(self):
        queue_email(recipient='recipient@example.invalid', subject='Hello', text_body='Text', dedupe_key='check:1')
        queue_email(recipient='recipient@example.invalid', subject='Hello', text_body='Text', dedupe_key='check:1')
        self.assertEqual(QueuedEmail.objects.count(), 1)
