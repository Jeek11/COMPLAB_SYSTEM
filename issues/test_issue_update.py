"""Staff "Update issue" (status, type, priority, internal notes): scope,
resolve rules, reopen, technician rule, notifications, notes privacy."""
from datetime import time

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from issues.forms import NEEDS_TECHNICIAN, RESOLVE_ELSEWHERE
from issues.models import Issue
from labs.models import Lab
from notifications.models import Notification

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class IssueUpdateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab_a = Lab.objects.create(name='Lab A', opening_time=time(7), closing_time=time(21))
        cls.lab_b = Lab.objects.create(name='Lab B', opening_time=time(7), closing_time=time(21))
        cls.admin = mk(email='iu-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.inch_a = mk(email='iu-ia@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab_a,
                        email_verified=True)
        cls.inch_b = mk(email='iu-ib@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab_b,
                        email_verified=True)
        cls.inst = mk(email='iu-in@x.test', password='pw-12345678', role='instructor', email_verified=True)

    def setUp(self):
        self.issue = Issue.objects.create(lab=self.lab_a, reported_by=self.inst, title='Mouse broken',
                                          notes='STAFF-ONLY-NOTE')
        self.url = reverse('issue_update', args=[self.issue.pk])

    def post(self, user=None, **data):
        self.client.force_login(user or self.admin)
        base = {'status': self.issue.status, 'issue_type': 'other', 'priority': 'medium', 'notes': 'STAFF-ONLY-NOTE'}
        base.update(data)
        return self.client.post(self.url, base, **MODAL)

    def status_notes(self):
        return Notification.objects.filter(user=self.inst, notification_type__in=['issue_status_changed', 'issue_resolved'])

    # ------------------------------------------------------------- access / render
    def test_admin_and_incharge_in_scope_can_open_and_save(self):
        for user in (self.admin, self.inch_a):
            self.client.force_login(user)
            page = self.client.get(self.url, **MODAL)
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, '<h1>Update issue</h1>', html=True)
            self.assertContains(page, 'Change status, type, priority or internal notes.')
            self.assertContains(page, 'Internal notes (staff only)')
            self.assertNotContains(page, 'name="pc"')  # not the instructor report layout
            self.assertNotContains(page, '<option value="resolved"')  # resolve elsewhere
        response = self.post(priority='high')
        self.assertEqual(response.json()['success'], True)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.priority, 'high')

    def test_out_of_scope_and_instructor_are_refused(self):
        self.client.force_login(self.inch_b)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.post(self.inch_b, priority='high').status_code, 404)
        self.client.force_login(self.inst)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.post(self.inst, priority='high').status_code, 403)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.priority, 'medium')

    # ------------------------------------------------------------- resolve / reopen
    def test_resolving_through_update_is_refused(self):
        response = self.post(status='resolved')
        self.assertContains(response, RESOLVE_ELSEWHERE.replace('"', '&quot;'))
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'open')
        self.assertIsNone(self.issue.resolved_at)

    def test_mark_as_resolved_requires_notes_on_the_server(self):
        self.client.force_login(self.admin)
        self.client.post(reverse('issue_resolve', args=[self.issue.pk]), {'resolution_notes': '  '})
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'open')
        self.client.post(reverse('issue_resolve', args=[self.issue.pk]), {'resolution_notes': 'Replaced it.'})
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'resolved')

    def test_a_resolved_issue_keeps_its_status_when_saved_unchanged(self):
        Issue.objects.filter(pk=self.issue.pk).update(status='resolved', resolved_at=timezone.now(),
                                                      resolution_notes='Fixed')
        self.issue.refresh_from_db()
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(self.url, **MODAL), '<option value="resolved" selected>')
        self.post(priority='low')
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'resolved')
        self.assertIsNotNone(self.issue.resolved_at)

    def test_reopen_clears_resolved_at_keeps_notes_and_notifies_the_reporter(self):
        Issue.objects.filter(pk=self.issue.pk).update(status='resolved', resolved_at=timezone.now(),
                                                      resolution_notes='Fixed')
        self.issue.refresh_from_db()
        self.post(status='open')
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'open')
        self.assertIsNone(self.issue.resolved_at)
        self.assertEqual(self.issue.resolution_notes, 'Fixed')  # kept as history
        self.assertEqual(self.status_notes().count(), 1)
        # counted as pending again, not "resolved today"
        self.client.force_login(self.admin)
        ctx = self.client.get(reverse('issues')).context
        self.assertEqual(ctx['resolved_today'], 0)
        self.assertEqual(ctx['open_count'], 1)
        analytics = self.client.get(reverse('analytics')).context
        self.assertEqual(analytics['maintenance_issues_pending'], 1)

    # ------------------------------------------------------------- technician rule
    def test_assigned_or_in_progress_without_a_technician_is_refused(self):
        for status in ('assigned', 'in_progress'):
            response = self.post(status=status)
            self.assertContains(response, NEEDS_TECHNICIAN.replace('"', '&quot;'))
            self.issue.refresh_from_db()
            self.assertEqual(self.issue.status, 'open')
        Issue.objects.filter(pk=self.issue.pk).update(assigned_technician=self.inch_a)
        self.issue.refresh_from_db()
        self.post(status='in_progress')
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'in_progress')

    # ------------------------------------------------------------- notifications
    def test_reporter_notified_once_per_real_status_change_only(self):
        Issue.objects.filter(pk=self.issue.pk).update(assigned_technician=self.inch_a)
        self.issue.refresh_from_db()
        self.post(priority='high', notes='changed note')  # no status change
        self.assertEqual(self.status_notes().count(), 0)
        response = self.post(status='in_progress')
        self.assertEqual(self.status_notes().count(), 1)
        self.issue.refresh_from_db()
        self.post(status='in_progress')  # same status again
        self.assertEqual(self.status_notes().count(), 1)
        msgs = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn('Issue updated.', msgs)

    def test_internal_notes_are_not_shown_to_the_reporter(self):
        self.client.force_login(self.inst)
        for url in (reverse('my_issues'), reverse('my_issue_detail', args=[self.issue.pk])):
            self.assertNotContains(self.client.get(url), 'STAFF-ONLY-NOTE')
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('issue_detail', args=[self.issue.pk]), **MODAL), 'STAFF-ONLY-NOTE')
