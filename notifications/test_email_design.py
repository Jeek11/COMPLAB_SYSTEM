"""One email design for every CompuLab email, plus no-reply sending.

Covers every email type (via the same builders the preview command uses),
the real send paths (services / account views / password reset), the sender
name and automated-mail headers, the inline logo, and reservation-code dedupe.
Uses the locmem backend: nothing is ever really sent.
"""
import hashlib
import re
import tempfile
from datetime import date, time, timedelta
from email.utils import parseaddr
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.template.loader import get_template
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from issues.models import Issue
from labs.models import Lab, PC
from notifications import email_content as ec
from notifications import services
from notifications.email_queue import queue_email, send_due_emails
from notifications.management.commands.preview_emails import render_sample, sample_emails
from notifications.models import Notification, QueuedEmail
from scheduling.models import SessionRequest

User = get_user_model()
FOOTER = "You're receiving this because you have a CompuLab account. This is an automated message, so please don't reply."
LINK_TYPES = ('23_verify_email', '24_reset_password')

# Exact wording from the spec: slug -> (subject without suffix, title, subtitle), sample data from preview_emails.
EXPECTED = {
    '01_issue_reported': ('New issue report: Monitor flickers and goes black', 'New issue report: Monitor flickers and goes black', 'Issue report'),
    '02_issue_assigned_technician': ('Issue assigned to you: Monitor flickers and goes black', 'Issue assigned to you', 'Issue assignment'),
    '03_issue_assigned_reporter': ('Your issue report was assigned: Monitor flickers and goes black', 'Your report was assigned', 'Issue update'),
    '04_issue_status_changed': ('Issue status updated: Monitor flickers and goes black', 'Issue status updated', 'Issue update'),
    '05_issue_resolved': ('Issue resolved: Monitor flickers and goes black', 'Issue resolved', 'Issue resolved'),
    '06_reservation_submitted': ('New reservation request', 'New reservation request', 'Reservation request'),
    '07_reservation_approved_code': ('Lab request approved', 'Lab request approved', 'Your reservation code is ready'),
    '08_reservation_declined': ('Lab request declined', 'Lab request declined', 'Reservation request'),
    '09_walkin_access_approved': ('Walk-in access approved', 'Walk-in access approved', 'Lab access'),
    '10_roster_class_code': ('Class starts soon: your reservation code', 'Class starts soon', 'Class roster session'),
    '11_session_reminder': ('Lab session starting soon', 'Lab session starting soon', 'Session reminder'),
    '12_reservation_conflict': ('Reservation conflict in Computer Laboratory 1', 'Reservation conflict', 'Schedule conflict'),
    '13_roster_submitted': ('Class roster pending approval', 'Class roster pending approval', 'Class roster'),
    '14_roster_approved': ('Class roster approved', 'Class roster approved', 'Class roster'),
    '15_roster_rejected': ('Class roster needs changes', 'Class roster needs changes', 'Class roster'),
    '16_pc_offline': ('PC-07 is offline', 'PC-07 is offline', 'PC status'),
    '17_pc_online': ('PC-07 is back online', 'PC-07 is back online', 'PC status'),
    '18_pc_maintenance': ('PC-07 needs maintenance', 'PC-07 needs maintenance', 'Maintenance'),
    '19_maintenance_scheduled': ('Maintenance scheduled: Epson projector EB-X51', 'Maintenance scheduled', 'Maintenance'),
    '20_maintenance_completed': ('Maintenance completed: Epson projector EB-X51', 'Maintenance completed', 'Maintenance'),
    '21_equipment_issue': ('Equipment issue: Epson projector EB-X51', 'Equipment issue', 'Equipment'),
    '22_equipment_repaired': ('Equipment repaired: Epson projector EB-X51', 'Equipment repaired', 'Equipment'),
    '23_verify_email': ('Verify your email', 'Verify your email', 'One step to activate your account'),
    '24_reset_password': ('Reset your password', 'Reset your password', 'Account recovery'),
    '25_password_changed': ('Your password was changed', 'Your password was changed', 'Security confirmation'),
    '26_failed_sign_in': ('Multiple failed sign-in attempts', 'Multiple failed sign-in attempts', 'Security alert'),
    '27_student_welcome': ('Welcome to CompuLab', 'Welcome to CompuLab', 'Your lab account is ready'),
    '28_student_added_to_roster': ("You've been added to BSIS 3A — Web Development", "You've been added to a class", 'Class roster'),
    '29_announcement': ('Lab closed on Friday', 'Lab closed on Friday', 'Announcement'),
}
EMPTY_ROW = re.compile(r'width="34%"[^>]*>[^<]*</td>\s*<td[^>]*>\s*</td>')


