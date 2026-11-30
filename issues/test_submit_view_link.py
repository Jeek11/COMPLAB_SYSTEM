"""After an instructor submits a report, "View report" opens My issue reports
with that report in the same modal "View" uses (?open=<pk>), not the full page."""
from datetime import time

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from issues.models import Issue
from labs.models import Lab
from notifications.models import Notification

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class SubmitViewLinkTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21))
        cls.admin = mk(email='sv-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ic = mk(email='sv-ic@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab,
                    email_verified=True)
        cls.inst = mk(email='sv-inst@x.test', password='pw-12345678', role='instructor', email_verified=True)
        cls.other = mk(email='sv-oth@x.test', password='pw-12345678', role='instructor', email_verified=True)

    def report(self, **extra):
        self.client.force_login(self.inst)
        return self.client.post(reverse('issue_create'), {
            'lab': self.lab.pk, 'title': 'Mouse broken', 'description': 'Left click dead.',
            'issue_type': 'peripheral', 'priority': 'low',
        }, **extra)

    def open_url(self, issue):
        return f"{reverse('my_issues')}?open={issue.pk}"

    def test_normal_submit_payload_opens_list_modal(self):
        response = self.report(follow=True)
        issue = Issue.objects.get(title='Mouse broken')
        self.assertEqual(response.context['submitted_payload']['view_url'], self.open_url(issue))
        self.assertContains(response, 'id="submittedIssueData"')

    def test_modal_submit_payload_opens_list_modal(self):
        response = self.report(**MODAL)
        issue = Issue.objects.get(title='Mouse broken')
        self.assertEqual(response.json()['swal']['view_url'], self.open_url(issue))

    def test_open_param_renders_marker_only_for_own_report(self):
        self.report()
        issue = Issue.objects.get(title='Mouse broken')
        page = self.client.get(self.open_url(issue))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, f'data-auto-open-modal="{reverse("my_issue_detail", args=[issue.pk])}"')
        # Another instructor: only the URL marker is rendered, never the report's data,
        # and the modal request itself is refused.
        self.client.force_login(self.other)
        page = self.client.get(self.open_url(issue))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'Mouse broken')
        self.assertNotContains(page, 'Left click dead.')
        self.assertEqual(self.client.get(reverse('my_issue_detail', args=[issue.pk]), **MODAL).status_code, 404)

    def test_direct_detail_url_still_a_full_page(self):
        self.report()
        issue = Issue.objects.get(title='Mouse broken')
        page = self.client.get(reverse('my_issue_detail', args=[issue.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Back to my reports')
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse('my_issue_detail', args=[issue.pk])).status_code, 404)

    def test_issue_notifications_point_to_open_urls(self):
        self.report()
        issue = Issue.objects.get(title='Mouse broken')
        staff_note = Notification.objects.get(user=self.ic, notification_type='issue_pending')
        self.assertEqual(staff_note.target_url, f"{reverse('issues')}?open={issue.pk}")
        self.client.force_login(self.admin)
        # A report is confirmed before it can be assigned (report review step).
        self.client.post(reverse('issue_confirm', args=[issue.pk]), {'block_pc': 'no'})
        self.client.post(reverse('issue_assign', args=[issue.pk]), {'assigned_technician': self.ic.pk})
        reporter_note = Notification.objects.filter(user=self.inst).latest('pk')
        self.assertEqual(reporter_note.target_url, self.open_url(issue))
        self.client.force_login(self.inst)
        response = self.client.post(reverse('open_notification', args=[reporter_note.pk]))
        self.assertRedirects(response, self.open_url(issue), fetch_redirect_response=False)
