"""Regression tests: clicking View Activity isolates a single registered PC."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from labs.models import Lab, PC, PCActivityLog


class PCActivityOnlySelectedComputerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_user(
            email='activity_scope_admin@example.test', password='testpassword', role='admin'
        )
        cls.lab = Lab.objects.create(name='Scope Test Laboratory')
        cls.pc1 = PC.objects.create(pc_id='PC 01', lab=cls.lab)
        cls.pc2 = PC.objects.create(pc_id='PC 02', lab=cls.lab)
        cls.day = timezone.localtime().date().isoformat()
        start = timezone.localtime().replace(hour=12, minute=0, second=0, microsecond=0)
        for pc, title in ((cls.pc1, 'ONLY-PC-ONE-WINDOW'), (cls.pc2, 'ONLY-PC-TWO-WINDOW')):
            for delta in (0, 10):
                row = PCActivityLog.objects.create(pc=pc, window_title=title)
                PCActivityLog.objects.filter(pk=row.pk).update(
                    captured_at=start + timedelta(seconds=delta)
                )

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse('pc_activity_log')

    def test_view_activity_contains_only_selected_pc(self):
        response = self.client.get(self.url, {'detail_pc': self.pc1.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['opened_pc']['pc'].pk, self.pc1.pk)
        self.assertTrue(response.context['timeline'])
        self.assertTrue(all(r['pc'].pk == self.pc1.pk for r in response.context['timeline']))
        self.assertEqual(response.context['selected_session']['pc'].pk, self.pc1.pk)
        self.assertContains(response, 'ONLY-PC-ONE-WINDOW')
        self.assertNotContains(response, 'ONLY-PC-TWO-WINDOW')
        self.assertNotContains(response, 'Most Active PCs')

    def test_date_filter_preserves_pc_and_filters_records(self):
        response = self.client.get(self.url, {'day': self.day, 'detail_pc': self.pc2.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['opened_pc']['pc'].pk, self.pc2.pk)
        self.assertTrue(all(r['pc'].pk == self.pc2.pk for r in response.context['timeline']))
        self.assertContains(response, 'name="detail_pc"')
        self.assertContains(response, 'ONLY-PC-TWO-WINDOW')
        self.assertNotContains(response, 'ONLY-PC-ONE-WINDOW')

    def test_no_activity_day_keeps_pc_selected_and_empty(self):
        # Far past date ensures the selected PC has no activity.
        response = self.client.get(self.url, {'day': '2020-01-01', 'detail_pc': self.pc1.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['opened_pc']['pc'].pk, self.pc1.pk)
        self.assertEqual(len(response.context['timeline']), 0)
        self.assertIsNone(response.context['selected_session'])
        self.assertContains(response, 'No sessions found for PC 01 on Jan 1, 2020.')
        self.assertNotContains(response, 'No entries')
