"""Type-picker behaviour: uses saved asset_type, not the optional Category label."""
from datetime import time
from io import BytesIO
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from labs.asset_types import ASSET_TYPE_CHOICES
from labs.models import InventoryItem, Lab


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class InventoryCategoryGridTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab1 = Lab.objects.create(name='Grid Lab 1', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name='Grid Lab 2', opening_time=time(7), closing_time=time(21))
        mk = get_user_model().objects.create_user
        cls.admin = mk(email='grid-admin@example.test', password='test-12345678', role='admin', email_verified=True)
        cls.incharge = mk(email='grid-ic@example.test', password='test-12345678', role='incharge',
                          assigned_lab=cls.lab1, email_verified=True)
        cls.monitor = InventoryItem.objects.create(name='Monitor Alpha', asset_type='monitor',
                  asset_tag='MON-A', category='Display', quantity=1, condition='good', lab=cls.lab1)
        cls.monitor2 = InventoryItem.objects.create(name='Monitor Beta', asset_type='monitor',
                  asset_tag='MON-B', category='Peripheral', quantity=1, condition='fair', lab=cls.lab2)
        cls.keyboard = InventoryItem.objects.create(name='Keyboard One', asset_type='keyboard',
                  asset_tag='KEY-A', category='Display', quantity=1, condition='good', lab=cls.lab1)
        cls.legacy = InventoryItem.objects.create(name='Legacy Display', asset_type='',
                  category='Monitor', quantity=1, condition='good', lab=cls.lab1)

    def setUp(self):
        self.client.force_login(self.admin)

    def test_initial_view_lists_all_nine_and_defaults_to_all_equipment(self):
        # The Inventory page now opens on "All Equipment" (see
        # test_inventory_all_view); the nine type buttons stay available.
        r = self.client.get(reverse('inventory'))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.context['equipment_types']), 9)
        self.assertEqual([v['value'] for v in r.context['equipment_types']], [c for c, _ in ASSET_TYPE_CHOICES])
        self.assertEqual(r.context['selected_type'], 'all')
        self.assertTrue(r.context['show_all_equipment'])
        self.assertEqual({x.asset_tag or x.name for x in r.context['items']},
                         {'MON-A', 'MON-B', 'KEY-A', 'Legacy Display'})
        self.assertNotContains(r, 'Select a category to view equipment.')
        self.assertContains(r, '<table class="inv-table">')
        self.assertNotContains(r, 'class="inv-type-button is-selected"')   # no single type picked
        self.assertEqual({x['value']: x['count'] for x in r.context['equipment_types']}['monitor'], 2)
        self.assertEqual({x['value']: x['count'] for x in r.context['equipment_types']}['keyboard'], 1)
        self.assertEqual({x['value']: x['count'] for x in r.context['equipment_types']}['projector'], 0)
        self.assertEqual(r.context['cards']['total_assets'], 4)

    def test_click_monitor_then_keyboard_uses_type_not_optional_category(self):
        r = self.client.get(reverse('inventory'), {'type': 'monitor'})
        self.assertEqual([x.asset_tag for x in r.context['items']], ['MON-A', 'MON-B'])
        self.assertContains(r, 'class="inv-type-button is-selected"')
        self.assertContains(r, '<table class="inv-table">')
        self.assertContains(r, 'class="inv-pagination"')
        self.assertNotContains(r, '<th>Category</th>')
        self.assertNotContains(r, '<th>Equipment</th>')
        self.assertContains(r, '<th scope="col">Brand / Model</th>')
        self.assertNotIn('Keyboard One', [item.name for item in r.context['items']])
        r = self.client.get(reverse('inventory'), {'type': 'keyboard'})
        self.assertEqual([x.asset_tag for x in r.context['items']], ['KEY-A'])
        self.assertNotIn('Monitor Alpha', [item.name for item in r.context['items']])
        self.assertEqual(len(r.context['equipment_types']), 9)

    def test_selected_table_shows_saved_brand_and_model_instead_of_repeating_equipment_type(self):
        self.monitor.brand = 'Dell'
        self.monitor.model_name = 'P2422H'
        self.monitor.save(update_fields=['brand', 'model_name'])
        self.monitor2.model_name = 'VX2428'
        self.monitor2.save(update_fields=['model_name'])

        r = self.client.get(reverse('inventory'), {'type': 'monitor'})
        html = r.content.decode()
        table = html.split('<table class="inv-table">', 1)[1].split('</table>', 1)[0]
        self.assertIn('<th scope="col">Asset tag</th>', table)
        self.assertIn('<th scope="col">Brand / Model</th>', table)
        self.assertNotIn('<th>Equipment</th>', table)
        self.assertNotIn('<th>Category</th>', table)
        self.assertIn('<span class="inv-brand">Dell</span>', table)
        self.assertIn('<div class="inv-sub">P2422H</div>', table)
        self.assertIn('<span class="inv-brand">VX2428</span>', table)
        self.assertIn('MON-A', table)
        self.assertIn('MON-B', table)
        self.assertIn('Lab / Workstation', table)
        self.assertIn('Condition', table)
        self.assertIn('Status', table)
        self.assertIn('Actions', table)
        self.assertNotIn('Display</td>', table)
        self.assertNotIn('Peripheral</td>', table)

    def test_blank_brand_and_model_show_dash_and_bulk_quantity_is_preserved(self):
        r = self.client.get(reverse('inventory'), {'type': 'keyboard'})
        table = r.content.decode().split('<table class="inv-table">', 1)[1].split('</table>', 1)[0]
        self.assertIn('<span class="inv-sub">—</span>', table)
        InventoryItem.objects.create(name='HDMI cables', asset_type='other', category='Cables',
                                     quantity=18, condition='good', lab=self.lab1)
        # The quantity is not repeated on individual category tables.
        r = self.client.get(reverse('inventory'), {'type': 'other'})
        table = r.content.decode().split('<table class="inv-table">', 1)[1].split('</table>', 1)[0]
        self.assertNotIn('<th scope="col">Quantity</th>', table)
        # The All Equipment table has a dedicated Quantity column.
        r = self.client.get(reverse('inventory'), {'type': 'all'})
        table = r.content.decode().split('<table class="inv-table">', 1)[1].split('</table>', 1)[0]
        self.assertIn('<th scope="col">Quantity</th>', table)
        self.assertIn('<td class="inv-quantity" data-label="Quantity">18</td>', table)

    def test_new_inventory_entry_displays_its_own_saved_brand_model(self):
        data = {'asset_type': 'monitor', 'asset_tag': 'MON-NEW', 'name': 'My new monitor',
                'brand': 'Acer', 'model_name': 'KA242Y',
                'category': 'Displays', 'lab': self.lab1.pk, 'condition': 'good', 'quantity': 1}
        added = self.client.post(reverse('inventory_create'), data,
                                 HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(added.status_code, 200)
        self.assertTrue(added.json()['success'])
        r = self.client.get(reverse('inventory'), {'type': 'monitor'})
        table = r.content.decode().split('<table class="inv-table">', 1)[1].split('</table>', 1)[0]
        self.assertIn('MON-NEW', table)
        self.assertIn('<span class="inv-brand">Acer</span>', table)
        self.assertIn('<div class="inv-sub">KA242Y</div>', table)
        self.assertNotIn('Displays</td>', table)
        self.assertEqual(r.context['selected_type_count'], 3)

    def test_zero_count_and_invalid_type_are_safe(self):
        r = self.client.get(reverse('inventory'), {'type': 'printer'})
        self.assertEqual(r.context['selected_type_count'], 0)
        self.assertContains(r, 'No Printer equipment recorded yet.')
        self.assertNotContains(r, '<table class="inv-table">')
        # An unknown type falls back safely to the All Equipment default
        # (never a 500 and never an unfiltered "unknown type" query).
        r = self.client.get(reverse('inventory'), {'type': 'not-a-real-choice'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['selected_type'], 'all')
        self.assertEqual(r.context['selected_type_count'], 4)
        self.assertNotContains(r, 'not-a-real-choice')

    def test_filter_and_lab_access_preserved_on_switch_and_in_export(self):
        r = self.client.get(reverse('inventory'), {'type': 'monitor', 'q': 'alpha', 'lab': str(self.lab1.pk),
                                                    'condition': 'good', 'per_page': '25', 'page': '1'})
        opts = {x['value']: x for x in r.context['equipment_types']}
        self.assertEqual(opts['monitor']['count'], 1)
        self.assertEqual(opts['keyboard']['count'], 0)
        url = parse_qs(opts['keyboard']['query'])
        self.assertEqual(url['type'], ['keyboard'])
        self.assertEqual(url['q'], ['alpha'])
        self.assertEqual(url['lab'], [str(self.lab1.pk)])
        self.assertEqual(url['condition'], ['good'])
        self.assertEqual(url['per_page'], ['25'])
        self.assertNotIn('page', url)
        self.assertIn('type=monitor', r.context['export_qs'])
        self.assertIn('type=monitor', r.context['qs_no_page'])
        self.client.force_login(self.incharge)
        r = self.client.get(reverse('inventory'), {'type': 'monitor', 'lab': str(self.lab2.pk)})
        self.assertEqual([x.asset_tag for x in r.context['items']], ['MON-A'])
        self.assertEqual(next(x for x in r.context['equipment_types'] if x['value'] == 'monitor')['count'], 1)
        self.assertNotContains(r, 'name="lab"')

    def test_adding_monitor_creates_own_asset_tag_and_updates_count(self):
        data = {'asset_type': 'monitor', 'asset_tag': 'MON-C', 'name': 'Monitor Gamma',
                'category': 'New display', 'lab': self.lab1.pk, 'condition': 'good', 'quantity': 1}
        r = self.client.post(reverse('inventory_create'), data,
                             HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()['success'], r.content[:400])
        self.assertEqual(parse_qs(urlparse(r.json()['redirect']).query)['type'], ['monitor'])
        r = self.client.get(reverse('inventory'), {'type': 'monitor'})
        self.assertEqual(next(x for x in r.context['equipment_types'] if x['value']=='monitor')['count'], 3)
        self.assertIn('MON-C', [x.asset_tag for x in r.context['items']])
        self.assertContains(r, 'MON-C')
        # Category is no longer an input: it is filled from the Equipment Type.
        self.assertEqual(InventoryItem.objects.get(asset_tag='MON-C').category, 'Monitor')
        # Category is saved for details/search but no longer repeated in each row.
        table = r.content.decode().split('<table class="inv-table">', 1)[1].split('</table>', 1)[0]
        self.assertNotIn('New display</td>', table)

    def test_selected_type_pagination_and_excel_export(self):
        from openpyxl import load_workbook
        for n in range(24):
            InventoryItem.objects.create(name=f'Monitor Batch {n:02d}', asset_type='monitor',
                                         asset_tag=f'MON-X{n:02d}', category='Displays',
                                         quantity=1, condition='good', lab=self.lab1)
        r = self.client.get(reverse('inventory'), {'type': 'monitor', 'per_page': '10', 'page': '2'})
        self.assertEqual((r.context['page_obj'].number, len(r.context['items'])), (2, 10))
        self.assertEqual(r.context['selected_type_count'], 26)
        self.assertIn('type=monitor', r.context['qs_no_page'])
        self.assertNotIn('page=2', r.context['qs_no_page'])
        for link in r.context['equipment_types']:
            self.assertNotIn('page=', link['query'])
        exported = self.client.get(reverse('inventory_export'), {'type': 'monitor', 'format': 'excel'})
        self.assertEqual(exported.status_code, 200)
        sheet = load_workbook(BytesIO(exported.content)).active
        tags = {row[0] for row in sheet.iter_rows(values_only=True)}
        self.assertIn('MON-X23', tags)
        self.assertIn('MON-A', tags)
        self.assertNotIn('KEY-A', tags)
        self.assertEqual(len([tag for tag in tags if str(tag).startswith('MON-')]), 26)

    def test_add_button_is_only_in_equipment_status(self):
        self.assertContains(self.client.get(reverse('inventory')), 'class="action-btn primary js-modal-link inv-toolbar-add"')
        for route in ('maintenance_logs', 'inventory_checklist'):
            response = self.client.get(reverse(route))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, 'class="action-btn primary js-modal-link inv-toolbar-add"')
        # Equipment Reports is now a legacy redirect to consolidated Reported Issues.
        response = self.client.get(reverse('equipment_issues'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/issues/?report_type=equipment')
        self.client.force_login(self.incharge)
        self.assertNotContains(self.client.get(reverse('inventory')), 'class="action-btn primary js-modal-link inv-toolbar-add"')
