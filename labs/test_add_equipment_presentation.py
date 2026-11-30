"""Inventory -> Add Equipment: no static help text under the fields; examples
live in placeholders (never saved), dropdown prompts stay, and validation
errors still show beside their field. Edit Equipment keeps its help text."""
import re

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from labs.models import PC, InventoryItem, Lab

User = get_user_model()
AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
STATIC_HELP = ('School-assigned ID', 'Manufacturer', 'Example:', 'Optional. Default: No custodian',
               'Choose the retired item this new equipment replaces', 'Resolved requires repair verification')


def field_block(html, name):
    """The form-group that holds the input/select named `name`."""
    at = html.index(f'name="{name}"')
    start = html.rindex('<div class="form-group', 0, at)
    end = html.find('<div class="form-group', at)
    return html[start:end if end != -1 else at + 2000]


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   CLOUD_SYNC_ROLE='edge')
class AddEquipmentPresentationTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email='ae-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.lab = Lab.objects.create(name='Lab 01')
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC 01', ip_address='192.0.2.71')
        self.client.force_login(self.admin)

    def add_form(self):
        r = self.client.get(reverse('inventory_create'), **AJAX)
        self.assertEqual(r.status_code, 200)
        return r.content.decode()

    def post(self, **fields):
        data = {'lab': str(self.lab.pk), 'condition': 'good', 'quantity': '1', 'registration_token': 'ae',
                'name': '', 'asset_tag': '', 'asset_type': ''}
        data.update(fields)
        return self.client.post(reverse('inventory_create'), data, **AJAX)

    def test_add_form_has_placeholders_and_prompts_but_no_static_help(self):
        html = self.add_form()
        for text in STATIC_HELP:
            self.assertNotIn(text, html)
        self.assertNotIn('_help"', html)                    # no help spans, no aria-describedby to one
        self.assertIn('placeholder="e.g. Dell 24-inch Monitor"', field_block(html, 'name'))
        self.assertIn('placeholder="e.g. MON-002"', field_block(html, 'asset_tag'))
        self.assertIn('placeholder="e.g. CN-0ABC123"', field_block(html, 'serial_number'))
        for prompt in ('Select type', 'Select condition', 'Not assigned to a workstation', 'No custodian',
                       'Not replacing retired equipment'):
            self.assertIn(f'>{prompt}</option>', html)
        self.assertIsNone(re.search(r'value="e\.g\.', html))  # examples are never values
        # headings, the quantity behaviour and the replacement status line are unchanged
        for kept in ('1. Equipment Information', '2. Equipment Assignment', '3. Condition &amp; Quantity',
                     '4. Additional Details (optional)', 'id="inv-quantity-help"', 'id="inv-tracked-notice"',
                     'id="inv-replacement-empty"'):
            self.assertIn(kept, html)

    def test_monitor_errors_show_beside_their_fields(self):
        r = self.post(asset_type='monitor', name='', asset_tag='', quantity='1')
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('form-errors', field_block(html, 'asset_tag'))   # tag required for a monitor
        self.assertIn('form-errors', field_block(html, 'name'))
        self.assertIn('placeholder="e.g. MON-002"', field_block(html, 'asset_tag'))
        self.assertNotIn('Example:', html)
        self.assertFalse(InventoryItem.objects.exists())

        r = self.post(asset_type='monitor', name='Dell 24-inch Monitor', asset_tag='MON-002',
                      assigned_pc=str(self.pc.pk))
        self.assertTrue(r.json()['success'])
        item = InventoryItem.objects.get()
        self.assertEqual((item.asset_tag, item.quantity, item.assigned_pc_id), ('MON-002', 1, self.pc.pk))

    def test_bulk_item_errors_and_blank_fields_save_blank(self):
        r = self.post(asset_type='other', name='Ethernet cable', quantity='0')
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('form-errors', html[html.index('name="quantity"'):html.index('name="quantity"') + 800])
        self.assertNotIn('Example:', html)

        r = self.post(asset_type='other', name='Ethernet cable', quantity='25')
        self.assertTrue(r.json()['success'])
        item = InventoryItem.objects.get()
        self.assertEqual(item.quantity, 25)
        for value in (item.asset_tag or '', item.serial_number or '', item.brand or '', item.model_name or '',
                      item.notes or ''):
            self.assertNotIn('e.g.', value)                           # placeholders never saved
        self.assertEqual(item.asset_tag or '', '')

    def test_edit_form_keeps_its_help_text(self):
        item = InventoryItem.objects.create(asset_type='monitor', asset_tag='MON-009', name='Monitor',
                                            category='Monitor', quantity=1, condition='good', lab=self.lab)
        html = self.client.get(reverse('inventory_update', args=[item.pk]), **AJAX).content.decode()
        self.assertIn('School-assigned ID', html)
