"""Manage issues: Archive / Restore (Admin + In-Charge in scope), permanent
Delete (Admin only), and the Excel / PDF exports (staff + instructor)."""
from datetime import time
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from issues.models import Issue
from labs.models import Lab, PC
from notifications.models import Notification

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def _xlsx_rows(response):
    """Data rows of the exported sheet (below the header row '#')."""
    from openpyxl import load_workbook
    wb = load_workbook(BytesIO(response.content))
    ws = wb['Issues']
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    start = next(i for i, r in enumerate(rows) if r and r[0] in ('ID', '#'))  # staff: ID; instructor: #
    return ws, rows[start], [r for r in rows[start + 1:] if any(v is not None for v in r)]


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class IssueArchiveDeleteExportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab1 = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(7), closing_time=time(21))
        cls.pc = PC.objects.create(lab=cls.lab1, pc_id='L1-01', status='online')
        cls.admin = mk(email='ad-admin@x.test', password='pw-12345678', role='admin', email_verified=True,
                       first_name='Ada', last_name='Admin')
        cls.ic1 = mk(email='ad-ic1@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab1,
                     email_verified=True, first_name='Ian', last_name='One')
        cls.ic2 = mk(email='ad-ic2@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab2,
                     email_verified=True)
        cls.rep = mk(email='ad-rep@x.test', password='pw-12345678', role='instructor', email_verified=True,
                     first_name='Rita', last_name='Reporter')
        cls.other = mk(email='ad-oth@x.test', password='pw-12345678', role='instructor', email_verified=True)

    def setUp(self):
        now = timezone.now()
        mk = Issue.objects.create
        self.r1 = mk(lab=self.lab1, pc=self.pc, reported_by=self.rep, title='Monitor dead', status='resolved',
                     resolved_at=now, notes='STAFF-NOTE-1', resolution_notes='Swapped it')
        self.r2 = mk(lab=self.lab2, reported_by=self.rep, title='Lab 2 fan', status='resolved', resolved_at=now)
        self.o1 = mk(lab=self.lab1, reported_by=self.rep, title='Keyboard', status='open', notes='STAFF-NOTE-2')
        self.o2 = mk(lab=self.lab2, reported_by=self.other, title='Other lab mouse', status='open')

    def login(self, user):
        self.client.force_login(user)

    def post(self, name, *args, data=None, **extra):
        return self.client.post(reverse(name, args=args), data or {}, **extra)

    def list_ids(self, query=''):
        response = self.client.get(reverse('issues') + query)
        self.assertEqual(response.status_code, 200)
        return [i.pk for i in response.context['issues']], response

    # ------------------------------------------------------------- Archive
    def test_admin_archives_resolved_and_logs_it(self):
        self.login(self.admin)
        r = self.post('issue_archive', self.r2.pk, data={'next': reverse('issues') + '?status=resolved&page=1'})
        self.assertRedirects(r, reverse('issues') + '?status=resolved&page=1', fetch_redirect_response=False)
        self.r2.refresh_from_db()
        self.assertIsNotNone(self.r2.archived_at)
        self.assertEqual(self.r2.archived_by, self.admin)
        log = ActivityLog.objects.get(action='issue_archive')
        self.assertEqual(log.details, f"Issue #{self.r2.pk} 'Lab 2 fan' archived by Ada Admin")

    def test_incharge_scope_and_role_checks(self):
        self.login(self.ic1)
        self.post('issue_archive', self.r1.pk)
        self.r1.refresh_from_db()
        self.assertEqual(self.r1.archived_by, self.ic1)
        self.assertEqual(self.post('issue_archive', self.r2.pk).status_code, 404)  # other lab
        self.login(self.rep)
        self.assertEqual(self.post('issue_archive', self.r2.pk).status_code, 403)
        self.assertEqual(self.post('issues_bulk_archive', data={'selected_ids': [self.r2.pk]}).status_code, 403)
        self.client.logout()
        r = self.post('issue_archive', self.r2.pk)
        self.assertEqual(r.status_code, 302)
        self.assertIn('/accounts/login/', r['Location'])
        self.login(self.admin)
        self.assertEqual(self.client.get(reverse('issue_archive', args=[self.r2.pk])).status_code, 405)

    def test_unresolved_cannot_be_archived(self):
        self.login(self.admin)
        r = self.client.post(reverse('issue_archive', args=[self.o1.pk]), follow=True)
        self.assertContains(r, 'Only resolved issues can be archived.')
        self.o1.refresh_from_db()
        self.assertIsNone(self.o1.archived_at)

    def test_archived_list_view_and_restore(self):
        self.login(self.admin)
        self.post('issue_archive', self.r1.pk)
        ids, response = self.list_ids()
        self.assertNotIn(self.r1.pk, ids)
        tabs = {t['label']: t['count'] for t in response.context['view_tabs']}
        self.assertEqual(tabs, {'Active': 3, 'Pending confirmation': 0, 'Archived': 1})
        ids, response = self.list_ids('?view=archived')
        self.assertEqual(ids, [self.r1.pk])
        self.assertContains(response, 'by Ada Admin')
        self.assertContains(response, reverse('issue_restore', args=[self.r1.pk]))
        self.assertNotContains(response, reverse('issue_archive', args=[self.r1.pk]))
        # filters keep the view
        ids, _ = self.list_ids('?view=archived&lab=%d' % self.lab2.pk)
        self.assertEqual(ids, [])
        self.post('issue_restore', self.r1.pk)
        self.r1.refresh_from_db()
        self.assertIsNone(self.r1.archived_at)
        self.assertIsNone(self.r1.archived_by)
        self.assertTrue(ActivityLog.objects.filter(action='issue_restore').exists())
        self.assertIn(self.r1.pk, self.list_ids()[0])

    def test_reopening_by_update_or_assign_clears_archive(self):
        self.login(self.admin)
        Issue.objects.filter(pk=self.r1.pk).update(assigned_technician=self.ic1)
        self.post('issue_archive', self.r1.pk)
        self.client.post(reverse('issue_update', args=[self.r1.pk]),
                         {'status': 'in_progress', 'issue_type': 'other', 'priority': 'medium', 'notes': ''})
        self.r1.refresh_from_db()
        self.assertEqual(self.r1.status, 'in_progress')
        self.assertIsNone(self.r1.archived_at)
        # Assign on an archived resolved issue reopens it too.
        self.post('issue_archive', self.r2.pk)
        self.post('issue_assign', self.r2.pk, data={'assigned_technician': self.ic2.pk})
        self.r2.refresh_from_db()
        self.assertEqual(self.r2.status, 'assigned')
        self.assertIsNone(self.r2.archived_at)

    def test_archive_keeps_analytics_badge_and_instructor_view(self):
        self.login(self.admin)
        before = self.client.get(reverse('analytics'))
        self.post('issue_archive', self.r1.pk)
        after = self.client.get(reverse('analytics'))
        self.assertEqual(after.status_code, 200)
        self.assertEqual(before.context['maintenance_issues_pending'], after.context['maintenance_issues_pending'])
        self.assertEqual(after.context['open_issues_count'], 2)  # sidebar badge: open issues, unchanged
        self.login(self.rep)
        mine = self.client.get(reverse('my_issues'))
        self.assertIn(self.r1.pk, [i.pk for i in mine.context['issues']])
        self.assertEqual(self.client.get(reverse('my_issue_detail', args=[self.r1.pk])).status_code, 200)

    def test_bulk_archive_mixed_ids(self):
        self.login(self.ic1)  # r1 resolved (ok), o1 open (skip), r2 other lab (skip), 999 missing (skip)
        r = self.client.post(reverse('issues_bulk_archive'),
                             {'selected_ids': [self.r1.pk, self.o1.pk, self.r2.pk, 999999]}, follow=True)
        self.assertContains(r, '1 archived, 3 skipped.')
        self.assertEqual(list(Issue.objects.filter(archived_at__isnull=False).values_list('pk', flat=True)),
                         [self.r1.pk])

    def test_modal_archive_closes_and_returns_to_list_without_open(self):
        self.login(self.admin)
        r = self.post('issue_archive', self.r1.pk, data={'next': reverse('issues') + f'?open={self.r1.pk}&lab=1'},
                      **MODAL)
        self.assertEqual(r.json(), {'success': True, 'redirect': reverse('issues') + '?lab=1', 'navigate': True})
        r = self.post('issue_archive', self.r2.pk, data={'next': 'https://evil.example/issues/'})
        self.assertRedirects(r, reverse('issues'), fetch_redirect_response=False)  # off-site next ignored

    def test_detail_modal_buttons(self):
        self.login(self.admin)
        html = self.client.get(reverse('issue_detail', args=[self.r1.pk]), **MODAL).content.decode()
        self.assertIn(reverse('issue_archive', args=[self.r1.pk]), html)
        self.assertIn(reverse('issue_delete', args=[self.r1.pk]), html)
        # confirm texts: apostrophes are JS-escaped (a bare ' broke the onsubmit handler)
        self.assertIn("Archive \\u0027Monitor dead\\u0027 (Lab 01)?", html)
        self.assertIn("It\\u0027s removed for everyone", html)
        self.assertNotIn("'It's", html)
        html = self.client.get(reverse('issue_detail', args=[self.o1.pk]), **MODAL).content.decode()
        self.assertNotIn(reverse('issue_archive', args=[self.o1.pk]), html)  # not resolved
        self.assertIn('This issue is still Open.', html)
        self.login(self.ic1)
        html = self.client.get(reverse('issue_detail', args=[self.r1.pk]), **MODAL).content.decode()
        self.assertIn(reverse('issue_archive', args=[self.r1.pk]), html)
        self.assertNotIn('/delete/', html)

    # ------------------------------------------------------------- Delete
    def test_admin_delete_single_and_bulk(self):
        self.login(self.admin)
        self.post('issue_delete', self.o1.pk)
        self.assertFalse(Issue.objects.filter(pk=self.o1.pk).exists())
        self.assertTrue(PC.objects.filter(pk=self.pc.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.rep.pk).exists())
        log = ActivityLog.objects.get(action='issue_delete')
        self.assertEqual(log.details, f"Issue #{self.o1.pk} 'Keyboard' deleted by Ada Admin")
        r = self.client.post(reverse('issues_bulk_delete'), {'selected_ids': [self.r1.pk, self.r2.pk]}, follow=True)
        self.assertContains(r, '2 issues deleted.')
        self.assertEqual(list(Issue.objects.values_list('pk', flat=True)), [self.o2.pk])
        self.login(self.rep)  # gone from the reporter's list too
        self.assertEqual(list(self.client.get(reverse('my_issues')).context['issues']), [])

    def test_delete_permissions(self):
        for user in (self.ic1, self.rep):
            self.login(user)
            self.assertEqual(self.post('issue_delete', self.o1.pk).status_code, 403)
            self.assertEqual(self.post('issues_bulk_delete', data={'selected_ids': [self.o1.pk]}).status_code, 403)
        self.client.logout()
        r = self.post('issue_delete', self.o1.pk)
        self.assertIn('/accounts/login/', r['Location'])
        self.login(self.admin)
        self.assertEqual(self.client.get(reverse('issue_delete', args=[self.o1.pk])).status_code, 405)
        self.assertTrue(Issue.objects.filter(pk=self.o1.pk).exists())

    def test_incharge_page_has_archive_but_no_delete(self):
        self.login(self.ic1)
        ids, response = self.list_ids()
        html = response.content.decode()
        self.assertIn(reverse('issue_archive', args=[self.r1.pk]), html)
        self.assertNotIn('issue_delete', html)
        self.assertNotIn(reverse('issues_bulk_delete'), html)
        self.assertNotIn(reverse('issue_delete', args=[self.r1.pk]), html)
        self.assertIn(reverse('issues_bulk_archive'), html)
        self.login(self.admin)
        html = self.client.get(reverse('issues')).content.decode()
        self.assertIn(reverse('issue_delete', args=[self.o1.pk]), html)
        self.assertIn(reverse('issues_bulk_delete'), html)
        self.assertNotIn(reverse('issue_archive', args=[self.o1.pk]), html)  # open row: no Archive

    def test_old_notification_to_deleted_issue_does_not_500(self):
        note = Notification.objects.create(user=self.admin, title='Issue', message='m',
                                           notification_type='issue_reported',
                                           target_url=f"{reverse('issues')}?open={self.o1.pk}")
        self.login(self.admin)
        self.post('issue_delete', self.o1.pk)
        self.assertTrue(Notification.objects.filter(pk=note.pk).exists())  # notifications are kept
        r = self.client.post(reverse('open_notification', args=[note.pk]), follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get(reverse('issue_detail', args=[self.o1.pk]), **MODAL).status_code, 404)

    # ------------------------------------------------------------- Export
    def test_admin_export_xlsx_matches_filtered_list(self):
        self.login(self.admin)
        for query, expected in (('', {self.r1.pk, self.r2.pk, self.o1.pk, self.o2.pk}),
                                ('status=resolved&', {self.r1.pk, self.r2.pk}),
                                (f'lab={self.lab2.pk}&', {self.r2.pk, self.o2.pk})):
            r = self.client.get(reverse('issues_export') + f'?{query}format=xlsx')
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r['Content-Type'], XLSX)
            self.assertRegex(r['Content-Disposition'], r'compulab_issues_\d{4}-\d{2}-\d{2}_\d{4}\.xlsx')
            ws, header, rows = _xlsx_rows(r)
            self.assertEqual({row[0] for row in rows}, expected, query)
        self.assertEqual(header[-1], 'Internal notes')
        self.assertEqual(ws.freeze_panes[0], 'A')
        # Active vs Archived
        self.post('issue_archive', self.r1.pk)
        _, _, rows = _xlsx_rows(self.client.get(reverse('issues_export') + '?format=xlsx'))
        self.assertNotIn(self.r1.pk, {row[0] for row in rows})
        _, header, rows = _xlsx_rows(self.client.get(reverse('issues_export') + '?view=archived&format=xlsx'))
        self.assertEqual([row[0] for row in rows], [self.r1.pk])
        self.assertEqual(rows[0][header.index('Archived')], 'Yes')
        self.assertEqual(rows[0][header.index('PC')], 'L1-01')
        self.assertEqual(rows[0][header.index('Internal notes')], 'STAFF-NOTE-1')
        self.assertEqual(rows[0][header.index('Reported')].tzinfo, None)  # a real (local) datetime

    def test_admin_export_pdf(self):
        self.login(self.admin)
        r = self.client.get(reverse('issues_export') + '?format=pdf')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['Content-Type'], 'application/pdf')
        self.assertTrue(r.content.startswith(b'%PDF'))
        self.assertRegex(r['Content-Disposition'], r'compulab_issues_\d{4}-\d{2}-\d{2}_\d{4}\.pdf')

    def test_incharge_export_only_in_scope(self):
        self.login(self.ic1)
        _, _, rows = _xlsx_rows(self.client.get(reverse('issues_export') + '?format=xlsx'))
        self.assertEqual({row[0] for row in rows}, {self.r1.pk, self.o1.pk})
        # a hand-edited other-lab filter is ignored, never widens the scope
        _, _, rows = _xlsx_rows(self.client.get(reverse('issues_export') + f'?lab={self.lab2.pk}&format=xlsx'))
        self.assertEqual({row[0] for row in rows}, {self.r1.pk, self.o1.pk})

    def test_instructor_export_own_rows_tab_and_no_internal_notes(self):
        Issue.objects.filter(pk=self.o2.pk).update(assigned_technician=self.rep, status='assigned')
        Issue.objects.filter(pk=self.r2.pk).update(hidden_by_reporter=True)
        self.login(self.rep)
        r = self.client.get(reverse('my_issues_export') + '?format=xlsx')
        self.assertRegex(r['Content-Disposition'], r'compulab_my_issues_\d{4}-\d{2}-\d{2}_\d{4}\.xlsx')
        ws, header, rows = _xlsx_rows(r)
        self.assertEqual({row[0] for row in rows}, {self.r1.pk, self.o1.pk, self.o2.pk})
        self.assertNotIn('Internal notes', header)
        self.assertNotIn('Reporter', header)
        values = [str(v) for row in ws.iter_rows(values_only=True) for v in row if v is not None]
        self.assertFalse(any('STAFF-NOTE' in v for v in values))
        self.assertEqual(rows[[row[0] for row in rows].index(self.o2.pk)][header.index('Assigned to')], 'You')
        _, _, rows = _xlsx_rows(self.client.get(reverse('my_issues_export') + '?status=resolved&format=xlsx'))
        self.assertEqual([row[0] for row in rows], [self.r1.pk])
        pdf = self.client.get(reverse('my_issues_export') + '?format=pdf')
        self.assertTrue(pdf.content.startswith(b'%PDF'))
        # never the staff export; other instructors never see these rows
        self.assertEqual(self.client.get(reverse('issues_export') + '?format=xlsx').status_code, 403)
        self.login(self.other)
        _, _, rows = _xlsx_rows(self.client.get(reverse('my_issues_export') + '?format=xlsx'))
        self.assertEqual({row[0] for row in rows}, {self.o2.pk})  # only the one they reported
        self.login(self.admin)
        self.assertEqual(self.client.get(reverse('my_issues_export')).status_code, 403)

    def test_export_anonymous_redirects(self):
        for name in ('issues_export', 'my_issues_export'):
            r = self.client.get(reverse(name) + '?format=xlsx')
            self.assertEqual(r.status_code, 302)
            self.assertIn('/accounts/login/', r['Location'])

    def test_formula_text_is_escaped_and_empty_export_is_valid(self):
        Issue.objects.filter(pk=self.o1.pk).update(title='=HYPERLINK("http://x")', description='@SUM(1)')
        self.login(self.admin)
        ws, header, rows = _xlsx_rows(self.client.get(reverse('issues_export') + '?format=xlsx'))
        row = rows[[r[0] for r in rows].index(self.o1.pk)]
        self.assertEqual(row[header.index('Title')], '\'=HYPERLINK("http://x")')
        self.assertEqual(row[header.index('Description')], "'@SUM(1)")
        for cell in ws[ws.max_row]:
            self.assertNotEqual(cell.data_type, 'f')
        r = self.client.get(reverse('issues_export') + '?status=in_progress&format=xlsx')
        ws, _, rows = _xlsx_rows(r)
        self.assertEqual(rows, [['No issues match these filters.'] + [None] * 14])
        pdf = self.client.get(reverse('issues_export') + '?status=in_progress&format=pdf')
        self.assertTrue(pdf.content.startswith(b'%PDF'))

    def test_pages_still_render(self):
        self.login(self.admin)
        self.post('issue_archive', self.r1.pk)
        for name in ('issues', 'analytics', 'admin_dashboard'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.login(self.ic1)
        self.assertEqual(self.client.get(reverse('issues') + '?view=archived').status_code, 200)
        self.assertEqual(self.client.get(reverse('incharge_dashboard')).status_code, 200)
        self.login(self.rep)
        self.assertEqual(self.client.get(reverse('instructor_dashboard')).status_code, 200)
