"""Regression coverage for equipment/maintenance/reported issue pagination."""
from datetime import date, time
from html import unescape
from urllib.parse import parse_qs, urlsplit
import re

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from issues.models import Issue
from labs.models import InventoryItem, Lab, MaintenanceLog


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class InventoryPaginationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Paged Lab', opening_time=time(7), closing_time=time(21))
        cls.admin = get_user_model().objects.create_user(
            email='pages-admin@example.test', password='test-password', role='admin', email_verified=True
        )
        cls.incharge = get_user_model().objects.create_user(
            email='pages-incharge@example.test', password='test-password', role='incharge',
            assigned_lab=cls.lab, email_verified=True
        )
        cls.monitors = [
            InventoryItem(name=f'Paged Monitor {i:03d}', asset_type='monitor',
                          asset_tag=f'PAG-MON-{i:03d}', category='Display', quantity=1,
                          condition='good', status='in_service', lab=cls.lab)
            for i in range(137)
        ]
        InventoryItem.objects.bulk_create(cls.monitors)
        cls.keyboard = InventoryItem.objects.create(
            name='Paged Keyboard', asset_type='keyboard', asset_tag='PAG-KEY-1',
            category='Keyboard', quantity=1, condition='good', lab=cls.lab
        )
        cls.asset = InventoryItem.objects.filter(asset_type='monitor').first()

    def setUp(self):
        self.client.force_login(self.admin)

    def test_initial_page_defaults_to_all_equipment_with_pagination(self):
        # The default view is All Equipment, so the first page is paginated
        # over every record (137 monitors + 1 keyboard), starting at page 1.
        r = self.client.get(reverse('inventory'))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['selected_type'], 'all')
        self.assertEqual(r.context['page_obj'].number, 1)
        self.assertEqual(r.context['page_obj'].paginator.count, 138)
        self.assertContains(r, 'class="inv-pagination"')
        self.assertContains(r, 'Showing 1–10 of 138 items')
        self.assertNotContains(r, 'Select a category to view equipment.')

    def test_page_links_bounded_ellipsis_first_last_and_correct_record_range(self):
        r = self.client.get(reverse('inventory'), {'type': 'monitor', 'page': '7', 'per_page': '10'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.context['page_obj'].number, r.context['page_obj'].paginator.num_pages), (7, 14))
        self.assertEqual((r.context['page_obj'].start_index(), r.context['page_obj'].end_index()), (61, 70))
        self.assertContains(r, 'Showing 61–70 of 137 items')
        self.assertEqual([entry['number'] for entry in r.context['page_links']], [1, None, 6, 7, 8, None, 14])
        self.assertContains(r, 'aria-current="page">7</span>')
        self.assertContains(r, 'page=1#equipment-results')
        self.assertContains(r, 'page=14#equipment-results')
        self.assertContains(r, 'page=6#equipment-results')
        self.assertContains(r, 'page=8#equipment-results')
        self.assertEqual(r.content.decode().count('class="inv-page-btn is-gap"'), 2)
        self.assertLess(len(r.context['page_links']), 10)

    def test_next_previous_preserve_filters_and_selected_type(self):
        r = self.client.get(reverse('inventory'), {
            'type': 'monitor', 'lab': str(self.lab.pk), 'condition': 'good',
            'q': 'Paged Monitor', 'per_page': '10', 'page': '5'
        })
        self.assertEqual(r.status_code, 200)
        page_html = unescape(r.content.decode())
        for dest in (4, 6):
            matches = re.findall(r'href="(\?[^" ]*page='+str(dest)+r'#equipment-results)"', page_html)
            self.assertTrue(matches, f'No page {dest} link')
            query = parse_qs(urlsplit(matches[0]).query)
            self.assertEqual(query['type'], ['monitor'])
            self.assertEqual(query['q'], ['Paged Monitor'])
            self.assertEqual(query['lab'], [str(self.lab.pk)])
            self.assertEqual(query['condition'], ['good'])
            self.assertEqual(query['page'], [str(dest)])
        next_r = self.client.get(reverse('inventory'), {
            'type': 'monitor', 'lab': str(self.lab.pk), 'condition': 'good',
            'q': 'Paged Monitor', 'per_page': '10', 'page': '6'
        })
        self.assertEqual(next_r.context['page_obj'].number, 6)
        self.assertEqual(len(next_r.context['items']), 10)
        self.assertTrue(all(x.asset_type == 'monitor' for x in next_r.context['items']))

    def test_page_size_change_and_category_switch_reset_to_page_one(self):
        r = self.client.get(reverse('inventory'), {'type': 'monitor', 'per_page': '25'})
        self.assertEqual((r.context['page_obj'].number, len(r.context['items'])), (1, 25))
        self.assertContains(r, '<option value="25" selected>25</option>')
        self.assertIn('type=monitor', r.context['qs_no_page'])
        self.assertIn('per_page=25', r.context['qs_no_page'])
        self.assertNotIn('page', parse_qs(r.context['qs_no_page']))
        r = self.client.get(reverse('inventory'), {'type': 'monitor', 'per_page': '25', 'page': '5'})
        keyboard_link = next(x for x in r.context['equipment_types'] if x['value'] == 'keyboard')['query']
        params = parse_qs(keyboard_link)
        self.assertEqual(params['type'], ['keyboard'])
        self.assertEqual(params['per_page'], ['25'])
        self.assertNotIn('page', params)
        switched = self.client.get(reverse('inventory') + '?' + keyboard_link)
        self.assertEqual(switched.context['page_obj'].number, 1)
        self.assertEqual(switched.context['page_obj'].paginator.count, 1)
        self.assertNotContains(switched, 'aria-label="Equipment result pages"')

    def test_invalid_page_clamped_without_leaking_into_category_links(self):
        r = self.client.get(reverse('inventory'), {'type': 'monitor', 'page': '9999'})
        self.assertEqual(r.context['page_obj'].number, 14)
        self.assertEqual(r.context['page_obj'].paginator.count, 137)
        for option in r.context['equipment_types']:
            self.assertNotIn('page', parse_qs(option['query']))

    def test_lab_permission_and_status_filters_on_page_links(self):
        self.client.force_login(self.incharge)
        r = self.client.get(reverse('inventory'), {'type': 'monitor', 'per_page': '10',
                                                    'status': 'in_service', 'page': '2', 'lab': '9999'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['page_obj'].number, 2)
        self.assertEqual(r.context['page_obj'].paginator.count, 137)
        self.assertIn('status=in_service', r.context['qs_no_page'])
        self.assertNotIn('lab=', r.context['qs_no_page'])
        self.assertNotContains(r, 'name="lab"')

    def test_maintenance_and_reports_share_pagination_with_consistent_links(self):
        MaintenanceLog.objects.bulk_create([
            MaintenanceLog(equipment=self.asset, maintenance_date=date(2026, 11, 1), problem=f'Paging repair {i}')
            for i in range(26)
        ])
        Issue.objects.bulk_create([
            Issue(asset=self.asset, lab=self.lab, reported_by=self.admin,
                  title=f'Paging issue {i}', issue_type='hardware', priority='high')
            for i in range(26)
        ])
        for route, anchor, count in (
            ('maintenance_logs', 'maintenance-results', 26),
        ):
            with self.subTest(route=route):
                r = self.client.get(reverse(route), {'page': '2', 'per_page': '10'})
                self.assertEqual(r.status_code, 200)
                self.assertEqual((r.context['page_obj'].number, r.context['page_obj'].paginator.count), (2, count))
                self.assertIn('page=1#'+anchor, r.content.decode())
                self.assertIn('page=3#'+anchor, r.content.decode())
                self.assertContains(r, 'Showing 11–20 of 26')
                self.assertEqual([link['number'] for link in r.context['page_links']], [1,2,3])
                self.assertEqual(len(r.context['page_links']), 3)
                self.assertContains(r, 'Rows per page')
                # A different page size resets to the first page, retaining all records.
                r2 = self.client.get(reverse(route), {'per_page': '25'})
                self.assertEqual(r2.context['page_obj'].number, 1)
                self.assertEqual(len(r2.context['page_obj'].object_list), 25)

        # The old Reported Issues address now redirects to the single Manage
        # Issues page filtered to equipment reports; that page paginates them.
        old = self.client.get(reverse('equipment_issues'))
        self.assertRedirects(old, reverse('issues') + '?report_type=equipment', fetch_redirect_response=False)
        r = self.client.get(reverse('issues'), {'report_type': 'equipment', 'page': '2', 'per_page': '10'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.context['page_obj'].number, r.context['page_obj'].paginator.count), (2, 26))
        self.assertContains(r, 'Showing 11&ndash;20 of 26 issues', html=False)
        self.assertEqual(r.context['per_page'], 10)
        body = r.content.decode()
        for dest in (1, 3):
            link = re.search(r'href="([^"]*page=' + str(dest) + r')"', body)
            self.assertIsNotNone(link, f'No page {dest} link')
            query = parse_qs(urlsplit(unescape(link.group(1))).query)
            self.assertEqual(query['report_type'], ['equipment'])
        r2 = self.client.get(reverse('issues'), {'report_type': 'equipment', 'per_page': '25'})
        self.assertEqual(r2.context['page_obj'].number, 1)
        self.assertEqual(len(r2.context['page_obj'].object_list), 25)