def site_links(html):
    return [h for h in re.findall(r'<a\s[^>]*href="([^"]+)"', html)]


class EveryEmailTypeTests(TestCase):
    """All 29 types, rendered exactly as a real send renders them."""

    @classmethod
    def setUpTestData(cls):
        cls.rendered = {}
        for slug, context, html_tpl, text_tpl, recipient, extra in sample_emails():
            cls.rendered[slug] = (context, html_tpl, text_tpl, *render_sample(context, html_tpl, text_tpl, recipient, extra))

    def test_every_type_from_the_spec_is_covered(self):
        self.assertEqual(set(self.rendered), set(EXPECTED))

    def test_exact_subject_title_and_subtitle(self):
        for slug, (context, *_rest, subject, html, text) in self.rendered.items():
            with self.subTest(slug):
                want_subject, want_title, want_subtitle = EXPECTED[slug]
                self.assertEqual(subject, f'{want_subject} · CompuLab')
                self.assertIn(f'>{escape_html(want_title)}</h1>', html)
                self.assertIn(escape_html(want_subtitle), html)
                self.assertTrue(text.startswith(f'{want_title}\n{want_subtitle}\n'), text[:80])

    def test_shared_layout_logo_greeting_and_footer(self):
        for slug, (context, html_tpl, text_tpl, subject, html, text) in self.rendered.items():
            with self.subTest(slug):
                self.assertTrue(get_template(html_tpl).template.source.startswith('{% extends "emails/_base.html" %}'))
                self.assertTrue(get_template(text_tpl).template.source.startswith('{% extends "emails/_base.txt" %}'))
                self.assertIn('src="cid:compulab-dtc-logo"', html)
                self.assertIn('background-color:#102a52', html)
                self.assertIn('max-width:560px', html)
                self.assertRegex(html, r'>Hello( [^<,]+)?,</p>')
                self.assertRegex(text, r'\nHello( [^\n,]+)?,\n')
                self.assertIn('CompuLab · Danao Technological College', html)
                self.assertIn(FOOTER, html)  # literal template text (not escaped)
                self.assertIn(FOOTER, text)
                self.assertTrue(subject.endswith(' · CompuLab'))

    def test_only_verify_and_reset_contain_links(self):
        for slug, (*_ignored, subject, html, text) in self.rendered.items():
            with self.subTest(slug):
                self.assertNotIn('Open in CompuLab', html)
                self.assertNotIn('dashboard', html.lower())
                if slug in LINK_TYPES:
                    links = site_links(html)
                    self.assertTrue(links and all(h.startswith('http://192.168.1.20:8000/accounts/') for h in links), links)
                    self.assertIn('http://192.168.1.20:8000/accounts/', text)
                else:
                    self.assertEqual(site_links(html), [])
                    self.assertNotIn('http', text)

    def test_buttons_only_on_verify_and_reset(self):
        for slug, (*_ignored, html, text) in self.rendered.items():
            with self.subTest(slug):
                has_button = 'bgcolor="#1e4f91"' in html
                self.assertEqual(has_button, slug in LINK_TYPES)

    def test_code_box_only_on_code_emails(self):
        for slug, (*_ignored, html, text) in self.rendered.items():
            with self.subTest(slug):
                self.assertEqual('>Reservation code</div>' in html,
                                 slug in ('07_reservation_approved_code', '10_roster_class_code'))

    def test_no_none_no_empty_rows_no_html_in_text(self):
        for slug, (*_ignored, html, text) in self.rendered.items():
            with self.subTest(slug):
                self.assertNotRegex(html, r'>\s*None\s*<')
                self.assertNotIn('None', text)
                self.assertIsNone(EMPTY_ROW.search(html))
                self.assertNotIn(':\n', text.replace('copy this link into your browser:\n', ''))  # "Label:" with no value
                self.assertNotIn('<', text)

    def test_writing_rules(self):
        for slug, (context, *_ignored, html, text) in self.rendered.items():
            body = text.split('\n--\n')[0]  # the footer may say "please"
            with self.subTest(slug):
                self.assertNotIn('!', body)
                self.assertNotIn('successfully', body.lower())
                self.assertNotIn('please', body.lower())
                self.assertEqual(context['title'][:1], context['title'][:1].upper())

    def test_rows_without_data_are_omitted(self):
        self.assertIsNone(ec.card(None, ('Lab', ''), ('PC', None)))
        lab = Lab(name='Lab X')
        issue = Issue(pk=5, lab=lab, title='No PC here', issue_type='other', priority='low', status='open')
        html, text = ec.render_email(ec.issue_reported(issue))
        self.assertNotIn('>PC<', html)
        self.assertNotIn('Reported by', html)
        self.assertNotIn('PC:', text)
        self.assertIn('Hello,', text)  # no recipient name -> plain "Hello,"


