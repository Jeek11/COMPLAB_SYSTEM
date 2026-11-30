"""Instructors report issues but never choose who handles them; only Admin /
Lab In-Charge assign (issue_assign). Unassigned issues display and count fine."""
from datetime import time

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from issues.models import Issue
from labs.models import Lab, PC
from notifications.models import Notification

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class InstructorNoAssignTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab_a = Lab.objects.create(name='Lab A', opening_time=time(7), closing_time=time(21))
        cls.lab_b = Lab.objects.create(name='Lab B', opening_time=time(7), closing_time=time(21))
        cls.lab_c = Lab.objects.create(name='Lab C', opening_time=time(7), closing_time=time(21))  # no In-Charge
        cls.pc = PC.objects.create(lab=cls.lab_a, pc_id='A-01', status='online')
        cls.admin = mk(email='na-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.admin2 = mk(email='na-admin2@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.inch_a = mk(email='na-ia@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab_a,
                        email_verified=True, first_name='Ian', last_name='Charge')
        cls.inch_b = mk(email='na-ib@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab_b,
                        email_verified=True)
        cls.inst = mk(email='na-in@x.test', password='pw-12345678', role='instructor', email_verified=True)

    def report(self, lab=None, **extra):
        self.client.force_login(self.inst)
        # A general laboratory report (no PC): a PC would require its affected equipment.
        data = {'lab': (lab or self.lab_a).pk, 'pc': '',
                'title': 'Keyboard dead', 'description': 'No keys work.', 'issue_type': 'hardware',
                'priority': 'high'}
        if data['pc']:
            data['blocks_pc_use'] = 'no'   # Phase 4: asked when a PC is chosen
        data.update(extra)
        return self.client.post(reverse('issue_create'), data, **MODAL)

    def reported_to(self, issue):
        # An Instructor's report now waits for review: "issue_pending" (Part 6).
        return set(Notification.objects.filter(notification_type='issue_pending', title__contains=issue.title)
                   .values_list('user__email', flat=True))

    # ------------------------------------------------------------- report form
    def test_instructor_form_has_no_assignee_field(self):
        self.client.force_login(self.inst)
        page = self.client.get(reverse('issue_create'), **MODAL)
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'name="assigned_technician"')
        self.assertNotContains(page, 'Assigned to')
        self.assertContains(page, 'Your report starts as Pending confirmation.')

    def test_staff_form_keeps_its_assignee_field(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('issue_create'), **MODAL), 'name="assigned_technician"')

    def test_instructor_report_is_open_unassigned_and_notifies_admins_and_lab_incharge_once(self):
        # Since the report review step: saved as Pending confirmation, unassigned.
        response = self.report()
        self.assertEqual(response.json()['success'], True)
        self.assertEqual(response.json()['swal']['sent_to'],
                         'Pending confirmation. The Admin and the Lab In-Charge will review it')
        issue = Issue.objects.get(reported_by=self.inst)
        self.assertEqual((issue.status, issue.assigned_technician), ('pending', None))
        self.assertEqual(self.reported_to(issue), {'na-admin@x.test', 'na-admin2@x.test', 'na-ia@x.test'})
        self.assertEqual(Notification.objects.filter(notification_type='issue_pending').count(), 3)  # once each
        self.assertFalse(Notification.objects.filter(notification_type='issue_reported').exists())

    def test_lab_without_incharge_still_notifies_admins(self):
        self.report(lab=self.lab_c, title='Lab C issue')
        issue = Issue.objects.get(title='Lab C issue')
        self.assertEqual(self.reported_to(issue), {'na-admin@x.test', 'na-admin2@x.test'})

    def test_tampered_assignee_and_status_are_ignored(self):
        self.report(assigned_technician=self.admin.pk, status='resolved')
        issue = Issue.objects.get(reported_by=self.inst)
        self.assertIsNone(issue.assigned_technician)
        self.assertEqual(issue.status, 'pending')          # waits for review, whatever was posted
        self.assertIsNone(issue.resolved_at)

    # ------------------------------------------------------------- staff-only actions
    def test_instructor_cannot_assign_update_or_resolve(self):
        issue = Issue.objects.create(lab=self.lab_a, reported_by=self.inst, title='Mine')
        self.client.force_login(self.inst)
        for name, data in (('issue_assign', {'assigned_technician': self.admin.pk}),
                           ('issue_update', {'status': 'open', 'issue_type': 'other', 'priority': 'low'}),
                           ('issue_resolve', {'resolution_notes': 'done'})):
            self.assertEqual(self.client.post(reverse(name, args=[issue.pk]), data).status_code, 403, name)
        issue.refresh_from_db()
        self.assertEqual((issue.assigned_technician, issue.status), (None, 'open'))

    def test_staff_assign_notifies_reporter_and_assignee(self):
        issue = Issue.objects.create(lab=self.lab_a, reported_by=self.inst, title='Projector')
        for staff in (self.admin, self.inch_a):
            Notification.objects.all().delete()
            Issue.objects.filter(pk=issue.pk).update(assigned_technician=None, status='open')
            self.client.force_login(staff)
            self.client.post(reverse('issue_assign', args=[issue.pk]), {'assigned_technician': self.inch_a.pk})
            issue.refresh_from_db()
            self.assertEqual((issue.assigned_technician, issue.status), (self.inch_a, 'assigned'))
            self.assertTrue(Notification.objects.filter(user=self.inst, title__startswith='Your issue report was assigned').exists())
            if staff != self.inch_a:  # the assignee isn't told about their own action
                self.assertTrue(Notification.objects.filter(user=self.inch_a, title__startswith='Issue assigned to you').exists())
        self.client.force_login(self.inch_b)  # another lab's In-Charge
        self.assertEqual(self.client.post(reverse('issue_assign', args=[issue.pk]),
                                          {'assigned_technician': self.inch_b.pk}).status_code, 404)

    # ------------------------------------------------------------- display / counts
    def test_unassigned_display_and_counts(self):
        unassigned = Issue.objects.create(lab=self.lab_a, reported_by=self.inst, title='Nobody yet')
        Issue.objects.create(lab=self.lab_a, reported_by=self.inst, title='Has one', assigned_technician=self.inch_a,
                             status='assigned')
        self.client.force_login(self.inst)
        mine = self.client.get(reverse('my_issues'))
        self.assertContains(mine, 'Not yet assigned')
        self.assertEqual({c['label']: c['count'] for c in mine.context['summary_cards']}['Assigned'], 1)

        self.client.force_login(self.inch_a)  # own lab's unassigned issues are in scope
        manage = self.client.get(reverse('issues'))
        self.assertIn(unassigned.pk, [i.pk for i in manage.context['issues']])
        self.assertContains(manage, 'Unassigned')
        detail = self.client.get(reverse('issue_detail', args=[unassigned.pk]), **MODAL)
        self.assertContains(detail, 'Unassigned')
        self.assertContains(detail, reverse('issue_assign', args=[unassigned.pk]))  # Assign section unchanged

        self.client.force_login(self.admin)
        for name in ('analytics', 'admin_dashboard', 'issues'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.client.force_login(self.inch_a)
        self.assertEqual(self.client.get(reverse('incharge_dashboard')).status_code, 200)

    def test_existing_assignees_are_left_alone(self):
        issue = Issue.objects.create(lab=self.lab_a, reported_by=self.inst, title='Old', assigned_technician=self.inch_a)
        self.client.force_login(self.inst)
        self.client.get(reverse('my_issues'))
        issue.refresh_from_db()
        self.assertEqual(issue.assigned_technician, self.inch_a)
        self.assertContains(self.client.get(reverse('my_issues')), 'Ian Charge')
