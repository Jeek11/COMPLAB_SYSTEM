"""Clickable notifications: open_notification marks the row read and goes to
the page that suits the recipient's role, without leaving the site."""
from datetime import time, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from issues.models import Issue
from labs.models import Lab
from notifications import services
from notifications.models import Notification
from scheduling.models import Session

User = get_user_model()


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
@mock.patch('notifications.email_queue._kick_worker', lambda: None)
class NotificationLinkTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab_a = Lab.objects.create(name='Lab A', opening_time=time(7), closing_time=time(21))
        cls.lab_b = Lab.objects.create(name='Lab B', opening_time=time(7), closing_time=time(21))
        mk = User.objects.create_user
        cls.admin = mk(email='la@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.inch_a = mk(email='lia@x.test', password='pw-12345678', role='incharge',
                        assigned_lab=cls.lab_a, email_verified=True)
        cls.inch_b = mk(email='lib@x.test', password='pw-12345678', role='incharge',
                        assigned_lab=cls.lab_b, email_verified=True)
        cls.inst = mk(email='lin@x.test', password='pw-12345678', role='instructor', email_verified=True)

    def setUp(self):
        self.issue = Issue.objects.create(lab=self.lab_a, reported_by=self.inst, title='aeafef',
                                          description='monitor flickers')

    def note(self, user, ntype):
        return Notification.objects.get(user=user, notification_type=ntype)

    def open(self, user, notif):
        self.client.force_login(user)
        return self.client.post(reverse('open_notification', args=[notif.pk]))

    # --- the example from the request ------------------------------------
    def test_admin_issue_report_opens_the_issue_page_and_marks_read(self):
        services.notify_issue_reported(self.issue)
        notif = self.note(self.admin, 'issue_reported')
        self.assertEqual(notif.target_url, f'/issues/?open={self.issue.pk}')  # list + modal (was the detail page)
        self.assertFalse(notif.read)

        response = self.open(self.admin, notif)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], f'/issues/?open={self.issue.pk}')
        notif.refresh_from_db()
        self.assertTrue(notif.read)
        self.assertEqual(self.client.get(response['Location']).status_code, 200)

    def test_reporter_status_update_opens_my_issue_page(self):
        self.issue.status = 'in_progress'
        services.notify_issue_status_changed(self.issue, actor=self.admin)
        notif = self.note(self.inst, 'issue_status_changed')
        self.assertEqual(notif.target_url, f'/issues/mine/?open={self.issue.pk}')  # list + modal

        response = self.open(self.inst, notif)
        self.assertEqual(response['Location'], f'/issues/mine/?open={self.issue.pk}')
        self.assertEqual(self.client.get(response['Location']).status_code, 200)

    def test_staff_reporter_gets_the_management_page_not_my_reports(self):
        issue = Issue.objects.create(lab=self.lab_a, reported_by=self.inch_a, title='staff report')
        services.notify_issue_resolved(issue, actor=self.admin)
        self.assertEqual(self.note(self.inch_a, 'issue_resolved').target_url, f'/issues/?open={issue.pk}')

    # --- access rules -----------------------------------------------------
    def test_other_users_cannot_open_someone_elses_notification(self):
        services.notify_issue_reported(self.issue)
        notif = self.note(self.admin, 'issue_reported')
        for user in (self.inch_a, self.inch_b, self.inst):
            self.assertEqual(self.open(user, notif).status_code, 404, user.email)
        notif.refresh_from_db()
        self.assertFalse(notif.read)

    def test_get_is_not_allowed(self):
        services.notify_issue_reported(self.issue)
        notif = self.note(self.admin, 'issue_reported')
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('open_notification', args=[notif.pk])).status_code, 405)
        notif.refresh_from_db()
        self.assertFalse(notif.read)

    def test_external_target_falls_back_to_the_alerts_page(self):
        for bad in ('https://evil.example/', '//evil.example/x', '/\\evil.example', 'javascript:alert(1)'):
            notif = Notification.objects.create(user=self.admin, title='x', target_url=bad)
            response = self.open(self.admin, notif)
            self.assertEqual(response['Location'], reverse('alerts'), bad)
            notif.refresh_from_db()
            self.assertTrue(notif.read)

    def test_blank_target_goes_to_the_roles_alerts_page(self):
        for user, page in ((self.admin, 'alerts'), (self.inch_a, 'alerts'), (self.inst, 'inst_alerts')):
            notif = Notification.objects.create(user=user, title='old notice')
            self.assertEqual(self.open(user, notif)['Location'], reverse(page), user.email)

    def test_other_lab_incharge_never_receives_it(self):
        services.notify_issue_reported(self.issue)
        self.assertFalse(Notification.objects.filter(user=self.inch_b).exists())
        self.assertEqual(self.note(self.inch_a, 'issue_reported').target_url, f'/issues/?open={self.issue.pk}')

    def test_deleted_target_lands_on_a_normal_404(self):
        services.notify_issue_reported(self.issue)
        notif = self.note(self.admin, 'issue_reported')
        self.issue.delete()
        response = self.open(self.admin, notif)
        self.assertEqual(response.status_code, 302)
        # The list still loads; the modal's request for the deleted item is a 404,
        # which the page shows as "That item is no longer available".
        self.assertEqual(self.client.get(response['Location']).status_code, 200)
        detail = reverse('issue_detail', args=[notif.target_url.split('=')[-1]])
        self.assertEqual(self.client.get(detail, HTTP_X_REQUESTED_WITH='XMLHttpRequest').status_code, 404)

    # --- per-role targets and rendering -----------------------------------
    def test_session_reminder_links_each_role_to_its_own_schedule(self):
        start = timezone.localtime() + timedelta(hours=2)
        session = Session.objects.create(
            lab=self.lab_a, instructor=self.inst, subject='Prog', date=start.date(),
            start_time=time(10), end_time=time(11), reservation_code='LNK001')
        services.notify_session_starting_soon(session)
        self.assertEqual(self.note(self.inch_a, 'session_reminder').target_url, reverse('view_schedule'))
        self.assertEqual(self.note(self.inst, 'session_reminder').target_url, reverse('inst_schedule'))
        services.notify_session_starting_soon(session)  # event_key still dedupes per recipient
        self.assertEqual(Notification.objects.filter(notification_type='session_reminder').count(), 2)

    def test_only_linked_notifications_render_the_open_form(self):
        services.notify_issue_reported(self.issue)
        linked = self.note(self.admin, 'issue_reported')
        old = Notification.objects.create(user=self.admin, title='plain old notice')
        open_url = lambda n: reverse('open_notification', args=[n.pk])
        self.client.force_login(self.admin)
        for page in ('alerts', 'admin_dashboard'):
            response = self.client.get(reverse(page))
            self.assertContains(response, f'action="{open_url(linked)}"', msg_prefix=page)
            self.assertNotContains(response, f'action="{open_url(old)}"', msg_prefix=page)
            self.assertContains(response, 'plain old notice', msg_prefix=page)
