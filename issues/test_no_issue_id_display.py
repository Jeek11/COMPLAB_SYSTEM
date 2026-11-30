"""Manage issues shows no "#<id>": rows, modal, confirmations and messages
identify an issue by title (and lab). Ids stay in URLs, checkbox values,
?open=, the activity log and the export's "ID" column."""
import re
from datetime import time
from html.parser import HTMLParser
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from issues.models import Issue
from labs.models import Lab

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
BS = chr(92)
# A single-quoted JS string literal (escapes allowed). A raw quote inside the
# title would end the string early and this pattern would no longer match.
JS_STR = "'(?:[^'" + BS * 2 + "]|" + BS * 2 + ".)*'"
CONFIRM_CALL = re.compile(
    'compulabConfirmSubmit' + BS + '(this, ' + BS + '{title: ' + JS_STR + ', text: ' + JS_STR + ", icon: '")


class _Onsubmits(HTMLParser):
    def __init__(self):
        super().__init__()
        self.handlers = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form' and attrs.get('onsubmit'):
            self.handlers.append((attrs.get('action'), attrs['onsubmit']))


def onsubmits(html):
    parser = _Onsubmits()
    parser.feed(html)
    return parser.handlers


def shows_hash_id(html, pk):
    return re.search('#' + str(pk) + '(?![0-9A-Za-z])', html) is not None


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class NoIssueIdDisplayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21))
        cls.admin = mk(email='nh-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ic = mk(email='nh-ic@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab,
                    email_verified=True)
        cls.rep = mk(email='nh-rep@x.test', password='pw-12345678', role='instructor', email_verified=True)

    def setUp(self):
        now = timezone.now()
        self.res = Issue.objects.create(lab=self.lab, reported_by=self.rep, title='Monitor dead',
                                        status='resolved', resolved_at=now)
        self.odd = Issue.objects.create(lab=self.lab, reported_by=self.rep, title='Bob\'s "noisy" fan',
                                        status='resolved', resolved_at=now)
        self.open = Issue.objects.create(lab=self.lab, reported_by=self.rep, title='Keyboard', status='open')

    def page(self, user, url, **extra):
        self.client.force_login(user)
        response = self.client.get(url, **extra)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def messages_of(self, response):
        return [str(m) for m in response.context['messages']]

    def test_list_and_modal_show_no_hash_id_but_keep_ids_where_needed(self):
        html = self.page(self.admin, reverse('issues'))
        for issue in (self.res, self.odd, self.open):
            self.assertFalse(shows_hash_id(html, issue.pk), issue.title)
            self.assertIn(f'class="js-row-check" value="{issue.pk}"', html)        # bulk ids
            self.assertIn(f'href="{reverse("issue_detail", args=[issue.pk])}"', html)  # View still opens it
        self.client.post(reverse('issue_archive', args=[self.res.pk]))
        html = self.page(self.admin, reverse('issues') + '?view=archived')
        self.assertFalse(shows_hash_id(html, self.res.pk))
        self.assertIn(reverse('issue_restore', args=[self.res.pk]), html)
        for issue in (self.res, self.open):
            modal = self.page(self.admin, reverse('issue_detail', args=[issue.pk]), **MODAL)
            self.assertFalse(shows_hash_id(modal, issue.pk))
        # ?open=<pk> is unchanged
        html = self.page(self.admin, reverse('issues') + f'?open={self.open.pk}')
        self.assertIn(f'data-auto-open-modal="{reverse("issue_detail", args=[self.open.pk])}"', html)

    def test_confirmations_use_title_and_lab_and_survive_quotes(self):
        html = self.page(self.admin, reverse('issues'))
        handlers = onsubmits(html)
        self.assertTrue(handlers)
        for action, js in handlers:
            self.assertRegex(js, CONFIRM_CALL, action)  # every dialog is valid JS
        odd = {a: js for a, js in handlers if a.startswith(f'/issues/{self.odd.pk}/')}
        esc_title = 'Bob' + BS + 'u0027s ' + BS + 'u0022noisy' + BS + 'u0022 fan'
        self.assertIn("title: 'Archive " + BS + 'u0027' + esc_title + BS + "u0027 (Lab 01)?'",
                      odd[reverse('issue_archive', args=[self.odd.pk])])
        self.assertIn("title: 'Permanently delete " + BS + 'u0027' + esc_title + BS + "u0027 (Lab 01)?'",
                      odd[reverse('issue_delete', args=[self.odd.pk])])
        delete_open = dict(handlers)[reverse('issue_delete', args=[self.open.pk])]
        self.assertIn('This issue is still Open.', delete_open)
        self.assertIn('This can' + BS + 'u0027t be undone.', delete_open)
        # Restore dialog (Archived view)
        self.client.post(reverse('issue_archive', args=[self.odd.pk]))
        html = self.page(self.admin, reverse('issues') + '?view=archived')
        restore = dict(onsubmits(html))[reverse('issue_restore', args=[self.odd.pk])]
        self.assertRegex(restore, CONFIRM_CALL)
        self.assertIn("title: 'Restore " + BS + 'u0027' + esc_title + BS + "u0027 (Lab 01)?'", restore)

    def test_messages_name_the_title_not_the_id(self):
        self.client.force_login(self.admin)
        r = self.client.post(reverse('issue_archive', args=[self.res.pk]), follow=True)
        self.assertEqual(self.messages_of(r), ["'Monitor dead' archived."])
        r = self.client.post(reverse('issue_archive', args=[self.res.pk]), follow=True)
        self.assertEqual(self.messages_of(r), ["'Monitor dead' is already archived."])
        r = self.client.post(reverse('issue_restore', args=[self.res.pk]), follow=True)
        self.assertEqual(self.messages_of(r), ["'Monitor dead' restored."])
        r = self.client.post(reverse('issue_delete', args=[self.open.pk]), follow=True)
        self.assertEqual(self.messages_of(r), ["'Keyboard' deleted."])
        r = self.client.post(reverse('issues_bulk_archive'), {'selected_ids': [self.res.pk, self.odd.pk]}, follow=True)
        self.assertEqual(self.messages_of(r), ['2 archived.'])
        r = self.client.post(reverse('issues_bulk_delete'), {'selected_ids': [self.res.pk]}, follow=True)
        self.assertEqual(self.messages_of(r), ['1 issue deleted.'])
        self.assertFalse(Issue.objects.filter(pk__in=[self.res.pk, self.open.pk]).exists())
        # the activity log keeps the id for audit
        self.assertEqual(ActivityLog.objects.get(action='issue_delete', details__contains='Keyboard').details,
                         f"Issue #{self.open.pk} 'Keyboard' deleted by {self.admin.display_name}")

    def test_export_first_column_is_id(self):
        from openpyxl import load_workbook
        self.client.force_login(self.admin)
        r = self.client.get(reverse('issues_export') + '?format=xlsx')
        rows = [list(x) for x in load_workbook(BytesIO(r.content))['Issues'].iter_rows(values_only=True)]
        start = next(i for i, row in enumerate(rows) if row and row[0] == 'ID')
        self.assertEqual(rows[start][1], 'Title')
        ids = {row[0] for row in rows[start + 1:] if row[0] is not None}
        self.assertEqual(ids, {self.res.pk, self.odd.pk, self.open.pk})

    def test_incharge_permissions_unchanged(self):
        html = self.page(self.ic, reverse('issues'))
        self.assertIn(reverse('issue_archive', args=[self.res.pk]), html)
        self.assertNotIn('/delete/', html)
        self.assertEqual(self.client.post(reverse('issue_delete', args=[self.open.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('issues_bulk_delete'),
                                          {'selected_ids': [self.open.pk]}).status_code, 403)
        self.assertTrue(Issue.objects.filter(pk=self.open.pk).exists())
