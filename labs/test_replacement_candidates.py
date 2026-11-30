"""Add Equipment -> "Replacement For": only retired assets of the selected
laboratory and equipment type with no recorded replacement (the saved
'replaced' link) are offered; refreshed on demand; a replacement saved by
someone else while the form is open is explained without losing entries; the
retired record stays in Retired Equipment with its replacement history."""
import re
from datetime import time

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from labs.models import AssetMovement, InventoryItem, Lab, PC
from labs.replacement_registration import (NO_CANDIDATES_MESSAGE, ReplacementRegistrationForm,
                                           awaiting_replacement)

User = get_user_model()


class ReplacementCandidateTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Lab A', opening_time=time(7), closing_time=time(20))
        self.lab_b = Lab.objects.create(name='Lab B', opening_time=time(7), closing_time=time(20))
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC-1')
        self.admin = User.objects.create_user(email='rc-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.admin2 = User.objects.create_user(email='rc-admin2@x.test', password='pw-12345678', role='admin',
                                               email_verified=True)

        def retired(asset_type, tag, lab, pc=None):
            item = InventoryItem.objects.create(asset_type=asset_type, asset_tag=tag, name=tag, category=tag,
                                                quantity=1, condition='damaged', status='retired', lab=lab,
                                                retired_at=timezone.now())
            if pc is not None:   # recorded retirement off its workstation
                AssetMovement.objects.create(asset=item, kind='transfer', moved_on=timezone.localdate(),
                                             from_lab=lab, from_pc=pc, to_lab=lab, to_pc=None,
                                             resulting_status='retired', reason='Retired', actor=self.admin)
            return item
        self.kb_old = retired('keyboard', 'KB-OLD', self.lab, self.pc)
        self.mon_old = retired('monitor', 'MON-OLD', self.lab)
        self.kb_other_lab = retired('keyboard', 'KB-B', self.lab_b)
        self.client.force_login(self.admin)

    # ------------------------------------------------------------------ helpers
    def candidates(self, lab=None, asset_type='keyboard'):
        r = self.client.get(reverse('inventory_replacement_candidates'),
                            {'lab': (lab or self.lab).pk, 'asset_type': asset_type})
        return r.json()

    def payload(self, tag, replacement_for=None, **more):
        data = {'asset_type': 'keyboard', 'asset_tag': tag, 'name': f'Keyboard {tag}', 'lab': str(self.lab.pk),
                'assigned_pc': str(self.pc.pk), 'quantity': '1', 'condition': 'good', 'registration_token': tag,
                'replacement_for': str(replacement_for.pk) if replacement_for else ''}
        data.update(more)
        return data

    def option_values(self, html):
        select = re.search(r'<select name="replacement_for"[^>]*>(.*?)</select>', html, re.S).group(1)
        return re.findall(r'<option value="([^"]*)"', select), select

    # ------------------------------------------------------------------ eligibility
    def test_only_same_lab_and_type_without_replacement(self):
        self.assertEqual([i.pk for i in awaiting_replacement(self.lab.pk, 'keyboard')], [self.kb_old.pk])
        data = self.candidates()
        self.assertTrue(data['ready'])
        self.assertEqual([o['id'] for o in data['options']], [self.kb_old.pk])
        self.assertEqual([o['id'] for o in self.candidates(asset_type='monitor')['options']], [self.mon_old.pk])
        self.assertEqual([o['id'] for o in self.candidates(lab=self.lab_b)['options']], [self.kb_other_lab.pk])
        # nothing until both a laboratory and a type are chosen
        r = self.client.get(reverse('inventory_replacement_candidates'), {'lab': self.lab.pk})
        self.assertEqual((r.json()['ready'], r.json()['options']), (False, []))

    def test_form_renders_only_the_qualifying_choices(self):
        form = ReplacementRegistrationForm(initial={'lab': self.lab.pk, 'asset_type': 'keyboard'})
        values = [str(v) for v, _ in form.fields['replacement_for'].widget.choices]
        self.assertEqual(values, ['', str(self.kb_old.pk)])
        self.assertFalse(form.no_replacement_candidates)
        page = self.client.get(reverse('inventory_create'), {'lab': self.lab.pk}).content.decode()
        self.assertIn(reverse('inventory_replacement_candidates'), page)   # refreshed by the page script
        self.assertIn('No retired equipment is awaiting replacement.', page)
        self.assertNotIn(f'value="{self.kb_other_lab.pk}"', self.option_values(page)[1])

    # ------------------------------------------------------------------ full sequence
    def test_listed_before_replacement_gone_after_and_history_kept(self):
        self.assertEqual([o['id'] for o in self.candidates()['options']], [self.kb_old.pk])
        r = self.client.post(reverse('inventory_create'), self.payload('KB-NEW', replacement_for=self.kb_old))
        self.assertEqual(r.status_code, 302)
        new = InventoryItem.objects.get(asset_tag='KB-NEW')
        self.assertTrue(self.kb_old.movements.filter(kind='replaced', related_asset=new).exists())
        self.assertTrue(new.movements.filter(kind='replacement', related_asset=self.kb_old).exists())

        # gone from the dropdown afterwards
        data = self.candidates()
        self.assertEqual((data['options'], data['empty_message']), ([], NO_CANDIDATES_MESSAGE))
        form = ReplacementRegistrationForm(initial={'lab': self.lab.pk, 'asset_type': 'keyboard'})
        self.assertTrue(form.no_replacement_candidates)
        self.assertEqual([v for v, _ in form.fields['replacement_for'].widget.choices], [''])

        # still in Retired Equipment, with its replacement history
        self.kb_old.refresh_from_db()
        self.assertEqual((self.kb_old.status, self.kb_old.assigned_pc_id), ('retired', None))
        retired = self.client.get(reverse('inventory_retired'))
        self.assertIn(self.kb_old, list(retired.context['items']))
        self.assertContains(retired, 'Replaced by KB-NEW')
        self.assertContains(retired, 'Awaiting replacement')              # MON-OLD still waits
        detail = self.client.get(reverse('inventory_detail', args=[self.kb_old.pk]))
        self.assertContains(detail, 'Transfers and replacements')
        self.assertContains(detail, 'KB-NEW')

    def test_regular_item_still_added_when_nothing_qualifies(self):
        InventoryItem.objects.filter(pk=self.kb_old.pk).update(status='disposed')
        self.assertEqual(self.candidates()['options'], [])
        r = self.client.post(reverse('inventory_create'), self.payload('KB-PLAIN'))
        self.assertEqual(r.status_code, 302)
        self.assertFalse(InventoryItem.objects.get(asset_tag='KB-PLAIN').movements.filter(kind='replacement').exists())

    # ------------------------------------------------------------------ concurrency
    def test_replaced_while_form_open_is_explained_and_entries_kept(self):
        # This admin opens the form: KB-OLD is offered.
        page = self.client.get(reverse('inventory_create'), {'lab': self.lab.pk}).content.decode()
        # Meanwhile another admin registers its replacement.
        other = self.client_class()
        other.force_login(self.admin2)
        self.assertEqual(other.post(reverse('inventory_create'),
                                    self.payload('KB-FIRST', replacement_for=self.kb_old)).status_code, 302)
        # This admin now submits the same choice.
        r = self.client.post(reverse('inventory_create'), self.payload(
            'KB-SECOND', replacement_for=self.kb_old, serial_number='SN-778', brand='Logi', model_name='K120'))
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('KB-OLD was already replaced by KB-FIRST', html)
        values, select = self.option_values(html)
        self.assertEqual(values, [''])                                    # refreshed choices
        self.assertNotIn('selected', select)                              # "Not replacing" shown
        for kept in ('KB-SECOND', 'SN-778', 'Logi', 'K120'):
            self.assertIn(kept, html)                                     # other entries preserved
        self.assertFalse(InventoryItem.objects.filter(asset_tag='KB-SECOND').exists())
        self.assertEqual(self.kb_old.movements.filter(kind='replaced').count(), 1)
        # submitting again without a replacement simply adds the item (unassigned:
        # KB-FIRST now holds PC-1's keyboard slot)
        r = self.client.post(reverse('inventory_create'), self.payload('KB-SECOND', registration_token='KB-SECOND-2',
                                                                       assigned_pc=''))
        self.assertEqual(r.status_code, 302)

    def test_save_time_lock_check_reports_on_the_field(self):
        from django.core.exceptions import ValidationError
        from labs.replacement_registration import record_replacement_registration
        first = InventoryItem.objects.create(asset_type='keyboard', asset_tag='KB-X1', name='K', category='K',
                                             quantity=1, condition='good', status='in_service', lab=self.lab)
        second = InventoryItem.objects.create(asset_type='keyboard', asset_tag='KB-X2', name='K', category='K',
                                              quantity=1, condition='good', status='in_service', lab=self.lab)
        record_replacement_registration(first, self.kb_old, self.admin)
        with self.assertRaises(ValidationError) as caught:
            record_replacement_registration(second, self.kb_old, self.admin)
        self.assertIn('replacement_for', caught.exception.message_dict)
        self.assertIn('already replaced by KB-X1', caught.exception.message_dict['replacement_for'][0])

    def test_endpoint_admin_only(self):
        incharge = User.objects.create_user(email='rc-ic@x.test', password='pw-12345678', role='incharge',
                                            assigned_lab=self.lab, email_verified=True)
        self.client.force_login(incharge)
        r = self.client.get(reverse('inventory_replacement_candidates'), {'lab': self.lab.pk, 'asset_type': 'keyboard'})
        self.assertEqual(r.status_code, 403)
