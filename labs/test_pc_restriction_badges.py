"""PC Power Status: "why is this workstation restricted" badges on the PC row.

Full sequence with isolated data: retire PC 01's required keyboard -> a
clickable "Missing required keyboard" badge appears beside Offline (first
render, auto-refresh API and after "Check now") and opens PC 01's Linked
equipment modal -> a defective replacement does not clear it -> a working
replacement does, while other restrictions stay and connectivity / the
Offline count are unaffected throughout."""
import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from labs.models import PC, InventoryItem, Lab
from labs.pc_restrictions import blockers, component_gaps, refresh_pc

User = get_user_model()
AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


def row_html(page, pc_id):
    match = re.search(rf'<tr data-pc="{re.escape(pc_id)}">(.*?)</tr>', page, re.S)
    assert match, f'no row for {pc_id}'
    return match.group(1)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   CLOUD_SYNC_ROLE='edge')
class RestrictionBadgeTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email='rb-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.lab = Lab.objects.create(name='Lab 01')
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC 01', ip_address='192.0.2.51', status='offline')
        self.pc2 = PC.objects.create(lab=self.lab, pc_id='PC 02', ip_address='192.0.2.52', status='online')

        def item(asset_type, tag, name, pc=None, **extra):
            data = dict(asset_type=asset_type, asset_tag=tag, name=name, category=name, quantity=1,
                        condition='good', lab=self.lab, assigned_pc=pc)
            data.update(extra)
            return InventoryItem.objects.create(**data)
        self.keyboard = item('keyboard', 'KB-001', 'Keyboard', self.pc)
        self.monitor = item('monitor', 'MON-001', 'Monitor', self.pc)
        self.mouse = item('mouse', 'MS-001', 'Mouse', self.pc)
        self.item = item
        self.client.force_login(self.admin)

    # ------------------------------------------------------------------ helpers
    def first_render_row(self):
        return row_html(self.client.get(reverse('pc_status'), {'lab': self.lab.pk}).content.decode(), 'PC 01')

    def api_row(self):
        rows = {r['pc_id']: r for r in self.client.get(reverse('pc_status_api')).json()['pcs']}
        return rows['PC 01']

    def check_now(self):
        with patch('labs.views.refresh_pc_statuses', return_value={'checked': 2, 'online': 1, 'offline': 1}):
            self.assertTrue(self.client.post(reverse('pc_status_refresh'), **AJAX).json()['ok'])

    def labels(self):
        return [r['label'] for r in self.api_row()['restrictions']]

    def assert_offline_counts(self):
        status = self.client.get(reverse('pc_status'), {'lab': self.lab.pk}).context
        self.assertEqual((status['offline_count'], status['available_count'], status['total_pcs']), (1, 1, 2))
        labs = self.client.get(reverse('lab_list')).context
        self.assertEqual(labs['offline_count'], 1)
        card = next(c for c in labs['lab_cards'] if c['lab'].pk == self.lab.pk)
        self.assertEqual(card['offline'], 1)

    # ------------------------------------------------------------------ sequence
    def test_retire_warn_replace_clear(self):
        # 0. nothing missing yet
        self.assertEqual(component_gaps(self.pc.pk), [])
        self.assertNotIn('eq-restrict', self.first_render_row())
        self.assertEqual(self.api_row()['restrictions'], [])
        self.assert_offline_counts()

        # 1. retire the required keyboard (the Inventory action)
        r = self.client.post(reverse('inventory_status_update', args=[self.keyboard.pk]),
                             {'status': 'retired', 'reason': 'Keys broken beyond repair'})
        self.keyboard.refresh_from_db()
        self.assertEqual((self.keyboard.status, self.keyboard.assigned_pc), ('retired', None))

        # 2. warning on the PC row: first render, refresh API, after "Check now"
        row = self.first_render_row()
        # Shown short ("Missing keyboard") on the flags line; full text in the tooltip.
        badge = re.search(r'<a href="([^"]+)" class="ld-ind eq-restrict js-modal-link" title="([^"]*)">'
                          r'Missing keyboard</a>', row)
        self.assertIsNotNone(badge, row)
        self.assertEqual(badge.group(1), reverse('pc_linked_equipment', args=[self.pc.pk]))
        self.assertIn('Missing required keyboard', badge.group(2))
        self.assertIn('Keyboard (KB-001)', badge.group(2))
        self.assertLess(row.index('Offline'), row.index('Missing keyboard'))            # main state first
        self.assertEqual(self.labels(), ['Missing required keyboard'])
        self.assertEqual(self.api_row()['equipment_url'], reverse('pc_linked_equipment', args=[self.pc.pk]))
        self.check_now()
        self.assertEqual(self.labels(), ['Missing required keyboard'])
        self.assertNotIn('eq-restrict', row_html(
            self.client.get(reverse('pc_status')).content.decode(), 'PC 02'))           # only PC 01

        # same restriction as the Linked equipment modal, which the badge opens
        gap_text = component_gaps(self.pc.pk)[0]['text']
        self.assertIn(gap_text, [text for _, text in blockers(self.pc.pk)])
        modal = self.client.get(badge.group(1), **AJAX)
        self.assertContains(modal, 'Why PC 01 is not in service')
        self.assertContains(modal, 'Required keyboard &quot;Keyboard (KB-001)&quot; was retired')

        # connectivity and counts untouched by the restriction
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.condition), ('offline', 'issue'))
        self.assertEqual(self.api_row()['status'], 'offline')
        self.assert_offline_counts()

        # 3. a replacement that isn't serviceable does not clear it
        broken = self.item('keyboard', 'KB-002', 'Keyboard', self.pc, condition='damaged',
                           status='under_maintenance')
        refresh_pc(self.pc.pk, self.admin)
        self.assertEqual(self.labels(), ['Missing required keyboard'])
        InventoryItem.objects.filter(pk=broken.pk).update(assigned_pc=None)

        # another restriction on the same PC: a required monitor gone Missing
        InventoryItem.objects.filter(pk=self.monitor.pk).update(status='missing')
        self.assertEqual(self.labels(), ['Required monitor missing', 'Missing required keyboard'])

        # 4. assign a working replacement keyboard -> its badge clears automatically
        self.item('keyboard', 'KB-003', 'Keyboard', self.pc)
        refresh_pc(self.pc.pk, self.admin)
        self.assertEqual(self.labels(), ['Required monitor missing'])                     # other one stays
        row = self.first_render_row()
        self.assertNotIn('Missing required keyboard', row)
        self.assertIn('Required monitor missing', row)
        self.check_now()
        self.assertEqual(self.labels(), ['Required monitor missing'])

        # 5. last restriction cleared -> no badge, PC no longer restricted
        InventoryItem.objects.filter(pk=self.monitor.pk).update(status='in_service')
        refresh_pc(self.pc.pk, self.admin)
        self.assertEqual(self.labels(), [])
        self.assertNotIn('eq-restrict', self.first_render_row())
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.condition), ('offline', ''))           # still offline
        self.assert_offline_counts()
