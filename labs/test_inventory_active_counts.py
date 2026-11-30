"""Equipment Status counts follow ONE rule: active records only.

The summary cards, the equipment-type buttons, "All Equipment", the table and
its export all leave out Retired / Disposed records; retired records appear
only under the "Retired equipment" card and the Retired Equipment page.
"""
from datetime import time
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from labs.models import InventoryItem, Lab

User = get_user_model()


def item(lab, tag, asset_type, status='in_service', **kw):
    defaults = {'name': f'{asset_type} {tag}', 'category': asset_type.title(), 'quantity': 1,
                'condition': 'good', 'asset_type': asset_type, 'asset_tag': tag, 'status': status}
    if status == 'retired':
        defaults.update(retired_at=timezone.now(), retirement_reason='End of life', condition='damaged')
    defaults.update(kw)
    return InventoryItem.objects.create(lab=lab, **defaults)


class EquipmentStatusActiveCountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab1 = Lab.objects.create(name='Count Lab 1', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name='Count Lab 2', opening_time=time(7), closing_time=time(21))
        cls.admin = User.objects.create_user(email='count-admin@x.test', password='pw-12345678',
                                             role='admin', email_verified=True)
        cls.ic1 = User.objects.create_user(email='count-ic1@x.test', password='pw-12345678',
                                           role='incharge', assigned_lab=cls.lab1, email_verified=True)
        # The reported case: 1 keyboard in service + 2 retired keyboards.
        item(cls.lab1, 'KB-ACT', 'keyboard')
        item(cls.lab1, 'KB-RET-1', 'keyboard', 'retired')
        item(cls.lab1, 'KB-RET-2', 'keyboard', 'retired')
        # Other statuses: disposed is inactive too; has_issue / missing are active.
        item(cls.lab1, 'MON-DISP', 'monitor', 'disposed', condition='damaged')
        item(cls.lab1, 'MS-ISSUE', 'mouse', 'has_issue')
        item(cls.lab2, 'MON-L2', 'monitor', 'missing')

    def setUp(self):
        self.client.force_login(self.admin)

    def page(self, **params):
        response = self.client.get(reverse('inventory'), params)
        self.assertEqual(response.status_code, 200)
        return response

    @staticmethod
    def type_counts(response):
        return {t['value']: t['count'] for t in response.context['equipment_types']}

    def test_cards_categories_and_all_equipment_use_the_same_active_rule(self):
        ctx = self.page().context
        self.assertEqual(ctx['cards']['total_assets'], 3)            # KB-ACT, MS-ISSUE, MON-L2
        self.assertEqual(ctx['cards']['retired'], 2)
        counts = self.type_counts(self.page())
        self.assertEqual(counts['keyboard'], 1)                       # was 3 (2 retired counted)
        self.assertEqual(counts['monitor'], 1)                        # disposed monitor left out
        self.assertEqual(counts['mouse'], 1)
        self.assertEqual(ctx['all_equipment_count'], ctx['cards']['total_assets'])
        self.assertEqual(sum(counts.values()), ctx['all_equipment_count'])

    def test_all_equipment_and_category_lists_exclude_retired_and_disposed(self):
        response = self.page(type='all', per_page=50)
        tags = {i.asset_tag for i in response.context['items']}
        self.assertEqual(tags, {'KB-ACT', 'MS-ISSUE', 'MON-L2'})
        self.assertEqual(response.context['selected_type_count'], 3)
        keyboards = self.page(type='keyboard')
        self.assertEqual([i.asset_tag for i in keyboards.context['items']], ['KB-ACT'])
        self.assertEqual(keyboards.context['selected_type_count'], 1)

    def test_status_filter_offers_only_active_statuses(self):
        ctx = self.page(type='all').context
        values = [value for value, _label in ctx['status_choices']]
        self.assertNotIn('retired', values)
        self.assertNotIn('disposed', values)
        self.assertIn('missing', values)
        # A hand-edited ?status=retired is ignored instead of showing retired rows.
        tags = {i.asset_tag for i in self.page(type='all', status='retired').context['items']}
        self.assertEqual(tags, {'KB-ACT', 'MS-ISSUE', 'MON-L2'})

    def test_export_matches_the_active_list(self):
        response = self.client.get(reverse('inventory_export'), {'type': 'all', 'format': 'excel'})
        self.assertEqual(response.status_code, 200)
        values = {str(c) for row in load_workbook(BytesIO(response.content)).active.iter_rows(values_only=True)
                  for c in row if c}
        self.assertTrue({'KB-ACT', 'MS-ISSUE', 'MON-L2'} <= values)
        self.assertFalse({'KB-RET-1', 'KB-RET-2', 'MON-DISP'} & values)

    def test_retired_items_listed_only_under_retired_equipment(self):
        response = self.client.get(reverse('inventory_retired'))
        self.assertContains(response, 'KB-RET-1')
        self.assertContains(response, 'KB-RET-2')
        self.assertNotContains(response, 'KB-ACT')

    def test_counts_after_retiring_an_item(self):
        InventoryItem.objects.filter(asset_tag='MS-ISSUE').update(status='retired', retired_at=timezone.now())
        response = self.page()
        self.assertEqual(response.context['cards']['total_assets'], 2)
        self.assertEqual(response.context['cards']['retired'], 3)
        self.assertEqual(self.type_counts(response)['mouse'], 0)
        self.assertEqual(response.context['all_equipment_count'], 2)

    def test_incharge_counts_are_lab_scoped_and_consistent(self):
        self.client.force_login(self.ic1)
        response = self.page()
        self.assertEqual(response.context['cards']['total_assets'], 2)   # KB-ACT, MS-ISSUE
        self.assertEqual(response.context['cards']['retired'], 2)
        self.assertEqual(response.context['all_equipment_count'], 2)
        self.assertEqual(self.type_counts(response)['monitor'], 0)       # lab 2 / disposed not counted

    def test_six_summary_cards_with_subtext_tooltips(self):
        html = self.page().content.decode()
        start = html.index('<div class="inv-metrics">')
        cards = html[start:html.index('inv-category-panel', start)]
        self.assertEqual(cards.count('inv-metric-label'), 6)
        for label in ('Active assets', 'Serviceable', 'Has issue', 'Under maintenance', 'Missing',
                      'Retired Equipment'):
            self.assertIn(label, cards)
        self.assertEqual(cards.count('class="inv-metric-sub" title="'), 6)
        self.assertIn(f'href="{reverse("inventory_retired")}"', cards)
        self.assertIn('ic-purple', cards)
