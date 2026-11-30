"""Inventory details -> "Transfers and replacements": plain-English history,
newest first, written from the open record's point of view and from what each
movement recorded at the time (display only)."""
import re

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from labs.asset_workflows import transfer_asset
from labs.models import PC, AssetMovement, InventoryItem, Lab

User = get_user_model()
AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


def text_of(html):
    return ' '.join(re.sub(r'<[^>]+>', ' ', html).split()).replace(' .', '.').replace(' ,', ',')


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   CLOUD_SYNC_ROLE='edge')
class AssetHistoryTests(TestCase):
    OLD_TAG, NEW_TAG = 'keyboard 001', 'asset tag'

    def setUp(self):
        self.admin = User.objects.create_user(email='ah-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True, first_name='Ada', last_name='Admin')
        self.lab = Lab.objects.create(name='Lab 01')
        self.lab2 = Lab.objects.create(name='Lab 02')
        self.incharge = User.objects.create_user(email='ah-ic@x.test', password='pw-12345678', role='incharge',
                                                 assigned_lab=self.lab, email_verified=True)
        self.pc1 = PC.objects.create(lab=self.lab, pc_id='PC 01', ip_address='192.0.2.91')
        self.pc2 = PC.objects.create(lab=self.lab, pc_id='PC 02', ip_address='192.0.2.92')
        self.client.force_login(self.admin)
        self.old = InventoryItem.objects.create(asset_type='keyboard', asset_tag=self.OLD_TAG, name='Keyboard',
                                                category='Keyboard', quantity=1, condition='good', lab=self.lab,
                                                assigned_pc=self.pc1)
        # retire the old keyboard off PC 01, register its replacement there, then move the new one
        r = self.client.post(reverse('inventory_status_update', args=[self.old.pk]),
                             {'status': 'retired', 'reason': 'Broken keys', 'next': 'detail'}, **AJAX)
        self.assertTrue(r.json()['success'])
        r = self.client.post(reverse('inventory_create'), {
            'asset_type': 'keyboard', 'asset_tag': self.NEW_TAG, 'name': 'Keyboard', 'lab': str(self.lab.pk),
            'assigned_pc': str(self.pc1.pk), 'quantity': '1', 'condition': 'good', 'registration_token': 'ah1',
            'replacement_for': str(self.old.pk)}, **AJAX)
        self.assertTrue(r.json()['success'])
        self.new = InventoryItem.objects.get(asset_tag=self.NEW_TAG)
        transfer_asset(self.new, self.admin, self.lab, self.pc2, timezone.localdate(), 'Needed at PC 02')

    def details(self, item, user=None):
        if user:
            self.client.force_login(user)
        r = self.client.get(reverse('inventory_detail', args=[item.pk]), **AJAX)
        self.assertEqual(r.status_code, 200)
        return r

    def section(self, html):
        start = html.index('Transfers and replacements')
        return html[start:html.index('</ol>', start) + 5] if '<ol class="ah-list"' in html[start:] else html[start:start + 600]

    # ------------------------------------------------------------------ both sides of a replacement
    def test_new_item_reads_replaced_and_moved(self):
        r = self.details(self.new)
        html = self.section(r.content.decode())
        text = text_of(html)
        self.assertIn('This keyboard replaced keyboard 001 on PC 01, Lab 01.', text)   # recorded at the time
        self.assertIn('Moved from PC 01 to PC 02 in Lab 01.', text)                  # the later transfer
        self.assertIn('Needed at PC 02', text)
        self.assertLess(text.index('Moved from PC 01 to PC 02'), text.index('This keyboard replaced'))  # newest first
        self.assertIn(f'href="{reverse("inventory_detail", args=[self.old.pk])}" class="js-modal-link ah-link">'
                      f'{self.OLD_TAG}</a>', html)                                        # clickable tag
        self.assertEqual(text.count('Recorded by Ada Admin'), 2)
        self.assertEqual([e['label'] for e in r.context['history']], ['Transfer', 'Replacement'])

    def test_old_item_reads_replaced_by(self):
        r = self.details(self.old)
        html = self.section(r.content.decode())
        text = text_of(html)
        self.assertIn('This keyboard was replaced by asset tag on PC 01, Lab 01.', text)
        self.assertNotIn('PC 02', text)                                    # later move of the new one isn't its story
        self.assertIn('Removed from PC 01 in Lab 01 and marked Retired.', text)
        self.assertIn(f'href="{reverse("inventory_detail", args=[self.new.pk])}" class="js-modal-link ah-link">'
                      f'{self.NEW_TAG}</a>', html)
        self.assertEqual([e['label'] for e in r.context['history']], ['Replaced', 'Transfer'])

    # ------------------------------------------------------------------ permissions, missing data, lab-only
    def test_related_tag_is_plain_text_outside_the_viewers_scope(self):
        far = InventoryItem.objects.create(asset_type='keyboard', asset_tag='KB-FAR', name='Keyboard',
                                           category='Keyboard', quantity=1, condition='good', lab=self.lab2)
        AssetMovement.objects.create(asset=self.old, kind='replaced', moved_on=timezone.localdate(), from_lab=self.lab,
                                     from_pc=self.pc1, related_asset=far, reason='legacy link', actor=None)
        html = self.section(self.details(self.old, user=self.incharge).content.decode())
        self.assertIn('<span class="ah-ref">KB-FAR</span>', html)
        self.assertNotIn(reverse('inventory_detail', args=[far.pk]), html)
        self.assertIn('Recorded by not recorded', text_of(html))
        html = self.section(self.details(self.old, user=self.admin).content.decode())
        self.assertIn(reverse('inventory_detail', args=[far.pk]), html)   # the Admin may open it

    def test_replacement_not_recorded_and_lab_only_moves(self):
        item = InventoryItem.objects.create(asset_type='monitor', asset_tag='MON-X', name='Monitor',
                                            category='Monitor', quantity=1, condition='good', lab=self.lab)
        AssetMovement.objects.create(asset=item, kind='replaced', moved_on=timezone.localdate(), from_lab=self.lab,
                                     from_pc=self.pc1, reason='old record', actor=self.admin)
        AssetMovement.objects.create(asset=item, kind='transfer', moved_on=timezone.localdate(), from_lab=self.lab,
                                     to_lab=self.lab2, reason='Storage move', actor=self.admin)
        text = text_of(self.section(self.details(item).content.decode()))
        self.assertIn('This monitor was replaced on PC 01, Lab 01. Replacement item not recorded.', text)
        self.assertIn('Moved from Lab 01 to Lab 02.', text)

    def test_viewing_changes_no_records(self):
        before = list(AssetMovement.objects.order_by('pk').values_list())
        items = list(InventoryItem.objects.order_by('pk').values_list('status', 'assigned_pc_id', 'lab_id'))
        self.details(self.old)
        self.details(self.new)
        self.assertEqual(list(AssetMovement.objects.order_by('pk').values_list()), before)
        self.assertEqual(list(InventoryItem.objects.order_by('pk').values_list('status', 'assigned_pc_id', 'lab_id')),
                         items)
