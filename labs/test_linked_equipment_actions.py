"""PC Power Status -> Linked equipment -> row Actions (Report Issue, Start /
View Maintenance, Retire Equipment) reuse the Inventory forms, views and save
logic; after Save they return to the same PC's Linked equipment, and Inventory
and PC Power Status show the same record. Also checks the Inventory entry
point is unchanged."""
import re

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escapejs

from issues.models import Issue
from labs.models import PC, InventoryItem, Lab, MaintenanceLog

User = get_user_model()
AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   CLOUD_SYNC_ROLE='edge')
class LinkedEquipmentActionTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Lab 01')
        self.lab2 = Lab.objects.create(name='Lab 02')
        self.admin = User.objects.create_user(email='la-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.incharge = User.objects.create_user(email='la-ic@x.test', password='pw-12345678', role='incharge',
                                                 assigned_lab=self.lab, email_verified=True,
                                                 first_name='Ina', last_name='Charge')
        self.other_ic = User.objects.create_user(email='la-ic2@x.test', password='pw-12345678', role='incharge',
                                                 assigned_lab=self.lab2, email_verified=True)
        self.instructor = User.objects.create_user(email='la-in@x.test', password='pw-12345678',
                                                   role='instructor', email_verified=True)
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC 01', ip_address='192.0.2.61', status='offline')
        self.pc2 = PC.objects.create(lab=self.lab, pc_id='PC 02', ip_address='192.0.2.62', status='online')

        def item(asset_type, tag, name, pc):
            return InventoryItem.objects.create(asset_type=asset_type, asset_tag=tag, name=name, category=name,
                                                quantity=1, condition='good', lab=self.lab, assigned_pc=pc)
        self.keyboard = item('keyboard', 'KB-001', 'Keyboard 001', self.pc)
        self.mouse = item('mouse', 'MS-001', 'Mouse 001', self.pc)
        self.kb2 = item('keyboard', 'KB-002', 'Keyboard 002', self.pc2)
        self.linked = reverse('pc_linked_equipment', args=[self.pc.pk])
        self.client.force_login(self.admin)

    # ------------------------------------------------------------------ helpers
    def linked_page(self):
        r = self.client.get(self.linked, **AJAX)
        self.assertEqual(r.status_code, 200)
        return r

    def row(self, html, tag):
        match = re.search(rf'<tr[^>]*>(?:(?!</tr>).)*{re.escape(tag)}(?:(?!</tr>).)*</tr>', html, re.S)
        self.assertIsNotNone(match, tag)
        return match.group(0)

    def issue_data(self, **over):
        data = {'lab': self.lab.pk, 'pc': self.pc.pk, 'asset': self.keyboard.pk, 'title': 'Keys stuck',
                'description': 'Several keys do not respond.', 'issue_type': 'hardware', 'priority': 'medium',
                'assigned_technician': self.incharge.pk, 'status': 'open', 'blocks_pc_use': 'yes',
                'return_to': self.linked}
        data.update(over)
        return data

    def maintenance_data(self, **over):
        data = {'equipment': self.keyboard.pk, 'problem': 'Keys sticking', 'notes': '',
                'maintenance_date': timezone.localdate().isoformat(), 'assigned_technician': '',
                'start_now': 'on', 'return_to': self.linked}
        data.update(over)
        return data

    def api(self, pc_id='PC 01'):
        return {r['pc_id']: r for r in self.client.get(reverse('pc_status_api')).json()['pcs']}[pc_id]

    def counts(self):
        return (Issue.objects.count(), MaintenanceLog.objects.count(),
                list(InventoryItem.objects.order_by('pk').values_list('status', 'assigned_pc_id')))

    # ------------------------------------------------------------------ the Actions menu
    def test_actions_menu_per_row_and_role(self):
        for user in (self.admin, self.incharge):
            self.client.force_login(user)
            row = self.row(self.linked_page().content.decode(), 'KB-001')
            self.assertIn('Actions', row)
            ret = f'return_to={self.linked}'
            self.assertIn(f'{reverse("issue_create")}?asset={self.keyboard.pk}&amp;{ret}', row)
            self.assertIn(f'{reverse("maintenance_schedule")}?equipment={self.keyboard.pk}&amp;{ret}', row)
            self.assertIn(f'{reverse("inventory_retire", args=[self.keyboard.pk])}?{ret}', row)
        for user, code in ((self.other_ic, 403), (self.instructor, 403)):
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.linked, **AJAX).status_code, code)

    # ------------------------------------------------------------------ Report Issue
    def test_report_issue_from_linked_equipment(self):
        url = f'{reverse("issue_create")}?asset={self.keyboard.pk}&return_to={self.linked}'
        page = self.client.get(url, **AJAX)
        self.assertContains(page, 'Reporting an issue for')
        self.assertContains(page, 'Keyboard 001')
        self.assertContains(page, 'KB-001')
        form = page.context['form']
        self.assertEqual((form['asset'].value(), form['pc'].value(), form['lab'].value()),
                         (self.keyboard.pk, self.pc.pk, self.lab.pk))
        self.assertContains(page, 'name="blocks_pc_use"')                  # "Blocks PC use?" kept
        self.assertContains(page, f'name="return_to" value="{self.linked}"')

        before = self.counts()
        bad = self.client.post(url, self.issue_data(blocks_pc_use=''), **AJAX)   # validation error
        self.assertEqual(bad.status_code, 200)
        self.assertContains(bad, 'Choose whether this issue blocks use of the PC.')
        self.assertEqual(self.counts(), before)                              # nothing changed yet

        ok = self.client.post(url, self.issue_data(), **AJAX)
        self.assertEqual(ok.json(), {'success': True, 'modal_url': self.linked})
        again = self.client.post(url, self.issue_data(), **AJAX)             # resubmit
        self.assertEqual(again.json()['modal_url'], self.linked)
        self.assertEqual(Issue.objects.filter(title='Keys stuck').count(), 1)  # one record
        issue = Issue.objects.get(title='Keys stuck')
        self.assertEqual((issue.pc_id, issue.asset_id, issue.blocks_pc_use), (self.pc.pk, self.keyboard.pk, True))
        self.keyboard.refresh_from_db()
        self.assertEqual(self.keyboard.status, 'has_issue')
        # back on the same PC's list: refreshed, with the confirmation
        back = self.linked_page()
        self.assertContains(back, 'Issue logged.')
        self.assertEqual(back.context['issue_item_count'], 1)
        self.assertContains(back, 'Keys stuck')
        # same record in Inventory and PC Power Status; power status untouched
        self.assertContains(self.client.get(reverse('inventory_detail', args=[self.keyboard.pk])), 'Keys stuck')
        self.assertTrue(self.api()['has_issue'])
        self.assertEqual(self.api()['status'], 'offline')

    def test_report_rejects_equipment_of_another_pc(self):
        url = f'{reverse("issue_create")}?asset={self.kb2.pk}&return_to={self.linked}'
        r = self.client.post(url, self.issue_data(asset=self.kb2.pk, title='Wrong item'), **AJAX)
        self.assertContains(r, 'is linked to PC 02, not PC 01')
        self.assertFalse(Issue.objects.filter(title='Wrong item').exists())

    # ------------------------------------------------------------------ Maintenance
    def test_start_then_view_maintenance_only_once(self):
        url = f'{reverse("maintenance_schedule")}?equipment={self.keyboard.pk}&return_to={self.linked}'
        page = self.client.get(url, **AJAX)
        self.assertContains(page, 'Maintenance for')
        self.assertContains(page, 'KB-001')
        self.assertEqual(str(page.context['form']['equipment'].value()), str(self.keyboard.pk))

        bad = self.client.post(url, self.maintenance_data(problem=''), **AJAX)   # required field missing
        self.assertEqual(bad.status_code, 200)
        self.assertEqual(MaintenanceLog.objects.count(), 0)
        self.keyboard.refresh_from_db()
        self.assertEqual(self.keyboard.status, 'in_service')

        ok = self.client.post(url, self.maintenance_data(), **AJAX)
        self.assertEqual(ok.json(), {'success': True, 'modal_url': self.linked})
        dup = self.client.post(url, self.maintenance_data(), **AJAX)            # double submit
        self.assertEqual(dup.json()['modal_url'], self.linked)
        self.assertEqual(MaintenanceLog.objects.filter(equipment=self.keyboard).count(), 1)
        log = MaintenanceLog.objects.get(equipment=self.keyboard)
        self.keyboard.refresh_from_db()
        self.assertEqual((self.keyboard.status, self.keyboard.condition), ('under_maintenance', 'good'))

        # the row now offers View Maintenance for that record, not Start
        row = self.row(self.linked_page().content.decode(), 'KB-001')
        self.assertIn(reverse('maintenance_complete', args=[log.pk]), row)
        self.assertNotIn(reverse('maintenance_schedule'), row)
        view = self.client.get(f'{reverse("maintenance_complete", args=[log.pk])}?return_to={self.linked}', **AJAX)
        self.assertEqual(view.status_code, 200)
        self.assertNotIn('<html', view.content.decode()[:200])                # modal (bare) render
        self.assertContains(view, f'name="return_to" value="{self.linked}"')

        # a second, different start is refused (one active maintenance per item)
        second = self.client.post(url, self.maintenance_data(problem='Another job'), **AJAX)
        self.assertEqual(second.status_code, 200)
        self.assertContains(second, 'already Under maintenance')
        self.assertEqual(MaintenanceLog.objects.filter(equipment=self.keyboard).count(), 1)

        # indicators and Inventory show the same maintenance
        self.assertTrue(self.api()['has_maintenance'])
        self.assertContains(self.client.get(reverse('inventory_detail', args=[self.keyboard.pk])), 'Keys sticking')

    # ------------------------------------------------------------------ Retire
    def test_retire_required_item_updates_the_right_pc(self):
        url = f'{reverse("inventory_retire", args=[self.keyboard.pk])}?return_to={self.linked}'
        page = self.client.get(url, **AJAX)
        for text in ('Keyboard 001', 'KB-001', 'Workstation affected', 'PC 01', 'Missing required keyboard',
                     "compulabConfirmSubmit(this, {title: 'Update status?'", 'name="expected_pc" value="%d"' % self.pc.pk):
            self.assertContains(page, text)

        post = {'status': 'retired', 'reason': 'Broken', 'next': 'detail', 'expected_pc': str(self.pc.pk),
                'return_to': self.linked}
        # moved meanwhile -> error, nothing changed, modal stays open
        stale = self.client.post(reverse('inventory_status_update', args=[self.keyboard.pk]),
                                 {**post, 'expected_pc': str(self.pc2.pk)}, **AJAX)
        self.assertFalse(stale.json()['success'])
        self.assertIn('no longer assigned to this workstation', stale.json()['error'])
        self.keyboard.refresh_from_db()
        self.assertEqual(self.keyboard.status, 'in_service')

        ok = self.client.post(reverse('inventory_status_update', args=[self.keyboard.pk]), post, **AJAX)
        self.assertEqual(ok.json(), {'success': True, 'modal_url': self.linked})
        back = self.linked_page()                                           # the reopened list
        self.assertContains(back, 'retired. Its record and history are kept.')
        self.assertNotContains(back, 'KB-001</div>')                       # no longer linked
        self.assertContains(back, 'Required keyboard')                     # restriction shown
        self.keyboard.refresh_from_db()
        self.assertEqual((self.keyboard.status, self.keyboard.assigned_pc_id, self.keyboard.retirement_reason),
                         ('retired', None, 'Broken'))
        again = self.client.post(reverse('inventory_status_update', args=[self.keyboard.pk]), post, **AJAX)
        self.assertFalse(again.json()['success'])
        self.assertIn('already retired', again.json()['error'])

        # PC 01 (not PC 02) shows the missing required keyboard; connectivity unchanged
        self.assertEqual([r['label'] for r in self.api('PC 01')['restrictions']], ['Missing required keyboard'])
        self.assertEqual(self.api('PC 02')['restrictions'], [])
        self.assertEqual(self.api('PC 01')['status'], 'offline')
        self.assertEqual(self.client.get(reverse('pc_status')).context['offline_count'], 1)
        self.assertIn(self.keyboard, list(self.client.get(reverse('inventory_retired')).context['items']))

    # ------------------------------------------------------------------ cancel / entry points
    def test_opening_and_cancelling_changes_nothing(self):
        before = self.counts()
        for url in (f'{reverse("issue_create")}?asset={self.keyboard.pk}&return_to={self.linked}',
                    f'{reverse("maintenance_schedule")}?equipment={self.keyboard.pk}&return_to={self.linked}',
                    f'{reverse("inventory_retire", args=[self.keyboard.pk])}?return_to={self.linked}'):
            body = self.client.get(url, **AJAX).content.decode()
            self.assertIn(f"appModalBack('{escapejs(self.linked)}')", body)                # Cancel -> back
        self.assertEqual(self.counts(), before)

    def test_inventory_entry_point_unchanged(self):
        r = self.client.post(reverse('issue_create') + f'?asset={self.mouse.pk}',
                             self.issue_data(asset=self.mouse.pk, title='Mouse dead', return_to=''), **AJAX)
        self.assertTrue(r.json()['success'])
        self.assertNotIn('modal_url', r.json())                              # closes as before
        r = self.client.post(reverse('inventory_status_update', args=[self.mouse.pk]),
                             {'status': 'retired', 'reason': 'Old', 'next': 'detail'}, **AJAX)
        self.assertEqual(r.json(), {'success': True, 'redirect': reverse('inventory_detail', args=[self.mouse.pk])})
        self.mouse.refresh_from_db()
        self.assertEqual(self.mouse.status, 'retired')

    def test_return_to_cannot_point_elsewhere(self):
        r = self.client.post(reverse('issue_create') + f'?asset={self.mouse.pk}',
                             self.issue_data(asset=self.mouse.pk, title='Tampered', return_to='/labs/inventory/'),
                             **AJAX)
        self.assertTrue(r.json()['success'])
        self.assertNotIn('modal_url', r.json())                             # ignored

    def test_other_lab_incharge_cannot_act(self):
        self.client.force_login(self.other_ic)
        self.assertEqual(self.client.get(reverse('inventory_retire', args=[self.keyboard.pk])).status_code, 404)
        self.client.post(reverse('inventory_status_update', args=[self.keyboard.pk]),
                         {'status': 'retired', 'return_to': self.linked}, **AJAX)
        self.keyboard.refresh_from_db()
        self.assertEqual(self.keyboard.status, 'in_service')
