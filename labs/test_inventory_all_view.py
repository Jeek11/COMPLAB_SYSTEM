"""Inventory UX: filters are visible only after choosing a type or All Equipment."""
from datetime import time
from io import BytesIO
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from labs.models import InventoryItem, Lab


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class InventoryAllEquipmentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab_a = Lab.objects.create(name='All Items Lab A', opening_time=time(7), closing_time=time(21))
        cls.lab_b = Lab.objects.create(name='All Items Lab B', opening_time=time(7), closing_time=time(21))
        mk = get_user_model().objects.create_user
        cls.admin = mk(email='all-admin@example.test', password='test-12345678', role='admin', email_verified=True)
        cls.incharge = mk(email='all-ic@example.test', password='test-12345678', role='incharge',
                          assigned_lab=cls.lab_a, email_verified=True)
        cls.monitor = InventoryItem.objects.create(name='Monitor One', asset_type='monitor', asset_tag='MON-001',
                category='Hardware', brand='Dell', model_name='P2422H', lab=cls.lab_a, condition='good', quantity=1)
        cls.keyboard = InventoryItem.objects.create(name='Keyboard One', asset_type='keyboard', asset_tag='KEY-001',
                category='Accessories', brand='Logitech', lab=cls.lab_a, condition='good', quantity=1)
        cls.remote = InventoryItem.objects.create(name='Monitor Two', asset_type='monitor', asset_tag='MON-002',
                category='Hardware', brand='LG', lab=cls.lab_b, condition='fair', quantity=1)
        cls.legacy = InventoryItem.objects.create(name='Legacy unit', asset_type='', asset_tag='LEGACY-001',
                category='Miscellaneous', lab=cls.lab_a, condition='good', quantity=1)

    def setUp(self):
        self.client.force_login(self.admin)

    def test_initial_page_defaults_to_all_equipment_with_filters_and_table(self):
        r = self.client.get(reverse('inventory'))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['selected_type'], 'all')
        self.assertTrue(r.context['show_all_equipment'])
        self.assertEqual(r.context['all_equipment_count'], 4)
        self.assertEqual(len(r.context['equipment_types']), 9)
        self.assertEqual({item.asset_tag for item in r.context['items']},
                         {'MON-001', 'MON-002', 'KEY-001', 'LEGACY-001'})
        self.assertContains(r, 'aria-label="Filter equipment"')
        self.assertNotContains(r, 'id="filter_type"')
        self.assertContains(r, '<table class="inv-table">')
        self.assertContains(r, 'href="?type=all"')

    def test_single_category_shows_filters_under_grid_and_no_type_table_column(self):
        r = self.client.get(reverse('inventory'), {'type': 'monitor'})
        html = r.content.decode()
        self.assertEqual([obj.asset_tag for obj in r.context['items']], ['MON-001', 'MON-002'])
        self.assertGreater(html.index('aria-label="Filter equipment"'), html.index('aria-label="Equipment types"'))
        self.assertLess(html.index('aria-label="Filter equipment"'), html.index('<table class="inv-table">'))
        self.assertNotIn('id="filter_type"', html)
        table = html.split('<table class="inv-table">', 1)[1].split('</table>', 1)[0]
        self.assertNotIn('<th scope="col">Equipment Type</th>', table)
        self.assertNotIn('<th scope="col">Quantity</th>', table)
        self.assertIn('<th scope="col">Brand / Model</th>', table)
        self.assertIn('href="/labs/inventory/?type=monitor#equipment-results"', html.replace(reverse('inventory'), '/labs/inventory/'))

    def test_all_view_shows_every_record_with_type_column(self):
        r = self.client.get(reverse('inventory'), {'type': 'all'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['selected_type'], 'all')
        self.assertTrue(r.context['show_all_equipment'])
        self.assertEqual(r.context['selected_type_count'], 4)
        self.assertEqual({obj.asset_tag for obj in r.context['items']}, {'MON-001', 'MON-002', 'KEY-001', 'LEGACY-001'})
        self.assertContains(r, 'aria-current="true"')
        self.assertNotContains(r, 'id="filter_type"')
        html = r.content.decode()
        table = html.split('<table class="inv-table">', 1)[1].split('</table>', 1)[0]
        self.assertIn('<th scope="col">Equipment Type</th>', table)
        self.assertIn('Monitor</td>', table)
        self.assertIn('Keyboard</td>', table)
        self.assertIn('Miscellaneous</td>', table)  # legacy untyped item still included
        self.assertIn('<th scope="col">Brand / Model</th>', table)
        self.assertIn('<th scope="col">Quantity</th>', table)
        self.assertEqual(table.count('data-label="Quantity"'), 4)

    def test_all_equipment_quantity_uses_actual_record_values(self):
        bulk = InventoryItem.objects.create(
            name='Network cables', asset_type='other', asset_tag='',
            category='Cables', lab=self.lab_a, condition='good', quantity=5,
        )
        response = self.client.get(reverse('inventory'), {'type': 'all'})
        table = response.content.decode().split('<table class="inv-table">', 1)[1].split('</table>', 1)[0]
        self.assertIn('<th scope="col">Equipment Type</th>', table)
        self.assertIn('<th scope="col">Quantity</th>', table)
        self.assertIn('data-label="Quantity">5</td>', table)
        self.assertEqual(table.count('data-label="Quantity">1</td>'), 4)
        self.assertIn(bulk, response.context['items'])
        response = self.client.get(reverse('inventory'), {'type': 'monitor'})
        table = response.content.decode().split('<table class="inv-table">', 1)[1].split('</table>', 1)[0]
        self.assertNotIn('<th scope="col">Quantity</th>', table)
        self.assertNotIn('<th scope="col">Equipment Type</th>', table)

    def test_all_filters_export_and_clear_keep_selected_view(self):
        from openpyxl import load_workbook
        r = self.client.get(reverse('inventory'), {'type': 'all', 'filter_type': 'monitor',
                                                    'condition': 'good', 'q': 'MON', 'per_page': '25'})
        self.assertEqual([item.asset_tag for item in r.context['items']], ['MON-001'])
        self.assertEqual(r.context['selected_type_count'], 1)
        self.assertEqual(r.context['selected_filter_type'], 'monitor')
        self.assertTrue(r.context['filters_active'])
        self.assertIn('filter_type=monitor', r.context['qs_no_page'])
        self.assertIn('type=all', r.context['qs_no_page'])
        self.assertIn('filter_type=monitor', r.context['export_qs'])
        self.assertNotContains(r, 'name="filter_type"')
        self.assertContains(r, 'type=all#equipment-results')
        exported = self.client.get(reverse('inventory_export'), {'type': 'all', 'filter_type': 'monitor',
                                                                'condition': 'good', 'q': 'MON', 'format': 'excel'})
        self.assertEqual(exported.status_code, 200)
        sheet = load_workbook(BytesIO(exported.content)).active
        values = list(sheet.iter_rows(values_only=True))
        self.assertTrue(any('MON-001' in row for row in values))
        self.assertFalse(any('MON-002' in row for row in values))
        self.assertFalse(any('KEY-001' in row for row in values))
        self.assertEqual(self.client.get(reverse('inventory'), {'type': 'all'}).context['selected_type_count'], 4)

    def test_category_switch_keeps_general_filters_but_discards_all_only_type_filter(self):
        r = self.client.get(reverse('inventory'), {'type': 'all', 'filter_type': 'monitor', 'q': 'One',
                                                    'per_page': '25', 'page': '9'})
        self.assertEqual(r.context['page_obj'].number, 1)
        self.assertEqual(r.context['all_equipment_count'], 2)
        links = {opt['value']: parse_qs(opt['query']) for opt in r.context['equipment_types']}
        self.assertEqual(links['keyboard']['type'], ['keyboard'])
        self.assertEqual(links['keyboard']['q'], ['One'])
        self.assertEqual(links['keyboard']['per_page'], ['25'])
        self.assertNotIn('filter_type', links['keyboard'])
        self.assertNotIn('page', links['keyboard'])
        all_params = parse_qs(r.context['view_all_query'])
        self.assertEqual(all_params['type'], ['all'])
        self.assertNotIn('filter_type', all_params)
        self.assertNotIn('page', all_params)

    def test_incharge_all_view_is_scoped_and_has_no_lab_filter(self):
        self.client.force_login(self.incharge)
        r = self.client.get(reverse('inventory'), {'type': 'all', 'lab': str(self.lab_b.pk)})
        self.assertEqual(r.context['selected_lab'], '')
        self.assertEqual({obj.asset_tag for obj in r.context['items']}, {'MON-001', 'KEY-001', 'LEGACY-001'})
        self.assertEqual(r.context['all_equipment_count'], 3)
        self.assertNotContains(r, 'name="lab"')
        filtered = self.client.get(reverse('inventory'), {'type': 'all', 'filter_type': 'monitor'})
        self.assertEqual([obj.asset_tag for obj in filtered.context['items']], ['MON-001'])
        export = self.client.get(reverse('inventory_export'), {'type': 'all', 'format': 'excel'})
        from openpyxl import load_workbook
        rows = list(load_workbook(BytesIO(export.content)).active.iter_rows(values_only=True))
        self.assertTrue(any('MON-001' in row for row in rows))
        self.assertFalse(any('MON-002' in row for row in rows))

    def test_invalid_selections_and_empty_results(self):
        initial = self.client.get(reverse('inventory'), {'type': 'invalid', 'filter_type': 'monitor'})
        self.assertEqual(initial.context['selected_type'], 'all')
        self.assertContains(initial, 'aria-label="Filter equipment"')
        all_result = self.client.get(reverse('inventory'), {'type': 'all', 'filter_type': 'invalid'})
        self.assertEqual(all_result.context['selected_filter_type'], '')
        self.assertEqual(all_result.context['selected_type_count'], 4)
        no_match = self.client.get(reverse('inventory'), {'type': 'all', 'q': 'NOT-EXISTING'})
        self.assertContains(no_match, 'No equipment matches the current filters.')
        self.assertContains(no_match, 'aria-label="Filter equipment"')
        self.assertNotContains(no_match, '<table class="inv-table">')

    def test_all_pagination_preserves_all_and_type_filter(self):
        for n in range(22):
            InventoryItem.objects.create(name=f'Extra Monitor {n}', asset_type='monitor',
                                         asset_tag=f'MON-EXTRA-{n:02}', lab=self.lab_a, condition='good', quantity=1)
        page = self.client.get(reverse('inventory'), {'type': 'all', 'filter_type': 'monitor',
                                                      'per_page': '10', 'page': '2'})
        self.assertEqual(page.context['page_obj'].number, 2)
        self.assertEqual(len(page.context['items']), 10)
        self.assertEqual(page.context['selected_type_count'], 24)
        self.assertContains(page, 'filter_type=monitor')
        self.assertIn('type=all', page.context['qs_no_page'])
        self.assertNotIn('page=2', page.context['qs_no_page'])
        self.assertContains(page, 'page=3#equipment-results')
        # All-option and category switches reset the page number.
        self.assertNotIn('page=', page.context['view_all_query'])
