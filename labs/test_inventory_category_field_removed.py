"""The separate Category input is gone from Add / Edit / View Equipment.
The `category` column is kept: Add fills it from the Equipment Type and Edit
keeps whatever value the record already had."""
from datetime import time

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from labs.forms import InventoryItemForm
from labs.models import InventoryItem, Lab

XHR = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class InventoryCategoryFieldRemovedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Cat Lab', opening_time=time(7), closing_time=time(21))
        cls.admin = get_user_model().objects.create_user(
            email='cat-admin@example.test', password='test-12345678', role='admin', email_verified=True)
        cls.item = InventoryItem.objects.create(
            name='Old Monitor', asset_type='monitor', asset_tag='CAT-MON-1', category='Display peripherals',
            quantity=1, condition='good', lab=cls.lab)

    def setUp(self):
        self.client.force_login(self.admin)

    def data(self, **extra):
        base = {'asset_type': 'monitor', 'asset_tag': 'CAT-MON-2', 'name': 'New Monitor',
                'lab': self.lab.pk, 'condition': 'good', 'quantity': 1}
        base.update(extra)
        return base

    def test_form_has_no_category_field_and_keeps_equipment_type_options(self):
        form = InventoryItemForm()
        self.assertNotIn('category', form.fields)
        self.assertEqual(form.fields['asset_type'].label, 'Equipment Type')
        values = [v for v, _ in form.fields['asset_type'].choices if v]
        self.assertEqual(values, ['system_unit', 'monitor', 'keyboard', 'mouse', 'ups', 'printer',
                                  'projector', 'network_device', 'other'])

    def test_add_and_edit_pages_render_no_category_input(self):
        for url in (reverse('inventory_create'), reverse('inventory_update', args=[self.item.pk])):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            self.assertNotContains(r, 'name="category"')
            self.assertNotContains(r, 'Category is only a descriptive label')
            self.assertContains(r, 'Equipment Type')

    def test_add_fills_category_from_equipment_type(self):
        r = self.client.post(reverse('inventory_create'), self.data(), **XHR)
        self.assertTrue(r.json()['success'], r.content[:400])
        self.assertEqual(InventoryItem.objects.get(asset_tag='CAT-MON-2').category, 'Monitor')

    def test_add_ignores_a_submitted_category(self):
        r = self.client.post(reverse('inventory_create'),
                             self.data(asset_type='other', asset_tag='', name='HDMI cables',
                                       quantity=12, category='Hacked'), **XHR)
        self.assertTrue(r.json()['success'], r.content[:400])
        self.assertEqual(InventoryItem.objects.get(name='HDMI cables').category, 'Other / bulk item')

    def test_edit_preserves_existing_category(self):
        r = self.client.post(reverse('inventory_update', args=[self.item.pk]),
                             self.data(asset_tag='CAT-MON-1', name='Renamed Monitor', condition='fair',
                                       category='Overwritten'), **XHR)
        self.assertTrue(r.json()['success'], r.content[:400])
        self.item.refresh_from_db()
        self.assertEqual((self.item.name, self.item.condition, self.item.category),
                         ('Renamed Monitor', 'fair', 'Display peripherals'))

    def test_edit_fills_a_blank_legacy_category(self):
        InventoryItem.objects.filter(pk=self.item.pk).update(category='')
        r = self.client.post(reverse('inventory_update', args=[self.item.pk]),
                             self.data(asset_tag='CAT-MON-1', name='Old Monitor'), **XHR)
        self.assertTrue(r.json()['success'], r.content[:400])
        self.item.refresh_from_db()
        self.assertEqual(self.item.category, 'Monitor')

    def test_view_equipment_has_no_category_row(self):
        r = self.client.get(reverse('inventory_detail', args=[self.item.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, '<tr><td>Equipment Type</td><td>Monitor</td></tr>', html=True)
        self.assertNotContains(r, '<td>Category</td>')
        self.assertNotContains(r, 'Display peripherals')
