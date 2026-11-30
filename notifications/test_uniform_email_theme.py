"""Email HTML consistency and existing-queue compatibility checks."""
from types import SimpleNamespace
from django.core import mail
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings
from notifications.email_queue import queue_email, send_due_emails
from notifications.models import QueuedEmail


class UniformEmailRenderingTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(
            display_name='Test Instructor', email='test@example.invalid',
            get_role_display='Instructor', get_full_name='Test Instructor',
            id_number='STD-042', department_display='Information Systems',
            year_level_display='Fourth Year',
        )

    def test_all_email_types_use_the_same_header_and_footer(self):
        cases = [
            ('emails/verify_email.html', {'user': self.user, 'verify_url': 'http://testserver/verify/abc'}),
            ('emails/student_welcome.html', {'user': self.user}),
            ('emails/password_changed.html', {'user': self.user, 'login_url': 'http://testserver/login/'}),
            ('emails/reservation_code.html', {
                'title': 'Reservation approved', 'intro': 'Ready', 'subject': 'Networking',
                'lab': 'Lab 01', 'date': '2026-11-06', 'time_label': '09:00-10:00',
                'code': 'ABC123', 'user': self.user,
            }),
            ('registration/password_reset_email.html', {
                'user': self.user, 'protocol': 'http', 'domain': 'testserver',
                'uid': 'MQ', 'token': 'abc-token',
            }),
            ('emails/notification.html', {'title': 'PC offline', 'message': 'PC 01 is offline.'}),
        ]
        for template, context in cases:
            with self.subTest(template=template):
                html = render_to_string(template, context)
                self.assertIn('Danao Technological College', html)
                self.assertIn('CompuLab · Danao Technological College', html)
                # Shared header colour from emails/_base.html (written as
                # background-color for email-client compatibility).
                self.assertIn('background-color:#102a52', html)
                self.assertIn('This is an automated message', html)  # footer wording updated
                self.assertIn('max-width:560px', html)
                self.assertNotIn('login-bg.jpg', html)

    def test_critical_links_and_codes_are_preserved(self):
        html = render_to_string('emails/verify_email.html', {
            'user': self.user, 'verify_url': 'http://192.168.100.51:8000/v/abc',
        })
        self.assertIn('http://192.168.100.51:8000/v/abc', html)
        html = render_to_string('emails/reservation_code.html', {
            'user': self.user, 'title': 'Approved', 'intro': 'Ready',
            'subject': 'Programming', 'lab': 'Lab 1', 'date': '2026-11-06',
            'time_label': '10:00-11:00', 'code': 'CODE-123',
        })
        self.assertIn('CODE-123', html)
        html = render_to_string('registration/password_reset_email.html', {
            'user': self.user, 'protocol': 'http', 'domain': '192.168.100.51:8000',
            'uid': 'MQ', 'token': 'abc-token',
        })
        self.assertIn('192.168.100.51:8000', html)

    def test_notification_escapes_untrusted_input(self):
        html = render_to_string('emails/notification.html', {
            'title': '<script>bad</script>', 'message': '<img src=x onerror=alert(1)>',
        })
        self.assertNotIn('<script>bad</script>', html)
        self.assertIn('&lt;script&gt;', html)
        self.assertIn('&lt;img', html)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class UniformQueuedEmailTests(TestCase):
    def test_plain_notification_gets_html_and_text_alternative(self):
        row = queue_email(recipient='qa@example.invalid', subject='New roster', text_body='Roster submitted')
        self.assertIn('CompuLab · Danao Technological College', row.html_body)
        self.assertEqual(row.text_body, 'Roster submitted')
        self.assertEqual(send_due_emails(), (1, 0))
        self.assertEqual(mail.outbox[0].body, 'Roster submitted')
        self.assertIn('text/html', [alt[1] for alt in mail.outbox[0].alternatives])

    def test_old_plain_only_queue_row_gets_html_at_delivery(self):
        row = queue_email(recipient='old@example.invalid', subject='Legacy', text_body='Old notice')
        QueuedEmail.objects.filter(pk=row.pk).update(html_body='')
        self.assertEqual(send_due_emails(), (1, 0))
        self.assertIn('Danao Technological College', mail.outbox[0].alternatives[0][0])
