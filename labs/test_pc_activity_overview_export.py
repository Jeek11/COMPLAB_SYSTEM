"""Tests for PC Activity Overview exports: exactly the visible PC rows, not raw samples."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from labs.models import Lab, PC, PCActivityLog


class PCActivityOverviewExportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_user(
            email='pc_overview_export_admin@example.test',
            password='sample-test-password', role='admin',
        )
        cls.lab = Lab.objects.create(name='Overview Export Test Lab')
        cls.pcs = [PC.objects.create(pc_id=f'EXP-PC-{i:02d}', lab=cls.lab) for i in range(1, 13)]
        cls.day = timezone.localtime().date().isoformat()
        # Each PC has two samples, but ONLY one summary row is expected.
        start = timezone.localtime().replace(hour=12, minute=0, second=0, microsecond=0)
        for pc in cls.pcs:
            for secs in (0, 8):
                obj = PCActivityLog.objects.create(pc=pc, window_title=f'SENSITIVE-WINDOW-{pc.pc_id}')
                PCActivityLog.objects.filter(pk=obj.pk).update(captured_at=start + timedelta(seconds=secs))

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse('export_pc_activity_log')

    def _export(self, fmt, params):
        target = f'labs.reports._export_{fmt}'
        with patch(target, return_value=HttpResponse('test export')) as exporter:
            response = self.client.get(self.url, {**params, 'scope': 'overview', 'format': fmt})
        self.assertEqual(response.status_code, 200)
        exporter.assert_called_once()
        title, period, headers, rows, filename = exporter.call_args.args
        return title, period, headers, rows, filename

    def test_overview_pdf_has_one_summary_row_per_visible_pc(self):
        title, period, headers, rows, filename = self._export('pdf', {'day': self.day})
        self.assertEqual(title, 'PC Activity Overview')
        self.assertEqual(len(rows), 10)  # PAGE_SIZE = 10, and 12 PCs in the test set.
        self.assertEqual(
            headers,
            ['Computer', 'Laboratory', 'User', 'Sessions', 'Total Usage', 'Last Activity', 'Status'],
        )
        self.assertEqual(len({row[0] for row in rows}), 10)
        self.assertTrue(all(row[3] == 1 for row in rows))  # Sessions column
        self.assertFalse(any('SENSITIVE-WINDOW' in str(value) for row in rows for value in row))
        self.assertIn('Page 1', period)
        self.assertEqual(filename, 'pc_activity_overview.pdf')

    def test_overview_excel_only_exports_second_visible_page(self):
        _, period, _, rows, filename = self._export('excel', {'day': self.day, 'page': '2'})
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row[0] for row in rows}), 2)
        self.assertIn('Page 2', period)
        self.assertEqual(filename, 'pc_activity_overview.xlsx')

    def test_empty_date_does_not_export_any_other_sessions(self):
        _, _, _, rows, _ = self._export('excel', {'day': '2020-01-01'})
        self.assertEqual(rows, [])

    def test_overview_screen_and_export_have_same_current_pc_page(self):
        params = {'day': self.day, 'page': '2'}
        overview = self.client.get(reverse('pc_activity_log'), params)
        self.assertEqual(overview.status_code, 200)
        shown_pcs = [group['pc'].pc_id for group in overview.context['pc_groups']]
        _, _, _, rows, _ = self._export('excel', params)
        self.assertEqual([row[0] for row in rows], shown_pcs)
