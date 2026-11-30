"""Inventory Phase 1: equipment records, Add/Edit rules, the Equipment Status
table (cards, filters, pagination, export, detail) and the data migration."""
import importlib
from datetime import time, timedelta
from io import BytesIO, StringIO

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from labs.asset_types import classify
from labs.forms import InventoryItemForm
from labs.models import PC, InventoryItem, Lab

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
migration_0022 = importlib.import_module('labs.migrations.0022_inventory_phase1_data')


def item(lab, name, **kw):
    defaults = {'category': 'Hardware', 'quantity': 1, 'condition': 'good'}
    defaults.update(kw)
    return InventoryItem.objects.create(lab=lab, name=name, **defaults)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class InventoryEquipmentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab1 = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(7), closing_time=time(21))
        cls.pc1 = PC.objects.create(lab=cls.lab1, pc_id='PC-01')
        cls.pc2 = PC.objects.create(lab=cls.lab2, pc_id='PC-21')
        mk = User.objects.create_user
        cls.admin = mk(email='inv-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ic1 = mk(email='inv-ic1@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab1,
                     email_verified=True, first_name='Ian', last_name='One')
        cls.ic2 = mk(email='inv-ic2@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab2,
                     email_verified=True)

    def form(self, data, instance=None):
        base = {'asset_type': 'monitor', 'asset_tag': 'MON-001', 'name': 'Dell monitor', 'category': '',
                'lab': self.lab1.pk, 'condition': 'good', 'quantity': 1}
        base.update(data)
        return InventoryItemForm(data=base, instance=instance)

    # ---- data migration: map choices, fill type, reversible, nothing lost
    def test_migration_maps_choices_fills_type_and_reverses_exactly(self):
        rows = {
            'kbd': item(self.lab1, 'Keyboard', quantity=2),
            'mon': item(self.lab1, 'Monitor', quantity=2),
            'combo': item(self.lab1, 'Keyboard and mouse combo'),
            'cable': item(self.lab1, 'HDMI cable', category='Cables', quantity=20),
        }
        Item = InventoryItem.objects
        Item.filter(pk=rows['kbd'].pk).update(condition='needs_check', status='under_repair', asset_type='')
        Item.filter(pk=rows['mon'].pk).update(condition='faulty', status='operational', asset_type='')
        Item.filter(pk=rows['combo'].pk).update(condition='good', status='retired', asset_type='')
        Item.filter(pk=rows['cable'].pk).update(condition='fair', status='operational', asset_type='')
        before = list(Item.order_by('pk').values_list('pk', 'name', 'quantity', 'lab_id'))
        migration_0022.forward(django_apps, None)
        got = {k: Item.get(pk=v.pk) for k, v in rows.items()}
        self.assertEqual((got['kbd'].condition, got['kbd'].needs_inspection, got['kbd'].status, got['kbd'].asset_type),
                         ('fair', True, 'under_maintenance', 'keyboard'))
        self.assertEqual((got['mon'].condition, got['mon'].status, got['mon'].asset_type), ('damaged', 'in_service', 'monitor'))
        self.assertEqual((got['combo'].status, got['combo'].asset_type), ('retired', ''))   # unclear: left for review
        self.assertEqual((got['cable'].status, got['cable'].asset_type), ('in_service', 'other'))
        self.assertEqual(list(Item.order_by('pk').values_list('pk', 'name', 'quantity', 'lab_id')), before)
        migration_0022.reverse(django_apps, None)
        back = {k: Item.get(pk=v.pk) for k, v in rows.items()}
        self.assertEqual((back['kbd'].condition, back['kbd'].status), ('needs_check', 'under_repair'))
        self.assertEqual((back['mon'].condition, back['mon'].status), ('faulty', 'operational'))
        self.assertEqual((back['combo'].status, back['cable'].status, back['cable'].condition),
                         ('retired', 'operational', 'fair'))

    def test_type_from_category_or_clear_name_only(self):
        self.assertEqual(classify('Hardware', 'Keyboard')[0], 'keyboard')
        self.assertEqual(classify('', 'System unit')[0], 'system_unit')
        self.assertEqual(classify('Hardware', 'Dell 24 monitor')[0], 'monitor')
        self.assertEqual(classify('UPS', 'APC Back-UPS')[0], 'ups')
        self.assertEqual(classify('Cables', 'HDMI cable')[0], 'other')
        self.assertEqual(classify('Hardware', 'Keyboard and mouse combo')[0], '')      # two types: unclear
        self.assertEqual(classify('Hardware', 'Thing')[0], '')

    # ---- Add / Edit rules
    def test_tracked_item_needs_unique_tag_and_quantity_one(self):
        self.assertTrue(self.form({}).is_valid())
        self.form({}).save()
        dup = self.form({'asset_tag': ' mon-001 ', 'name': 'Other'})       # case and spaces ignored
        self.assertIn('already used by "Dell monitor" (Lab 01)', dup.errors['asset_tag'][0])
        self.assertIn('asset_tag', self.form({'asset_tag': ''}).errors)
        self.assertIn('quantity', self.form({'asset_tag': 'MON-002', 'quantity': 3}).errors)
        bulk = self.form({'asset_type': 'other', 'asset_tag': '', 'name': 'HDMI cable', 'quantity': 25})
        self.assertTrue(bulk.is_valid(), bulk.errors)
        self.assertEqual(bulk.cleaned_data['category'], 'Other / bulk item')            # category from the type

    def test_older_record_with_quantity_and_no_tag_is_kept_but_cannot_grow(self):
        old = item(self.lab1, 'Mouse', quantity=2, asset_type='mouse')
        edit = self.form({'asset_type': 'mouse', 'asset_tag': '', 'name': 'Mouse', 'quantity': 2}, instance=old)
        self.assertIn('quantity', edit.errors)  # legacy multiple tracked units must be fixed before saving
        grow = self.form({'asset_type': 'mouse', 'asset_tag': '', 'name': 'Mouse', 'quantity': 3}, instance=old)
        self.assertIn('quantity', grow.errors)

    def test_workstation_must_be_in_the_lab_and_one_of_each_type(self):
        self.assertIn('assigned_pc', self.form({'assigned_pc': self.pc2.pk}).errors)    # other lab
        self.form({'assigned_pc': self.pc1.pk}).save()
        clash = self.form({'asset_tag': 'MON-002', 'assigned_pc': self.pc1.pk})
        self.assertIn('PC-01 already has a monitor', str(clash.errors['assigned_pc']))
        kbd = self.form({'asset_type': 'keyboard', 'asset_tag': 'KBD-001', 'name': 'Keyboard',
                         'assigned_pc': self.pc1.pk})
        self.assertTrue(kbd.is_valid(), kbd.errors)                          # different accessory: fine
        InventoryItem.objects.filter(asset_tag='MON-001').update(status='retired')
        self.assertTrue(self.form({'asset_tag': 'MON-002', 'assigned_pc': self.pc1.pk}).is_valid())

    def test_custodian_dates_and_condition_rules(self):
        self.assertIn('custodian', self.form({'custodian': self.ic2.pk}).errors)       # In-Charge of another lab
        self.assertTrue(self.form({'custodian': self.ic1.pk}).is_valid())
        self.assertTrue(self.form({'custodian': self.admin.pk}).is_valid())
        tomorrow = timezone.localdate() + timedelta(days=1)
        self.assertIn('date_received', self.form({'date_received': tomorrow}).errors)
        damaged = self.form({'condition': 'damaged'})
        self.assertEqual(damaged.save().status, 'under_maintenance')       # never Damaged + In service

    def test_add_form_does_not_auto_assign_custodian_and_edit_keeps_identity(self):
        self.client.force_login(self.admin)
        r = self.client.get(reverse('inventory_create') + f'?lab={self.lab1.pk}', **MODAL)
        self.assertIsNone(r.context['form'].initial.get('custodian'))
        r = self.client.post(reverse('inventory_create'), {
            'asset_type': 'system_unit', 'asset_tag': 'SU-001', 'name': 'System unit', 'lab': self.lab1.pk,
            'assigned_pc': self.pc1.pk, 'custodian': self.ic1.pk, 'condition': 'good', 'quantity': 1}, **MODAL)
        self.assertEqual(r.json().get('success'), True, r.content[:300])
        su = InventoryItem.objects.get(asset_tag='SU-001')
        self.client.post(reverse('inventory_update', args=[su.pk]), {
            'asset_type': 'system_unit', 'asset_tag': 'SU-001', 'name': 'System unit (renamed)', 'lab': self.lab1.pk,
            'assigned_pc': self.pc1.pk, 'custodian': self.ic1.pk, 'condition': 'fair', 'quantity': 1}, **MODAL)
        su.refresh_from_db()
        self.assertEqual((su.pk, su.asset_tag, su.name, su.condition), (su.pk, 'SU-001', 'System unit (renamed)', 'fair'))

    def test_incharge_cannot_add_or_edit(self):
        self.client.force_login(self.ic1)
        self.assertEqual(self.client.get(reverse('inventory_create')).status_code, 403)

    # ---- Equipment Status table
    def make_table(self):
        item(self.lab1, 'Good mouse', asset_type='mouse', asset_tag='M-1')
        item(self.lab1, 'Fair keyboard', asset_type='keyboard', asset_tag='K-1', condition='fair')
        item(self.lab1, 'Broken monitor', asset_type='monitor', asset_tag='MON-9', condition='damaged',
             status='under_maintenance', serial_number='SN-XYZ')
        item(self.lab1, 'Lost projector', asset_type='projector', asset_tag='P-1', status='missing')
        item(self.lab1, 'Old CRT', asset_type='monitor', asset_tag='CRT-1', status='retired')
        item(self.lab1, 'HDMI cable', asset_type='other', quantity=30)
        item(self.lab2, 'Lab 2 UPS', asset_type='ups', asset_tag='U-2', assigned_pc=self.pc2)

    def test_cards_count_records_not_quantities(self):
        self.make_table()
        self.client.force_login(self.admin)
        cards = self.client.get(reverse('inventory')).context['cards']
        # active = everything but the retired CRT: 6 records. Serviceable = in service and
        # good/fair: mouse, keyboard, cables, Lab 2 UPS. Units add the 30 cables.
        self.assertEqual((cards['total_assets'], cards['serviceable'], cards['under_maintenance'], cards['missing']),
                         (6, 4, 1, 1))
        self.assertEqual(cards['total_units'], 35)
        self.client.force_login(self.ic1)
        self.assertEqual(self.client.get(reverse('inventory')).context['cards']['total_assets'], 5)

    def test_filters_search_and_lab_scope(self):
        self.make_table()
        self.client.force_login(self.admin)
        names = lambda **q: [i.name for i in self.client.get(reverse('inventory'), q).context['items']]
        self.assertEqual(names(type='monitor', q='sn-xyz'), ['Broken monitor'])            # serial number
        self.assertEqual(names(type='ups', q='PC-21'), ['Lab 2 UPS'])                  # workstation
        self.assertEqual(names(type='monitor', condition='damaged'), ['Broken monitor'])
        self.assertEqual(names(type='projector', status='missing'), ['Lost projector'])
        self.assertEqual(names(type='ups', lab=self.lab2.pk), ['Lab 2 UPS'])
        # bad value ignored; the retired Old CRT is listed only under Retired Equipment
        self.assertEqual(names(type='monitor', status='bogus'), ['Broken monitor'])
        self.client.force_login(self.ic1)
        r = self.client.get(reverse('inventory'), {'type': 'ups', 'lab': self.lab2.pk})   # tampered lab: ignored
        self.assertNotIn('Lab 2 UPS', [i.name for i in r.context['items']])
        self.assertNotContains(r, 'name="lab"')                             # no Laboratory filter for In-Charge

    def test_pagination_sizes_keep_filters_and_stable_order(self):
        for n in range(30):
            item(self.lab1, f'Cable {n:02d}', asset_type='other', quantity=1)
        self.client.force_login(self.admin)
        r = self.client.get(reverse('inventory'), {'type': 'other', 'q': 'cable'})
        self.assertEqual((r.context['paginator'].per_page, len(r.context['items'])), (10, 10))
        for size in (25, 50):
            self.assertEqual(self.client.get(reverse('inventory'), {'type': 'other', 'per_page': size}).context['paginator'].per_page, size)
        self.assertEqual(self.client.get(reverse('inventory'), {'type': 'other', 'per_page': 999}).context['paginator'].per_page, 10)
        r = self.client.get(reverse('inventory'), {'type': 'other', 'q': 'cable', 'per_page': 25, 'page': 2})
        self.assertEqual([i.name for i in r.context['items']], [f'Cable {n:02d}' for n in range(25, 30)])
        self.assertIn('q=cable', r.context['qs_no_page'])
        self.assertIn('per_page=25', r.context['qs_no_page'])
        self.assertNotIn('page=2', r.context['qs_no_page'].replace('per_page', ''))
        self.assertContains(r, 'Showing 26–30 of 30 items')

    def test_export_uses_the_same_filters_and_scope(self):
        from openpyxl import load_workbook
        self.make_table()
        self.client.force_login(self.admin)
        r = self.client.get(reverse('inventory_export'), {'format': 'excel', 'status': 'in_service'})
        ws = load_workbook(BytesIO(r.content)).active
        tags = {row[0] for row in ws.iter_rows(values_only=True)}
        self.assertTrue({'M-1', 'K-1', 'U-2'} <= tags)
        self.assertFalse({'MON-9', 'P-1', 'CRT-1'} & tags)
        self.assertEqual(self.client.get(reverse('inventory_export'), {'format': 'pdf'})['Content-Type'], 'application/pdf')
        self.client.force_login(self.ic1)
        ws = load_workbook(BytesIO(self.client.get(reverse('inventory_export'),
                                                   {'format': 'excel', 'lab': self.lab2.pk}).content)).active
        self.assertNotIn('U-2', {row[0] for row in ws.iter_rows(values_only=True)})

    def test_detail_status_rules_and_old_status_page(self):
        self.make_table()
        mon = InventoryItem.objects.get(asset_tag='MON-9')
        self.client.force_login(self.ic1)
        body = self.client.get(reverse('inventory_detail', args=[mon.pk]), **MODAL).content.decode()
        for text in ('Identification', 'Assignment', 'Condition and status', 'SN-XYZ'):
            self.assertIn(text, body)
        for status in ('missing', 'for_disposal', 'disposed'):              # workflow-only states
            self.client.post(reverse('inventory_status_update', args=[mon.pk]), {'status': status})
            mon.refresh_from_db()
            self.assertEqual(mon.status, 'under_maintenance', status)
        r = self.client.get(reverse('inventory_status_list') + '?q=mouse&status=in_service')
        self.assertRedirects(r, reverse('inventory') + '?q=mouse&status=in_service', fetch_redirect_response=False)

    def test_sync_from_an_older_server_maps_old_values(self):
        from cloud_sync.replica import _normalize_inventory
        self.assertEqual(_normalize_inventory({'condition': 'needs_check', 'status': 'operational'}),
                         {'condition': 'fair', 'status': 'in_service', 'needs_inspection': True})
        self.assertEqual(_normalize_inventory({'condition': 'faulty', 'status': 'under_repair'}),
                         {'condition': 'damaged', 'status': 'under_maintenance'})
        self.assertEqual(_normalize_inventory({'condition': 'good'}), {'condition': 'good'})

    def test_review_command_is_read_only(self):
        item(self.lab1, 'Keyboard', quantity=2, asset_type='keyboard')
        before = list(InventoryItem.objects.values())
        out = StringIO()
        call_command('inventory_review', stdout=out)
        self.assertIn('Tracked type with quantity > 1', out.getvalue())
        self.assertEqual(list(InventoryItem.objects.values()), before)
