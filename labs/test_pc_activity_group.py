"""Regression coverage for one-PC-per-row activity drilldown."""
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from labs.models import Lab, PC, PCActivityLog


class GroupedPCActivityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.admin = User.objects.create_user(email='pcgroup@example.test', password='test-password', role='admin')
        cls.lab = Lab.objects.create(name='Lab 01')
        cls.other_lab = Lab.objects.create(name='Lab 02')
        cls.pc1 = PC.objects.create(pc_id='PC 01', lab=cls.lab)
        # Duplicate human-readable ID in another laboratory is valid:
        cls.pc1_other_lab = PC.objects.create(pc_id='PC 01', lab=cls.other_lab)
        cls.pc2 = PC.objects.create(pc_id='PC 02', lab=cls.lab)
        base = timezone.now() - timedelta(hours=2)
        for minute in (0, 1, 10, 11, 20, 21):
            row = PCActivityLog.objects.create(pc=cls.pc1, window_title='Chrome')
            PCActivityLog.objects.filter(pk=row.pk).update(captured_at=base + timedelta(minutes=minute))
        for pc in (cls.pc1_other_lab, cls.pc2):
            row = PCActivityLog.objects.create(pc=pc, window_title='VS Code')
            PCActivityLog.objects.filter(pk=row.pk).update(captured_at=base + timedelta(minutes=2))

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse('pc_activity_log')

    def test_overview_lists_each_computer_once_even_with_multiple_sessions(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_entries'], 3)
        self.assertEqual(len(response.context['pc_groups']), 3)
        self.assertIsNone(response.context['opened_pc'])
        self.assertNotContains(response, 'Session Details')
        group = next(g for g in response.context['pc_groups'] if g['pc'].pk == self.pc1.pk)
        self.assertEqual(group['session_count'], 3)
        self.assertEqual(len(group['sessions']), 3)
        self.assertContains(response, f'detail_pc={self.pc1.pk}')

    def test_drilldown_shows_only_selected_pc_and_its_three_sessions(self):
        response = self.client.get(self.url, {'detail_pc': self.pc1.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['opened_pc']['pc'].pk, self.pc1.pk)
        self.assertEqual(response.context['total_entries'], 3)
        self.assertEqual(len(response.context['timeline']), 3)
        self.assertContains(response, 'Session History')
        self.assertContains(response, 'Session Details')
        self.assertNotContains(response, 'PC 02 — Session History')
        # PC-specific export & delete filters scope to the selected computer.
        self.assertEqual(parse_qs(response.context['detail_filter_qs'])['pc'], [str(self.pc1.pk)])
        self.assertContains(response, f'name="pc" value="{self.pc1.pk}"')
        self.assertContains(response, f'detail_pc={self.pc1.pk}')

    def test_filters_are_respected_and_cannot_open_filtered_out_computer(self):
        response = self.client.get(self.url, {'lab': self.other_lab.pk, 'detail_pc': self.pc1.pk})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['opened_pc'])
        self.assertEqual(len(response.context['pc_groups']), 1)
        self.assertEqual(response.context['pc_groups'][0]['pc'].pk, self.pc1_other_lab.pk)

    def test_single_pc_filter_keeps_overview_link_to_drilldown(self):
        response = self.client.get(self.url, {'pc': self.pc1.pk})
        self.assertEqual(len(response.context['pc_groups']), 1)
        self.assertEqual(response.context['pc_groups'][0]['session_count'], 3)
        self.assertContains(response, f'detail_pc={self.pc1.pk}')

    def test_non_numeric_pc_detail_does_not_crash(self):
        response = self.client.get(self.url, {'detail_pc': 'bad-id'})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['opened_pc'])

    def test_overview_paginates_by_pc_not_by_session(self):
        # 3 original PCs + 9 PCs with one session each -> 12 distinct PCs.
        for i in range(3, 12):
            pc = PC.objects.create(pc_id=f'PC {i:02d}', lab=self.lab)
            PCActivityLog.objects.create(pc=pc, window_title='Test')
        first_page = self.client.get(self.url)
        second_page = self.client.get(self.url, {'page': 2})
        self.assertEqual(first_page.context['total_entries'], 12)
        self.assertEqual(len(first_page.context['pc_groups']), 10)
        self.assertEqual(len(second_page.context['pc_groups']), 2)

    def test_detail_pc_id_is_navigation_not_export_filter_in_overview(self):
        overview = self.client.get(self.url)
        self.assertEqual(overview.context['detail_filter_qs'], '')
        detail = self.client.get(self.url, {'detail_pc': self.pc1.pk, 'q': 'Chrome'})
        self.assertEqual(parse_qs(detail.context['detail_filter_qs'])['pc'], [str(self.pc1.pk)])
        self.assertEqual(parse_qs(detail.context['detail_filter_qs'])['q'], ['Chrome'])
