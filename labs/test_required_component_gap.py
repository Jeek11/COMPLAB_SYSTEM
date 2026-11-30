"""One "Missing required <type>" restriction per missing TYPE.

Regression for PC 01 showing "Missing required keyboard" twice: the original
keyboard and its recorded replacement were both retired from the PC, and
labs.pc_restrictions.missing_replacements() reported every retired item
instead of the missing type. Full sequence through the real Inventory views:
retire the original -> assign its replacement -> retire that replacement ->
assign another serviceable keyboard, checking the restriction (blockers()),
the PC Power Status badge and the Linked equipment modal at each step."""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from labs.models import PC, AssetMovement, InventoryItem, Lab
from labs.pc_restrictions import blockers, component_gaps, missing_replacements

User = get_user_model()
AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   CLOUD_SYNC_ROLE='edge')
class RequiredComponentGapTests(TestCase):
    # Example assets from the reported case; nothing below depends on these values.
    ORIGINAL_TAG = 'MON-001'
    FIRST_REPLACEMENT_TAG = 'keyboard 001'
    SECOND_REPLACEMENT_TAG = 'KB-777'

    def setUp(self):
        self.admin = User.objects.create_user(email='gap-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.lab = Lab.objects.create(name='Gap Lab')
        self.pc = PC.objects.create(lab=self.lab, pc_id='WS-A', ip_address='192.0.2.71', status='offline')
        self.other_pc = PC.objects.create(lab=self.lab, pc_id='WS-B', ip_address='192.0.2.72', status='online')
        self.original = InventoryItem.objects.create(
            asset_type='keyboard', asset_tag=self.ORIGINAL_TAG, name='Apple', category='Keyboard', quantity=1,
            condition='good', lab=self.lab, assigned_pc=self.pc)
        self.monitor = InventoryItem.objects.create(
            asset_type='monitor', asset_tag='MON-A', name='Monitor A', category='Monitor', quantity=1,
            condition='good', lab=self.lab, assigned_pc=self.pc)
        self.linked = reverse('pc_linked_equipment', args=[self.pc.pk])
        self.client.force_login(self.admin)

    # ------------------------------------------------------------------ helpers
    def retire(self, item):
        r = self.client.post(reverse('inventory_status_update', args=[item.pk]),
                             {'status': 'retired', 'reason': 'Broken', 'next': 'detail'}, **AJAX)
        self.assertTrue(r.json()['success'])
        item.refresh_from_db()
        self.assertEqual((item.status, item.assigned_pc_id), ('retired', None))

    def register_keyboard(self, tag, pc=None, replacement_for=None):
        data = {'asset_type': 'keyboard', 'asset_tag': tag, 'name': 'Keyboard', 'lab': str(self.lab.pk),
                'assigned_pc': str(pc.pk) if pc else '', 'quantity': '1', 'condition': 'good',
                'registration_token': f'reg-{tag}',
                'replacement_for': str(replacement_for.pk) if replacement_for else ''}
        r = self.client.post(reverse('inventory_create'), data, **AJAX)
        self.assertTrue(r.json()['success'], r.content[:400])
        return InventoryItem.objects.get(asset_tag=tag)

    def badges(self, pc=None):
        rows = {r['pc_id']: r for r in self.client.get(reverse('pc_status_api')).json()['pcs']}
        return [b['label'] for b in rows[(pc or self.pc).pc_id]['restrictions']]

    def modal_reasons(self):
        r = self.client.get(self.linked, **AJAX)
        self.assertEqual(r.status_code, 200)
        return r.context['restrictions'], r.content.decode()

    def keyboard_reasons(self):
        return [text for _, text in blockers(self.pc.pk) if 'keyboard' in text.lower()]

    def assert_connectivity_unchanged(self):
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'offline')
        self.assertEqual(self.client.get(reverse('pc_status')).context['offline_count'], 1)

    def assert_one_keyboard_gap_naming(self, item):
        gaps = [g for g in component_gaps(self.pc.pk) if g['item'].asset_type == 'keyboard']
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]['item'], item)
        self.assertEqual(len(self.keyboard_reasons()), 1)                          # the restriction
        self.assertIn(f'({item.asset_tag})', self.keyboard_reasons()[0])
        self.assertEqual(self.badges().count('Missing required keyboard'), 1)    # PC list badge
        reasons, html = self.modal_reasons()                                        # modal
        keyboard_lines = [t for t in reasons if 'keyboard' in t.lower()]
        self.assertEqual(len(keyboard_lines), 1)
        self.assertIn(item.asset_tag, keyboard_lines[0])
        self.assertEqual(html.count('Required keyboard'), 1)

    def assert_no_keyboard_gap(self):
        self.assertEqual(self.keyboard_reasons(), [])
        self.assertNotIn('Missing required keyboard', self.badges())
        reasons, html = self.modal_reasons()
        self.assertFalse([t for t in reasons if 'keyboard' in t.lower()])
        self.assertNotIn('Required keyboard', html)

    # ------------------------------------------------------------------ the sequence
    def test_retire_replace_retire_replace(self):
        self.assert_no_keyboard_gap()

        # 1. retire the original keyboard -> one gap naming it
        self.retire(self.original)
        self.assert_one_keyboard_gap_naming(self.original)
        self.assert_connectivity_unchanged()

        # an unassigned keyboard or one on another PC does not satisfy this PC
        self.register_keyboard('KB-SPARE')
        self.register_keyboard('KB-OTHER-PC', pc=self.other_pc)
        self.assert_one_keyboard_gap_naming(self.original)
        self.assertEqual(self.badges(self.other_pc), [])

        # 2. assign its replacement (recorded with Replacement For) -> cleared;
        #    the original stays in history and adds no warning
        first = self.register_keyboard(self.FIRST_REPLACEMENT_TAG, pc=self.pc, replacement_for=self.original)
        self.assertTrue(AssetMovement.objects.filter(asset=self.original, kind='replaced', related_asset=first).exists())
        self.assert_no_keyboard_gap()
        self.assertEqual(missing_replacements(self.pc.pk), [])

        # 3. retire that replacement -> exactly ONE gap, naming the replacement
        self.retire(first)
        self.assert_one_keyboard_gap_naming(first)
        self.assertNotIn(self.ORIGINAL_TAG, ' '.join(self.keyboard_reasons()))
        self.assert_connectivity_unchanged()

        # a missing required monitor is its own, separate warning
        InventoryItem.objects.filter(pk=self.monitor.pk).update(status='missing')
        self.assertEqual(sorted(self.badges()), ['Missing required keyboard', 'Required monitor missing'])
        self.assert_one_keyboard_gap_naming(first)

        # 4. assign another serviceable keyboard -> keyboard warning cleared, monitor kept
        self.register_keyboard(self.SECOND_REPLACEMENT_TAG, pc=self.pc)
        self.assert_no_keyboard_gap()
        self.assertEqual(self.badges(), ['Required monitor missing'])
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.condition, 'issue')                                 # still restricted (monitor)
        self.assert_connectivity_unchanged()

        # full history kept: both retired keyboards, the replacement link and the retirements
        self.original.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual((self.original.status, first.status), ('retired', 'retired'))
        self.assertTrue(AssetMovement.objects.filter(asset=first, kind='replacement', related_asset=self.original).exists())
        for item in (self.original, first):
            self.assertTrue(AssetMovement.objects.filter(asset=item, from_pc=self.pc, to_pc=None,
                                                         resulting_status='retired').exists(), item)
        retired = list(self.client.get(reverse('inventory_retired')).context['items'])
        self.assertIn(self.original, retired)
        self.assertIn(first, retired)

    def test_works_for_any_required_type(self):
        """Same rule for a monitor: two retired monitors from one PC -> one gap."""
        self.retire(self.monitor)
        new = InventoryItem.objects.create(asset_type='monitor', asset_tag='MON-B', name='Monitor B',
                                           category='Monitor', quantity=1, condition='good', lab=self.lab,
                                           assigned_pc=self.pc)
        self.assertEqual(missing_replacements(self.pc.pk), [])
        self.retire(new)
        gaps = missing_replacements(self.pc.pk)
        self.assertEqual(gaps, [new])
        self.assertEqual(self.badges().count('Missing required monitor'), 1)