def escape_html(value):
    return value.replace('&', '&amp;').replace("'", '&#x27;').replace('"', '&quot;')


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class SendingTests(TestCase):
    def send_one(self, **kwargs):
        queue_email(recipient='someone@example.invalid', subject='Hello', text_body='Body', **kwargs)
        self.assertEqual(send_due_emails(), (1, 0))
        return mail.outbox[-1]

    def test_from_name_and_automated_headers(self):
        msg = self.send_one()
        name, address = parseaddr(msg.from_email)
        self.assertEqual(name, settings.EMAIL_FROM_NAME)
        self.assertEqual(address, settings.EMAIL_HOST_USER or 'noreply@compulab.local')
        raw = msg.message()
        self.assertIn('"CompuLab (No Reply)"', raw['From']) if settings.EMAIL_FROM_NAME == 'CompuLab (No Reply)' else None
        self.assertEqual(raw['Auto-Submitted'], 'auto-generated')
        self.assertEqual(raw['X-Auto-Response-Suppress'], 'All')
        self.assertIsNone(raw['Precedence'])
        self.assertEqual(msg.subject, 'Hello · CompuLab')

    @override_settings(EMAIL_REPLY_TO='')
    def test_no_reply_to_when_not_configured(self):
        msg = self.send_one()
        self.assertEqual(msg.reply_to, [])
        self.assertIsNone(msg.message()['Reply-To'])

    @override_settings(EMAIL_REPLY_TO='no-reply@school.example')
    def test_reply_to_when_configured(self):
        msg = self.send_one()
        self.assertEqual(msg.reply_to, ['no-reply@school.example'])
        self.assertEqual(msg.message()['Reply-To'], 'no-reply@school.example')

    def test_logo_is_inline_not_an_attachment(self):
        msg = self.send_one()
        raw = msg.message()
        logo_parts = [p for p in raw.walk() if p.get('Content-ID') == '<compulab-dtc-logo>']
        self.assertEqual(len(logo_parts), 1)
        self.assertEqual(logo_parts[0].get('Content-Disposition'), 'inline')
        self.assertIsNone(logo_parts[0].get_filename())
        self.assertEqual(msg.mixed_subtype, 'related')

    def test_subject_is_branded_once(self):
        queue_email(recipient='a@example.invalid', subject='Already · CompuLab', text_body='x')
        self.assertEqual(QueuedEmail.objects.get().subject, 'Already · CompuLab')


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class RealSendPathTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Lab One', opening_time=time(7), closing_time=time(21))
        cls.admin = User.objects.create_user(email='ed-admin@example.invalid', password='pw-12345678', role='admin',
                                             first_name='Ada', last_name='Admin', email_verified=True)
        cls.inst = User.objects.create_user(email='ed-inst@example.invalid', password='pw-12345678', role='instructor',
                                            first_name='Ian', last_name='Structor', email_verified=True)
        cls.pc = PC.objects.create(lab=cls.lab, pc_id='PC-01', status='online')

    def test_notify_email_uses_the_new_design_and_keeps_the_in_app_text(self):
        issue = Issue.objects.create(lab=self.lab, pc=self.pc, reported_by=self.inst, title='Keyboard dead')
        services.notify_issue_reported(issue)
        row = QueuedEmail.objects.get(recipient='ed-admin@example.invalid')
        self.assertEqual(row.subject, 'New issue report: Keyboard dead · CompuLab')
        self.assertIn('Hello Ada,', row.html_body)
        self.assertIn('Hello Ada,', row.text_body)
        self.assertEqual(site_links(row.html_body), [])
        note = Notification.objects.get(user=self.admin)
        self.assertTrue(note.message.startswith(f'Issue #{issue.pk}'))  # in-app message unchanged
        self.assertTrue(note.target_url)  # in-app link kept; never in the email

    def test_reservation_code_email_dedupe_and_no_plain_duplicate(self):
        req = SessionRequest.objects.create(lab=self.lab, instructor=self.inst, subject='Prog 1',
                                            date=date.today() + timedelta(days=2), start_time=time(9), end_time=time(10))
        for _ in range(2):
            services.notify_reservation_approved(req, 'CODE42')
        rows = QueuedEmail.objects.filter(recipient='ed-inst@example.invalid')
        self.assertEqual(rows.count(), 1)  # one branded email, no plain duplicate, deduped
        row = rows.get()
        expected_key = hashlib.sha256('code:Lab request approved:CODE42:ed-inst@example.invalid'.encode()).hexdigest()
        self.assertEqual(row.dedupe_key, expected_key[:64])
        self.assertEqual(row.subject, 'Lab request approved · CompuLab')
        self.assertIn('CODE42', row.html_body)
        self.assertIn('Reservation code: CODE42', row.text_body)

    def test_verify_welcome_reset_and_password_changed(self):
        from accounts.views import send_student_welcome_email, send_verification_email
        request = RequestFactory().get('/')
        send_verification_email(request, self.inst)
        verify = QueuedEmail.objects.get(subject='Verify your email · CompuLab')
        self.assertIn(f'http://{settings.SITE_DOMAIN}/', verify.html_body)
        self.assertIn('expires in 3 days', verify.html_body)

        student = User.objects.create_user(email='ed-stu@example.invalid', password='pw-12345678', role='student',
                                           first_name='Stu', id_number='2024-0001', department='BSIS', email_verified=True)
        send_student_welcome_email(student)
        welcome = QueuedEmail.objects.get(subject='Welcome to CompuLab · CompuLab')
        self.assertIn('2024-0001', welcome.text_body)
        self.assertEqual(site_links(welcome.html_body), [])

        self.client.post(reverse('password_reset'), {'email': self.inst.email})
        reset = QueuedEmail.objects.get(subject='Reset your password · CompuLab')
        self.assertIn('Hello Ian,', reset.html_body)
        self.assertRegex(reset.html_body, rf'href="http://{re.escape(settings.SITE_DOMAIN)}/[^"]+/"')
        self.assertIn(f'Reset password: http://{settings.SITE_DOMAIN}/', reset.text_body)
        self.assertNotIn('<', reset.text_body)

        services.send_password_changed_email(self.inst)
        changed = QueuedEmail.objects.get(subject='Your password was changed · CompuLab')
        self.assertEqual(site_links(changed.html_body), [])  # the old "Sign in" button is gone


class PreviewCommandTests(TestCase):
    def test_writes_every_type_and_never_queues_or_sends(self):
        with tempfile.TemporaryDirectory() as out:
            call_command('preview_emails', out=out, stdout=open(Path(out) / 'log.txt', 'w'))
            html_files = sorted(p.name for p in Path(out).glob('[0-9]*.html'))
            self.assertEqual(len(html_files), len(EXPECTED))
            self.assertTrue((Path(out) / 'index.html').exists())
            self.assertNotIn('cid:', (Path(out) / html_files[0]).read_text(encoding='utf-8'))
        self.assertEqual(QueuedEmail.objects.count(), 0)
        self.assertEqual(Notification.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)
