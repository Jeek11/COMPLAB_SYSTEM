"""PC Activity Log detail page (?detail_pc=<id>): Export PDF / Export Excel of
the PC's Session History — same filters/order as the page, access rules,
the optional Application activity sheet and the activity-log entry."""
from datetime import datetime, timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from accounts.models import ActivityLog
from labs import reports
from labs.models import Lab, PC, PCActivityLog
from labs.pc_history_export import APP_HEADERS, SESSION_HEADERS

XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def _at(y, m, d, hh, mm, ss=0):
    return timezone.make_aware(datetime(y, m, d, hh, mm, ss))


class PCSessionHistoryExportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.lab = Lab.objects.create(name='Lab 01')
        cls.other_lab = Lab.objects.create(name='Lab 02')
        cls.admin = User.objects.create_user(
            email='hist_export_admin@example.test', password='pw-test-123', role='admin',
            first_name='Ada', last_name='Admin')
        cls.incharge = User.objects.create_user(
            email='hist_export_ic@example.test', password='pw-test-123', role='incharge',
            assigned_lab=cls.lab)
        cls.other_incharge = User.objects.create_user(
            email='hist_export_ic2@example.test', password='pw-test-123', role='incharge',
            assigned_lab=cls.other_lab)
        cls.instructor = User.objects.create_user(
            email='hist_export_inst@example.test', password='pw-test-123', role='instructor')
        cls.student = User.objects.create_user(
            email='hist_export_student@example.test', password='pw-test-123', role='student',
            first_name='Ana', last_name='Cruz')
        cls.pc = PC.objects.create(pc_id='PC 01', lab=cls.lab)
        cls.other_pc = PC.objects.create(pc_id='PC 09', lab=cls.other_lab)

        def samples(pc, start, titles, **who):
            for i, title in enumerate(titles):
                row = PCActivityLog.objects.create(pc=pc, window_title=title, **who)
                PCActivityLog.objects.filter(pk=row.pk).update(captured_at=start + timedelta(seconds=10 * i))

        # Jan 10: student session with two applications.
        samples(cls.pc, _at(2026, 1, 10, 10, 0), ['Report.docx - Word', 'Report.docx - Word',
                                                   '=SUM(A1) - Excel', '=SUM(A1) - Excel'],
                student=cls.student)
        # Jan 11: walk-in guest (Manual Unlock).
        samples(cls.pc, _at(2026, 1, 11, 9, 0), ['Notepad', 'Notepad'], guest_name='Walk Guest')
        # Jan 12: unknown user and blank window titles -> no application activity.
        samples(cls.pc, _at(2026, 1, 12, 14, 0), ['', ''])
        # Another lab's PC.
        samples(cls.other_pc, _at(2026, 1, 10, 11, 0), ['OTHER-LAB-WINDOW', 'OTHER-LAB-WINDOW'])

    def setUp(self):
        self.url = reverse('export_pc_session_history')
        self.client.force_login(self.admin)

    def _get(self, fmt='pdf', **params):
        return self.client.get(self.url, {'detail_pc': self.pc.pk, 'format': fmt, **params})

    def _pdf_args(self, **params):
        with patch('labs.reports._export_pdf', wraps=reports._export_pdf) as spy:
            response = self._get('pdf', **params)
        self.assertEqual(response.status_code, 200)
        args, kwargs = spy.call_args
        return response, args, kwargs

    def _workbook(self, response):
        return load_workbook(BytesIO(b''.join(response.streaming_content)
                                     if response.streaming else response.content))

    @staticmethod
    def _table(ws, headers):
        """Rows under the header row whose first cells equal `headers`."""
        rows = list(ws.iter_rows(values_only=True))
        start = next(i for i, r in enumerate(rows) if list(r[:len(headers)]) == headers)
        return [list(r[:len(headers)]) for r in rows[start + 1:] if any(r)]

    # ---- downloads -------------------------------------------------------
    def test_pdf_download_content_type_and_filename(self):
        response = self._get('pdf')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertEqual(response['Content-Disposition'],
                         'attachment; filename="PC01_Lab01_Session_History_All.pdf"')
        self.assertTrue(response.content.startswith(b'%PDF'))

    def test_excel_download_content_type_filename_and_sheets(self):
        response = self._get('excel')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], XLSX)
        self.assertEqual(response['Content-Disposition'],
                         'attachment; filename="PC01_Lab01_Session_History_All.xlsx"')
        wb = self._workbook(response)
        self.assertEqual(wb.sheetnames, ['Session history', 'Application activity'])

    # ---- content -----------------------------------------------------------
    def test_pdf_header_columns_order_and_missing_values(self):
        _, args, kwargs = self._pdf_args()
        title, period, headers, rows, filename = args
        self.assertEqual(title, 'PC Activity Log')
        self.assertEqual(period, 'All dates')
        self.assertEqual(kwargs['period_label'], 'Filter')
        self.assertEqual(headers, ['Login time', 'Logout time', 'User', 'User type', 'Duration', 'Status'])
        meta = ' | '.join(kwargs['meta_lines'])
        self.assertIn('PC: PC 01', meta)
        self.assertIn('Laboratory: Lab 01', meta)
        self.assertIn('Generated by: Ada Admin', meta)
        self.assertIn('Summary: 3 sessions · ', meta)
        self.assertIn(' total', meta)
        # Newest first, like the Session Timeline.
        self.assertEqual([r[0] for r in rows], [
            'Jan 12, 2026 2:00:00 PM', 'Jan 11, 2026 9:00:00 AM', 'Jan 10, 2026 10:00:00 AM'])
        unknown, guest, student = rows
        self.assertEqual(unknown[2:4], ['—', '—'])
        self.assertEqual(guest[2:4], ['Walk Guest', 'Guest'])
        self.assertEqual(student[2:4], ['Ana Cruz', 'Student'])
        self.assertEqual(student[1], 'Jan 10, 2026 10:00:30 AM')
        self.assertEqual(student[4], '30 sec')
        self.assertEqual(student[5], 'Completed')
        self.assertNotIn('OTHER-LAB-WINDOW', str(rows))

    def test_export_rows_match_the_page_timeline(self):
        page = self.client.get(reverse('pc_activity_log'), {'detail_pc': self.pc.pk})
        page_rows = page.context['timeline']
        _, args, _ = self._pdf_args()
        rows = args[3]
        self.assertEqual(len(rows), page.context['opened_pc']['session_count'])
        self.assertEqual([r[4] for r in rows], [p['duration_display'] for p in page_rows])
        self.assertEqual([r[5] for r in rows],
                         ['Active' if p['status'] == 'active' else 'Completed' for p in page_rows])

    def test_excel_session_and_application_sheets(self):
        wb = self._workbook(self._get('excel'))
        sessions = self._table(wb['Session history'], SESSION_HEADERS)
        self.assertEqual(len(sessions), 3)
        self.assertEqual(sessions[0][2:4], ['—', '—'])
        apps = self._table(wb['Application activity'], APP_HEADERS)
        # Blank-title session contributes nothing; guest 1 block, student 2 blocks.
        self.assertEqual([a[2] for a in apps], ['Notepad', 'Word', 'Excel'])
        self.assertEqual(apps[1][:2], ['Jan 10, 2026 10:00:00 AM', 'Ana Cruz'])
        self.assertEqual(apps[1][3], 'Report.docx - Word')
        self.assertEqual(apps[1][4:], ['Jan 10, 2026 10:00:00 AM', 'Jan 10, 2026 10:00:10 AM', '10 sec'])
        # A window title that looks like a formula is stored as text.
        self.assertEqual(apps[2][3], "'=SUM(A1) - Excel")

    def test_date_filter_applied(self):
        response = self._get('excel', day='2026-01-10')
        self.assertEqual(response['Content-Disposition'],
                         'attachment; filename="PC01_Lab01_Session_History_2026-01-10.xlsx"')
        wb = self._workbook(response)
        sessions = self._table(wb['Session history'], SESSION_HEADERS)
        self.assertEqual([s[0] for s in sessions], ['Jan 10, 2026 10:00:00 AM'])
        values = [c for row in wb['Session history'].iter_rows(values_only=True) for c in row if c]
        self.assertIn('Filter: 2026-01-10', ' '.join(map(str, values)))
        apps = self._table(wb['Application activity'], APP_HEADERS)
        self.assertEqual({a[1] for a in apps}, {'Ana Cruz'})

    def test_application_sheet_left_out_without_activity(self):
        wb = self._workbook(self._get('excel', day='2026-01-12'))
        self.assertEqual(wb.sheetnames, ['Session history'])

    def test_no_sessions_shows_empty_state_instead_of_a_file(self):
        response = self._get('pdf', day='2025-05-05')
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('pc_activity_log'), response['Location'])
        self.assertIn(f'detail_pc={self.pc.pk}', response['Location'])
        self.assertIn('day=2025-05-05', response['Location'])
        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)],
                         ['No sessions found for PC 01 on May 5, 2025.'])
        self.assertFalse(ActivityLog.objects.filter(action=ActivityLog.PC_ACTIVITY_EXPORT).exists())

    # ---- access ------------------------------------------------------------
    def test_incharge_own_lab_allowed(self):
        self.client.force_login(self.incharge)
        self.assertEqual(self._get('excel').status_code, 200)

    def test_incharge_other_lab_forbidden_even_with_tampered_detail_pc(self):
        self.client.force_login(self.other_incharge)
        self.assertEqual(self._get('pdf').status_code, 403)
        self.assertEqual(self._get('excel', lab=self.lab.pk).status_code, 403)
        self.assertFalse(ActivityLog.objects.filter(action=ActivityLog.PC_ACTIVITY_EXPORT).exists())

    def test_other_roles_forbidden(self):
        self.client.force_login(self.instructor)
        self.assertEqual(self._get('pdf').status_code, 403)
        self.client.force_login(self.student)
        self.assertEqual(self._get('excel').status_code, 403)

    def test_unknown_pc_is_404(self):
        response = self.client.get(self.url, {'detail_pc': 999999, 'format': 'pdf'})
        self.assertEqual(response.status_code, 404)

    def test_retired_pc_history_still_exportable(self):
        PC.objects.filter(pk=self.pc.pk).update(lifecycle='retired')
        _, args, kwargs = self._pdf_args()
        self.assertEqual(len(args[3]), 3)
        self.assertIn('(Retired)', kwargs['meta_lines'][0])

    # ---- activity log ------------------------------------------------------
    def test_one_activity_log_entry_per_export(self):
        self._get('pdf')
        self._get('excel', day='2026-01-10')
        entries = list(ActivityLog.objects.filter(action=ActivityLog.PC_ACTIVITY_EXPORT).order_by('pk'))
        self.assertEqual(len(entries), 2)
        pdf, excel = entries
        self.assertEqual(pdf.actor, self.admin)
        self.assertEqual(pdf.pc, self.pc)
        self.assertEqual(pdf.target_identifier, 'PC 01 — Lab 01')
        self.assertIn('as PDF', pdf.details)
        self.assertIn('filter: All dates', pdf.details)
        self.assertIn('as Excel', excel.details)
        self.assertIn('filter: 2026-01-10', excel.details)
        self.assertEqual(pdf.get_action_display(), 'PC Activity Log Exported')

    def test_log_history_page_lists_export_action(self):
        self._get('pdf')
        response = self.client.get(reverse('log_history'))
        self.assertContains(response, 'PC Activity Log Exported')

    # ---- page buttons ------------------------------------------------------
    def test_detail_page_shows_export_buttons_before_delete(self):
        response = self.client.get(reverse('pc_activity_log'), {'detail_pc': self.pc.pk, 'day': '2026-01-10'})
        html = response.content.decode()
        pdf_href = f'{self.url}?day=2026-01-10&amp;detail_pc={self.pc.pk}&amp;format=pdf'
        xlsx_href = f'{self.url}?day=2026-01-10&amp;detail_pc={self.pc.pk}&amp;format=excel'
        self.assertIn(pdf_href, html)
        self.assertIn(xlsx_href, html)
        self.assertLess(html.index(pdf_href), html.index(xlsx_href))
        self.assertLess(html.index(xlsx_href), html.index('Delete PC Logs'))

    def test_detail_page_disables_export_when_no_sessions(self):
        response = self.client.get(reverse('pc_activity_log'), {'detail_pc': self.pc.pk, 'day': '2025-05-05'})
        self.assertNotContains(response, self.url + '?')
        self.assertContains(response, 'No sessions to export for this filter.', count=2)
        self.assertContains(response, 'No sessions found for PC 01 on May 5, 2025.')
