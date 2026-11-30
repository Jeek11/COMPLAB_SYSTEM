"""Notifications open the item in the same modal as the list's "View" button:
target = <list page>?open=<pk>; the list renders a marker with the item's
detail URL (never its data) and base.html opens it on load."""
from datetime import date, time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from issues.models import Issue
from labs.models import EquipmentIssue, InventoryItem, Lab
from notifications import services
from notifications.models import Notification
from scheduling.models import SessionRequest

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


def marker(url):
    return f'<div hidden data-auto-open-modal="{url}"></div>'


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class OpenInModalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab_a = Lab.objects.create(name='Lab A', opening_time=time(7), closing_time=time(21))
        cls.lab_b = Lab.objects.create(name='Lab B', opening_time=time(7), closing_time=time(21))
        cls.admin = mk(email='om-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.inch_a = mk(email='om-ia@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab_a,
                        email_verified=True)
        cls.inch_b = mk(email='om-ib@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab_b,
                        email_verified=True)
        cls.inst = mk(email='om-in@x.test', password='pw-12345678', role='instructor', email_verified=True)
        cls.inst2 = mk(email='om-in2@x.test', password='pw-12345678', role='instructor', email_verified=True)

    def setUp(self):
        self.issue = Issue.objects.create(lab=self.lab_a, reported_by=self.inst, title='Projector dead zebra')

    def open(self, user, notif):
        self.client.force_login(user)
        return self.client.post(reverse('open_notification', args=[notif.pk]))

    def get(self, user, url):
        self.client.force_login(user)
        return self.client.get(url)

    # ------------------------------------------------------------- targets
    def test_staff_issue_notification_opens_manage_issues_modal(self):
        services.notify_issue_reported(self.issue)
        notif = Notification.objects.get(user=self.admin, notification_type='issue_reported')
        response = self.open(self.admin, notif)
        self.assertEqual(response['Location'], f'/issues/?open={self.issue.pk}')
        page = self.client.get(response['Location'])
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, marker(reverse('issue_detail', args=[self.issue.pk])), html=True)

    def test_reporter_notification_opens_my_reports_modal(self):
        self.issue.status = 'in_progress'
        services.notify_issue_status_changed(self.issue, actor=self.admin)
        notif = Notification.objects.get(user=self.inst)
        response = self.open(self.inst, notif)
        self.assertEqual(response['Location'], f'/issues/mine/?open={self.issue.pk}')
        page = self.client.get(response['Location'])
        self.assertContains(page, marker(reverse('my_issue_detail', args=[self.issue.pk])), html=True)

    def test_request_and_equipment_targets_use_their_list_modal(self):
        req = SessionRequest.objects.create(lab=self.lab_a, instructor=self.inst, subject='Prog',
                                            date=date.today() + timedelta(days=2), start_time=time(9), end_time=time(10))
        services.notify_reservation_submitted(req)
        self.assertEqual(Notification.objects.get(user=self.admin, notification_type='reservation_submitted').target_url,
                         f"{reverse('manage_requests')}?open={req.pk}")
        page = self.get(self.admin, f"{reverse('manage_requests')}?open={req.pk}")
        self.assertContains(page, marker(reverse('request_detail', args=[req.pk])), html=True)

        item = InventoryItem.objects.create(name='Projector', category='AV', quantity=1, condition='damaged', lab=self.lab_a)
        eq = EquipmentIssue.objects.create(equipment=item, description='No lamp')
        services.notify_equipment_issue_reported(eq)
        self.assertEqual(Notification.objects.get(user=self.admin, notification_type='pc_maintenance').target_url,
                         f"{reverse('equipment_issues')}?open={eq.pk}")
        # The old Equipment reports page is now a redirect to Manage Issues
        # (Report type = Equipment); the report to open survives it.
        self.client.force_login(self.admin)
        page = self.client.get(f"{reverse('equipment_issues')}?open={eq.pk}", follow=True)
        self.assertEqual(page.redirect_chain[-1][0], f"{reverse('issues')}?report_type=equipment&open_equipment={eq.pk}")
        self.assertContains(page, marker(reverse('equipment_issue_detail', args=[eq.pk])), html=True)

    # ------------------------------------------------------------- scope / safety
    def test_out_of_scope_open_never_renders_the_item(self):
        page = self.get(self.inch_b, f'/issues/?open={self.issue.pk}')  # Lab A issue, Lab B In-Charge
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'Projector dead zebra')
        self.assertEqual(self.client.get(reverse('issue_detail', args=[self.issue.pk]), **MODAL).status_code, 404)

        page = self.get(self.inst2, f'/issues/mine/?open={self.issue.pk}')  # someone else's report
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'Projector dead zebra')
        self.assertEqual(self.client.get(reverse('my_issue_detail', args=[self.issue.pk]), **MODAL).status_code, 404)

    def test_bad_open_values_render_no_marker(self):
        for value in ('abc', '', '-1', '1 OR 1=1', '<script>'):
            page = self.get(self.admin, f'/issues/?open={value}')
            self.assertEqual(page.status_code, 200, value)
            self.assertNotContains(page, '<div hidden data-auto-open-modal')  # (the shared JS names the attribute)

    def test_item_on_another_page_still_gets_a_marker(self):
        Issue.objects.bulk_create([Issue(lab=self.lab_a, reported_by=self.inst, title=f'n{i}') for i in range(15)])
        page = self.get(self.admin, f'/issues/?open={self.issue.pk}')  # oldest -> page 2 of 10/page
        self.assertNotIn(self.issue.pk, [i.pk for i in page.context['issues']])
        self.assertContains(page, marker(reverse('issue_detail', args=[self.issue.pk])), html=True)

    # ------------------------------------------------------------- old links still work
    def test_direct_detail_urls_still_render_full_pages(self):
        page = self.get(self.admin, reverse('issue_detail', args=[self.issue.pk]))
        self.assertContains(page, '<html')  # full page, not modal content
        self.assertContains(page, 'Projector dead zebra')
        page = self.get(self.inst, reverse('my_issue_detail', args=[self.issue.pk]))
        self.assertContains(page, '<html')
        self.assertContains(page, 'Projector dead zebra')

    def test_old_notifications_with_detail_urls_open_the_list_modal(self):
        cases = [
            (self.inst, f'/issues/mine/{self.issue.pk}/', f'/issues/mine/?open={self.issue.pk}'),
            (self.admin, f'/issues/{self.issue.pk}/', f'/issues/?open={self.issue.pk}'),
            (self.admin, reverse('pc_status'), reverse('pc_status')),                  # not a modal detail: unchanged
            (self.admin, reverse('roster_list'), reverse('roster_list')),
        ]
        for user, stored, expected in cases:
            notif = Notification.objects.create(user=user, title='old', target_url=stored)
            self.assertEqual(self.open(user, notif)['Location'], expected, stored)
        notif = Notification.objects.create(user=self.admin, title='bad', target_url='https://evil.example/issues/1/')
        self.assertEqual(self.open(self.admin, notif)['Location'], reverse('alerts'))
