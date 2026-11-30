"""Who can be assigned an issue (the lab's In-Charge + Instructors), and what an
assigned Instructor can do from My issue reports (view / limited update /
resolve), with permissions and notifications."""
from datetime import time

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from issues.assignment import eligible_assignees, is_eligible_assignee
from issues.models import Issue
from labs.models import Lab, PC
from notifications.models import Notification

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class AssignmentRuleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab1 = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(7), closing_time=time(21))
        cls.pc = PC.objects.create(lab=cls.lab1, pc_id='L1-01', status='online')
        cls.admin = mk(email='ar-admin@x.test', password='pw-12345678', role='admin', email_verified=True,
                       first_name='Ada', last_name='Admin')
        cls.admin2 = mk(email='ar-admin2@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ic1 = mk(email='ar-ic1@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab1,
                     email_verified=True, first_name='Ian', last_name='One')
        cls.ic2 = mk(email='ar-ic2@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab2,
                     email_verified=True, first_name='Iris', last_name='Two')
        cls.reporter = mk(email='ar-rep@x.test', password='pw-12345678', role='instructor', email_verified=True,
                          first_name='Rita', last_name='Reporter')
        cls.tech = mk(email='ar-tech@x.test', password='pw-12345678', role='instructor', email_verified=True,
                      first_name='Tom', last_name='Tech')
        cls.other = mk(email='ar-other@x.test', password='pw-12345678', role='instructor', email_verified=True)
        cls.gone = mk(email='ar-gone@x.test', password='pw-12345678', role='instructor', is_active=False)
        cls.student = mk(email='ar-stu@x.test', password='pw-12345678', role='student', id_number='S-1')

    def setUp(self):
        self.issue = Issue.objects.create(lab=self.lab1, pc=self.pc, reported_by=self.reporter,
                                          title='Monitor dead', notes='STAFF-ONLY-NOTE')

    def login(self, user):
        self.client.force_login(user)

    def assign(self, actor, assignee):
        self.login(actor)
        return self.client.post(reverse('issue_assign', args=[self.issue.pk]), {'assigned_technician': assignee.pk})

    def assign_to_tech(self):
        Issue.objects.filter(pk=self.issue.pk).update(assigned_technician=self.tech, status='assigned')
        self.issue.refresh_from_db()

    # ------------------------------------------------------------- Rule 1
    def test_eligible_list_for_a_lab_01_issue(self):
        eligible = list(eligible_assignees(self.lab1))
        self.assertEqual(eligible[0], self.ic1)  # In-Charge first
        self.assertEqual(set(eligible), {self.ic1, self.reporter, self.tech, self.other})
        for no in (self.admin, self.ic2, self.gone, self.student):
            self.assertFalse(is_eligible_assignee(no, self.lab1), no.email)

    def test_staff_detail_dropdown_labels(self):
        self.login(self.ic1)
        html = self.client.get(reverse('issue_detail', args=[self.issue.pk]), **MODAL).content.decode()
        self.assertIn('Ian One (Lab In-Charge · Lab 01) (you)', html)
        self.assertIn('Tom Tech (Instructor)', html)
        self.assertNotIn('Ada Admin', html)
        self.assertNotIn('Iris Two', html)
        self.assertLess(html.index('Ian One'), html.index('Tom Tech'))  # In-Charge first

    def test_staff_create_form_offers_incharges_and_instructors_only(self):
        self.login(self.admin)
        html = self.client.get(reverse('issue_create')).content.decode()
        self.assertIn('Tom Tech (Instructor)', html)
        self.assertIn('data-role="incharge"', html)
        self.assertNotIn('(Admin)', html)
        data = {'lab': self.lab1.pk, 'title': 'T', 'description': 'D', 'issue_type': 'other', 'priority': 'low',
                'status': 'open'}
        self.client.post(reverse('issue_create'), {**data, 'assigned_technician': self.ic2.pk})
        self.assertFalse(Issue.objects.filter(title='T').exists())  # other lab's In-Charge refused
        self.client.post(reverse('issue_create'), {**data, 'assigned_technician': self.tech.pk})
        self.assertEqual(Issue.objects.get(title='T').assigned_technician, self.tech)

    def test_issue_assign_rejects_ineligible(self):
        for bad in (self.admin2, self.ic2, self.student, self.gone):
            self.assign(self.admin, bad)
            self.issue.refresh_from_db()
            self.assertIsNone(self.issue.assigned_technician, bad.email)
            self.assertEqual(self.issue.status, 'open')
        self.assertFalse(Notification.objects.filter(title__contains='assigned').exists())

    def test_issue_assign_to_incharge_or_instructor_notifies_once_each(self):
        self.assign(self.admin, self.tech)
        self.issue.refresh_from_db()
        self.assertEqual((self.issue.assigned_technician, self.issue.status), (self.tech, 'assigned'))
        to_tech = Notification.objects.get(user=self.tech)
        self.assertTrue(to_tech.title.startswith('Issue assigned to you'))
        self.assertEqual(to_tech.target_url, f"{reverse('my_issues')}?open={self.issue.pk}")
        self.assertEqual(Notification.objects.filter(user=self.reporter).count(), 1)
        Notification.objects.all().delete()
        self.assign(self.admin, self.ic1)
        self.assertEqual(Notification.objects.filter(user=self.ic1).count(), 1)
        self.assertEqual(Notification.objects.filter(user=self.reporter).count(), 1)

    def test_reporter_who_is_also_assignee_is_notified_once(self):
        self.assign(self.admin, self.reporter)
        self.assertEqual(Notification.objects.filter(user=self.reporter).count(), 1)
        self.assertTrue(Notification.objects.get(user=self.reporter).title.startswith('Issue assigned to you'))

    # ------------------------------------------------------------- Rule 2
    def test_incharge_self_assign_and_scope(self):
        self.assign(self.ic1, self.ic1)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.assigned_technician, self.ic1)
        self.assertEqual(self.assign(self.ic2, self.ic2).status_code, 404)  # other lab
        self.assertEqual(self.assign(self.tech, self.tech).status_code, 403)  # instructors can't assign

    # ------------------------------------------------------------- Rule 3A: list
    def test_assigned_issue_in_my_issue_reports(self):
        self.assign_to_tech()
        Issue.objects.create(lab=self.lab1, reported_by=self.tech, title='My own report')
        self.login(self.tech)
        response = self.client.get(reverse('my_issues'))
        titles = [i.title for i in response.context['issues']]
        self.assertEqual(sorted(titles), ['Monitor dead', 'My own report'])
        self.assertContains(response, 'Assigned to you', count=1)
        self.assertContains(response, '<td>You</td>', count=1)
        cards = {c['label']: c['count'] for c in response.context['summary_cards']}
        self.assertEqual((cards['Total reports'], cards['Assigned'], cards['Open']), (2, 1, 1))
        html = response.content.decode()
        self.assertNotIn(reverse('my_issue_delete', args=[self.issue.pk]), html)  # assigned-only: no delete
        self.assertNotIn(f'class="js-row-check" value="{self.issue.pk}"', html)
        mine = Issue.objects.get(title='My own report')
        self.assertIn(reverse('my_issue_delete', args=[mine.pk]), html)
        # deleting still works on their own report, and can't hide the assigned one
        self.client.post(reverse('my_issue_delete', args=[mine.pk]))
        mine.refresh_from_db()
        self.assertTrue(mine.hidden_by_reporter)
        self.assertEqual(self.client.post(reverse('my_issue_delete', args=[self.issue.pk])).status_code, 404)

    def test_other_instructor_does_not_see_it(self):
        self.assign_to_tech()
        self.login(self.other)
        self.assertNotContains(self.client.get(reverse('my_issues')), 'Monitor dead')
        self.assertEqual(self.client.get(reverse('my_issue_detail', args=[self.issue.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('my_issue_update', args=[self.issue.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('my_issue_resolve', args=[self.issue.pk]),
                                          {'resolution_notes': 'x'}).status_code, 404)
        for name in ('issue_update', 'issue_resolve', 'issue_assign', 'issue_detail'):
            self.assertEqual(self.client.get(reverse(name, args=[self.issue.pk])).status_code, 403, name)

    # ------------------------------------------------------------- Rule 3B/C: view, update, resolve
    def test_assignee_view_shows_update_and_resolve_only(self):
        self.assign_to_tech()
        self.login(self.tech)
        html = self.client.get(reverse('my_issue_detail', args=[self.issue.pk]), **MODAL).content.decode()
        self.assertIn(reverse('my_issue_update', args=[self.issue.pk]), html)
        self.assertIn(reverse('my_issue_resolve', args=[self.issue.pk]), html)
        self.assertIn('Rita Reporter', html)
        for absent in ('Assign to technician', 'STAFF-ONLY-NOTE', 'Internal notes', 'Delete report',
                       reverse('issue_assign', args=[self.issue.pk])):
            self.assertNotIn(absent, html)

    def test_reporter_only_view_is_read_only(self):
        self.assign_to_tech()
        self.login(self.reporter)
        html = self.client.get(reverse('my_issue_detail', args=[self.issue.pk]), **MODAL).content.decode()
        self.assertNotIn('Update issue', html)
        self.assertNotIn('Mark as resolved', html)
        self.assertEqual(self.client.get(reverse('my_issue_update', args=[self.issue.pk])).status_code, 404)

    def test_assignee_limited_update(self):
        self.assign_to_tech()
        self.login(self.tech)
        page = self.client.get(reverse('my_issue_update', args=[self.issue.pk]), **MODAL).content.decode()
        self.assertNotIn('name="notes"', page)
        self.assertIn('<option value="in_progress"', page)
        self.assertNotIn('<option value="resolved"', page)
        self.assertNotIn('<option value="open"', page)
        url = reverse('my_issue_update', args=[self.issue.pk])
        r = self.client.post(url, {'status': 'resolved', 'issue_type': 'other', 'priority': 'medium'}, **MODAL)
        self.assertContains(r, 'Mark as resolved')  # refused with the pointer
        self.client.post(url, {'status': 'open', 'issue_type': 'other', 'priority': 'medium'}, **MODAL)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'assigned')
        r = self.client.post(url, {'status': 'in_progress', 'issue_type': 'network', 'priority': 'high',
                                   'notes': 'tampered', 'title': 'tampered'}, **MODAL)
        self.assertTrue(r.json()['success'])
        self.issue.refresh_from_db()
        self.assertEqual((self.issue.status, self.issue.issue_type, self.issue.priority, self.issue.notes, self.issue.title),
                         ('in_progress', 'network', 'high', 'STAFF-ONLY-NOTE', 'Monitor dead'))
        self.assertTrue(Notification.objects.filter(user=self.reporter, title__startswith='Issue status updated').exists())

    def test_assignee_resolve_requires_notes_and_notifies_reporter_and_staff_once(self):
        self.assign_to_tech()
        self.login(self.tech)
        url = reverse('my_issue_resolve', args=[self.issue.pk])
        self.client.post(url, {'resolution_notes': '  '})
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'assigned')
        self.client.post(url, {'resolution_notes': 'Replaced the cable.'})
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, 'resolved')
        self.assertIsNotNone(self.issue.resolved_at)
        resolved = Notification.objects.filter(notification_type='issue_resolved')
        self.assertEqual(sorted(resolved.values_list('user__email', flat=True)),
                         ['ar-admin2@x.test', 'ar-admin@x.test', 'ar-ic1@x.test', 'ar-rep@x.test'])
        self.assertFalse(resolved.filter(user=self.tech).exists())  # the actor is skipped
        self.assertFalse(resolved.filter(user=self.ic2).exists())   # other lab's In-Charge isn't told

    # ------------------------------------------------------------- Rule 3D / Rule 5
    def test_reassign_away_removes_access(self):
        self.assign_to_tech()
        self.assign(self.admin, self.ic1)
        self.login(self.tech)
        self.assertEqual(self.client.get(reverse('my_issue_update', args=[self.issue.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('my_issue_resolve', args=[self.issue.pk]),
                                          {'resolution_notes': 'x'}).status_code, 404)
        self.assertNotContains(self.client.get(reverse('my_issues')), 'Monitor dead')

    def test_existing_ineligible_assignee_is_kept_and_flagged(self):
        Issue.objects.filter(pk=self.issue.pk).update(assigned_technician=self.admin, status='assigned')
        self.login(self.ic1)
        html = self.client.get(reverse('issue_detail', args=[self.issue.pk]), **MODAL).content.decode()
        self.assertIn('Current assignee is no longer eligible. Reassign to the lab', html)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.assigned_technician, self.admin)  # not changed by viewing
        self.assign(self.ic1, self.tech)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.assigned_technician, self.tech)
