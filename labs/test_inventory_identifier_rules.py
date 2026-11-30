"""Isolated regression cases for Add/Edit identifier and quantity rules."""
from datetime import time
from django.test import TestCase
from labs.forms import InventoryItemForm
from labs.models import InventoryItem, Lab


class InventoryIdentifierRulesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Asset Rules Test Lab', opening_time=time(7), closing_time=time(21))

    def form(self, *, kind='other', tag='', serial='', quantity=1, category='Hardware', instance=None):
        return InventoryItemForm(data={
            'asset_type': kind, 'asset_tag': tag, 'serial_number': serial,
            'name': 'Test equipment', 'category': category,
            'lab': self.lab.pk, 'condition': 'good', 'quantity': quantity,
        }, instance=instance)

    def test_two_bulk_records_may_have_blank_identifiers(self):
        first = self.form(quantity=5, category='System unit')
        self.assertTrue(first.is_valid(), first.errors)
        a = first.save()
        second = self.form(quantity=2, category='Monitor')
        self.assertTrue(second.is_valid(), second.errors)
        b = second.save()
        self.assertNotEqual(a.pk, b.pk)
        self.assertIsNone(a.asset_tag)
        self.assertIsNone(b.asset_tag)
        self.assertEqual((a.serial_number, b.serial_number), ('', ''))

    def test_nonblank_asset_tag_must_be_unique_across_types(self):
        self.assertTrue(self.form(kind='other', tag='CABLE-1', quantity=5).is_valid())
        self.form(kind='other', tag='CABLE-1', quantity=5).save()
        duplicate_bulk = self.form(kind='other', tag=' cable-1 ', quantity=3)
        self.assertIn('asset_tag', duplicate_bulk.errors)
        duplicate_tracked = self.form(kind='monitor', tag='CABLE-1', quantity=1)
        self.assertIn('asset_tag', duplicate_tracked.errors)

    def test_bulk_quantity_requires_positive_integer(self):
        for value in ('0', '-1', '1.5', 'abc', ''):
            with self.subTest(value=value):
                self.assertIn('quantity', self.form(quantity=value).errors)
        self.assertTrue(self.form(quantity='5').is_valid())

    def test_tracked_always_requires_tag_and_quantity_one_serial_optional(self):
        for kind in ('system_unit', 'monitor', 'keyboard', 'mouse', 'ups', 'printer',
                     'projector', 'network_device'):
            with self.subTest(kind=kind):
                self.assertIn('asset_tag', self.form(kind=kind, tag='').errors)
                self.assertIn('quantity', self.form(kind=kind, tag=kind, quantity=2).errors)
                valid = self.form(kind=kind, tag=f'ASSET-{kind}', serial='', quantity=1)
                self.assertTrue(valid.is_valid(), valid.errors)

    def test_bulk_five_to_system_unit_blocked_even_if_submitted_quantity_one(self):
        original = self.form(kind='other', tag='', quantity=5)
        self.assertTrue(original.is_valid(), original.errors)
        item = original.save()
        edit = self.form(kind='system_unit', tag='SYS-001', quantity=1, instance=item)
        self.assertFalse(edit.is_valid())
        self.assertIn('This record contains 5 units. Each system unit needs its own inventory record and unique asset tag.',
                      edit.errors['asset_type'])
        item.refresh_from_db()
        self.assertEqual((item.asset_type, item.quantity, item.asset_tag), ('other', 5, None))

    def test_bulk_one_to_tracked_allowed_with_unique_tag_and_no_serial(self):
        bulk = self.form(kind='other', quantity=1)
        self.assertTrue(bulk.is_valid(), bulk.errors)
        item = bulk.save()
        edit = self.form(kind='monitor', tag='MON-NEW', serial='', quantity=1, instance=item)
        self.assertTrue(edit.is_valid(), edit.errors)
        changed = edit.save()
        self.assertEqual((changed.asset_type, changed.quantity, changed.asset_tag, changed.serial_number),
                         ('monitor', 1, 'MON-NEW', ''))

    def test_previous_tracked_quantity_above_one_cannot_be_saved_as_tracked(self):
        legacy = InventoryItem.objects.create(name='Old keyboard group', asset_type='keyboard',
                   quantity=3, category='Hardware', lab=self.lab, condition='good')
        form = self.form(kind='keyboard', tag='KBD-NEW', quantity=3, instance=legacy)
        self.assertIn('quantity', form.errors)

    def test_last_checked_not_editable_and_existing_inspection_date_is_preserved(self):
        from django.utils import timezone
        original = self.form(kind='other', quantity=5)
        self.assertTrue(original.is_valid(), original.errors)
        item = original.save()
        inspection_date = timezone.localdate()
        InventoryItem.objects.filter(pk=item.pk).update(last_checked=inspection_date)
        item.refresh_from_db()
        edit = InventoryItemForm(data={
            'asset_type': 'other', 'name': 'Test equipment', 'lab': self.lab.pk,
            'condition': 'fair', 'quantity': 5, 'last_checked': '2099-01-01',
        }, instance=item)
        self.assertNotIn('last_checked', edit.fields)
        self.assertTrue(edit.is_valid(), edit.errors)
        edit.save()
        item.refresh_from_db()
        self.assertEqual(item.last_checked, inspection_date)

    def test_form_labels_and_identifier_help_text(self):
        form = self.form(kind='other', quantity=5)
        self.assertEqual(form.fields['name'].label, 'Equipment Name')
        self.assertIn('School-assigned ID', form.fields['asset_tag'].help_text)
        self.assertIn('Manufacturer', form.fields['serial_number'].help_text)
        self.assertNotIn('last_checked', form.fields)
