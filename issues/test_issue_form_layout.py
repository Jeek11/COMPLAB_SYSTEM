"""Report / Log issue + Update issue layout (UI only): every role keeps exactly
its fields, values and defaults; Type / Priority are radio "pills" posting the
same values the old selects did; server behaviour is unchanged."""
import re
from datetime import time

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from issues.models import Issue
from labs.models import Lab, PC
from notifications.models import Notification

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
TYPES = ['hardware', 'network', 'software', 'power', 'peripheral', 'facility', 'other']


def field_names(html):
    form = html.split('enctype="multipart/form-data"', 1)[1].split('</form>', 1)[0]
    names = set(re.findall(r'<(?:input|select|textarea)[^>]*\sname="([^"]+)"', form))
    names.discard('csrfmiddlewaretoken')
    return names


def radio_values(html, name):
    return re.findall(rf'<input class="ir2-pill-input" type="radio" name="{name}" id="[^"]+" value="([^"]+)"', html)


def checked(html, name):
    return re.findall(rf'type="radio" name="{name}" id="[^"]+" value="([^"]+)" checked', html)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class IssueFormLayoutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab = Lab.objects.create(name='Lab A', opening_time=time(7), closing_time=time(21))
        cls.pc = PC.objects.create(lab=cls.lab, pc_id='A-01', status='online')
        cls.admin = mk(email='fl-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.inch = mk(email='fl-ic@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab,
                      email_verified=True)
        cls.inst = mk(email='fl-in@x.test', password='pw-12345678', role='instructor', email_verified=True)

    def get(self, user, url, modal=False):
        self.client.force_login(user)
        response = self.client.get(url, **(MODAL if modal else {}))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def base(self, **extra):
        return {'lab': self.lab.pk, 'pc': self.pc.pk, 'title': 'Keyboard dead', 'description': 'No keys work.',
                'issue_type': 'hardware', 'priority': 'high', 'blocks_pc_use': 'no', **extra}

    # ------------------------------------------------------------- fields per role
    def test_each_role_keeps_exactly_its_fields(self):
        # Phase 4: "Blocks PC use?" (asked when a PC is chosen) for every role
        common = {'lab', 'pc', 'title', 'description', 'issue_type', 'priority'}
        for modal in (False, True):
            html = self.get(self.inst, reverse('issue_create'), modal)
            # Instructors (report review step): what the report is about, the
            # affected equipment of the chosen PC or a typed-in name + category,
            # and the non-binding "Is the PC still usable?" hint. The reviewer
            # decides "Block this PC?", so the instructor form has no blocks_pc_use.
            # Instructors: Laboratory, PC and the PC's affected equipment only.
            self.assertEqual(field_names(html), common | {'asset'})
            for staff in (self.admin, self.inch):
                html = self.get(staff, reverse('issue_create'), modal)
                # staff also get the optional Equipment link (inventory Phase 3)
                self.assertEqual(field_names(html), common | {'blocks_pc_use', 'assigned_technician', 'status', 'asset'})
                self.assertIn('<select name="status"', html)
                self.assertIn('<select name="assigned_technician"', html)

    def test_pills_post_the_same_values_and_defaults(self):
        for user in (self.inst, self.admin, self.inch):
            html = self.get(user, reverse('issue_create'))
            self.assertEqual(radio_values(html, 'issue_type'), TYPES)
            self.assertEqual(radio_values(html, 'priority'), ['low', 'medium', 'high'])
            self.assertEqual(checked(html, 'issue_type'), ['other'])
            self.assertEqual(checked(html, 'priority'), ['medium'])
            self.assertIn('<legend class="form-label">Priority</legend>', html)
            self.assertIn('ir2-pill ir2-pill--high', html)  # badge colours

    def test_layout_text_per_role(self):
        html = self.get(self.inst, reverse('issue_create'))
        self.assertIn('Report a new issue', html)
        self.assertIn('Where is the problem?', html)
        self.assertIn('What happened?', html)
        self.assertNotIn('Handling', html)
        self.assertIn('Your report starts as Pending confirmation.', html)
        self.assertIn('Send report', html)
        for unwanted in ('What happens next', 'Which priority', 'Your recent reports'):
            self.assertNotIn(unwanted, html)
        staff = self.get(self.admin, reverse('issue_create'))
        self.assertIn('Handling', staff)
        self.assertIn('Log issue', staff)
        self.assertNotIn('Your report starts as Open', staff)
        self.assertIn('ir2--modal', self.get(self.inst, reverse('issue_create'), modal=True))

    # ------------------------------------------------------------- behaviour unchanged
    def test_instructor_post_with_pill_values(self):
        self.client.force_login(self.inst)
        response = self.client.post(reverse('issue_create'), self.base(issue_type='network', priority='low', pc=''))
        issue = Issue.objects.get(reported_by=self.inst)
        self.assertRedirects(response, f"{reverse('issue_create')}?submitted={issue.pk}", fetch_redirect_response=False)
        # Saved as Pending confirmation (report review step); same recipients.
        self.assertEqual((issue.status, issue.assigned_technician, issue.issue_type, issue.priority),
                         ('pending', None, 'network', 'low'))
        self.assertEqual(set(Notification.objects.filter(notification_type='issue_pending')
                             .values_list('user__email', flat=True)), {'fl-admin@x.test', 'fl-ic@x.test'})

    def test_staff_post_with_pill_values(self):
        for staff, status in ((self.admin, 'in_progress'), (self.inch, 'open')):
            self.client.force_login(staff)
            response = self.client.post(reverse('issue_create'),
                                        self.base(title=f'by {staff.role}', assigned_technician=self.inch.pk, status=status))
            self.assertRedirects(response, reverse('issues'), fetch_redirect_response=False)
            issue = Issue.objects.get(title=f'by {staff.role}')
            self.assertEqual((issue.status, issue.assigned_technician, issue.issue_type, issue.priority),
                             (status, self.inch, 'hardware', 'high'))
        self.client.force_login(self.admin)  # staff assignee rule unchanged
        response = self.client.post(reverse('issue_create'), self.base(title='no assignee', status='open'))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Issue.objects.filter(title='no assignee').exists())

    def test_update_issue_same_fields_and_saves(self):
        issue = Issue.objects.create(lab=self.lab, reported_by=self.inst, title='Upd', assigned_technician=self.inch,
                                     status='assigned', issue_type='power', priority='low')
        html = self.get(self.admin, reverse('issue_update', args=[issue.pk]), modal=True)
        self.assertEqual(field_names(html), {'status', 'issue_type', 'priority', 'notes', 'asset'})
        self.assertEqual(checked(html, 'issue_type'), ['power'])
        self.assertEqual(checked(html, 'priority'), ['low'])
        self.assertNotIn('<option value="resolved"', html)  # same "Resolved" handling
        self.client.force_login(self.admin)
        response = self.client.post(reverse('issue_update', args=[issue.pk]),
                                    {'status': 'in_progress', 'issue_type': 'network', 'priority': 'high', 'notes': 'x'}, **MODAL)
        self.assertTrue(response.json()['success'])
        issue.refresh_from_db()
        self.assertEqual((issue.status, issue.issue_type, issue.priority, issue.notes), ('in_progress', 'network', 'high', 'x'))
