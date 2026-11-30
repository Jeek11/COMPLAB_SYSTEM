"""Equipment maintenance, retirement, replacement and the linked PC restriction.

PC.status (Available / Offline / In Use) is automatic and must never change
here; only the usability restriction (PC.condition) follows the records.
Run: .\\.venv312\\Scripts\\python.exe manage.py test labs.test_retirement_replacement
"""
from datetime import time

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from issues.models import Issue
from labs.asset_workflows import retire_asset, transfer_asset
from labs.inventory_pc_sync import SYNC_PREFIX
from labs.maintenance_sync import ensure_active_maintenance
from labs.maintenance_workflows import complete_maintenance, start_maintenance
from labs.models import PC, AssetMovement, InventoryItem, Lab, MaintenanceLog
from labs.pc_restrictions import blockers, missing_replacements, refresh_pc
from labs.pc_state import usable

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class _Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Repair Lab', opening_time=time(0), closing_time=time(23, 59))
        cls.lab2 = Lab.objects.create(name='Far Lab', opening_time=time(0), closing_time=time(23, 59))
        mk = User.objects.create_user
        cls.admin = mk(email='rr-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ic = mk(email='rr-ic@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab,
                    email_verified=True)
        cls.ic2 = mk(email='rr-ic2@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab2,
                     email_verified=True)

    def setUp(self):
        self.client.force_login(self.admin)
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC-001', ip_address='10.50.0.1', status='online')
        self.pc2 = PC.objects.create(lab=self.lab, pc_id='PC-002', ip_address='10.50.0.2', status='offline')
        self.unit = self.item('system_unit', 'SU-001')
        self.mon = self.item('monitor', 'MON-001')
        self.kb = self.item('keyboard', 'KB-001')
        self.mouse = self.item('mouse', 'MS-001')

    def item(self, asset_type, tag, pc='default', lab=None, **extra):
        values = dict(lab=lab or self.lab, name=f'{asset_type} {tag}', category=asset_type, asset_type=asset_type,
                      asset_tag=tag, quantity=1, condition='good', status='in_service',
                      assigned_pc=self.pc if pc == 'default' else pc)
        values.update(extra)
        return InventoryItem.objects.create(**values)

    def reload(self, *objs):
        for obj in objs:
            obj.refresh_from_db()

    def is_usable(self, pc=None):
        pc = pc or self.pc
        return usable(PC.objects.filter(pk=pc.pk)).exists()

    def set_status(self, item, status, reason='Test', user=None):
        self.client.force_login(user or self.admin)
        return self.client.post(reverse('inventory_status_update', args=[item.pk]),
                                {'status': status, 'reason': reason})

    def register(self, tag, replacement_for=None, pc=None, asset_type='monitor', condition='good', lab=None):
        self.client.force_login(self.admin)
        data = {'asset_type': asset_type, 'asset_tag': tag, 'name': f'New {asset_type}',
                'lab': str((lab or self.lab).pk), 'quantity': '1', 'condition': condition,
                'registration_token': f'token-{tag}'}
        if pc is not None:
            data['assigned_pc'] = str(pc.pk)
        if replacement_for is not None:
            data['replacement_for'] = str(replacement_for.pk)
        return self.client.post(reverse('inventory_create'), data)

    def edit_assignment(self, item, pc):
        self.client.force_login(self.admin)
        return self.client.post(reverse('inventory_update', args=[item.pk]), {
            'asset_type': item.asset_type, 'asset_tag': item.asset_tag, 'name': item.name,
            'category': item.category, 'brand': '', 'model_name': '', 'serial_number': '',
            'lab': str(item.lab_id), 'assigned_pc': str(pc.pk) if pc else '', 'custodian': '',
            'condition': item.condition, 'quantity': '1', 'date_received': '', 'notes': '',
        })


class MaintenanceRestrictionTests(_Base):
    def test_duplicate_under_maintenance_is_refused_and_creates_one_record(self):
        self.set_status(self.mon, 'under_maintenance')
        response = self.set_status(self.mon, 'under_maintenance')               # repeated submit
        self.assertEqual(MaintenanceLog.objects.filter(equipment=self.mon).count(), 1)
        log = MaintenanceLog.objects.get(equipment=self.mon)
        messages = [str(m) for m in response.wsgi_request._messages]
        self.assertTrue(any('already Under maintenance' in m for m in messages), messages)
        # the service refuses a repeat too (serialized on the locked item row)
        with self.assertRaises(ValidationError):
            ensure_active_maintenance(self.mon, self.admin, 'again')
        # ... and another scheduled record for the same item can't be started
        planned = MaintenanceLog.objects.create(equipment=self.mon, maintenance_date=timezone.localdate(),
                                                problem='Second job')
        with self.assertRaises(ValidationError):
            start_maintenance(planned, self.admin)
        planned.refresh_from_db()
        self.assertIsNone(planned.started_on)
        self.assertEqual(MaintenanceLog.objects.filter(equipment=self.mon, started_on__isnull=False).count(), 1)
        # UI: the option and the Start button are disabled
        detail = self.client.get(reverse('inventory_detail', args=[self.mon.pk]))
        self.assertContains(detail, f'Already Under maintenance (maintenance #{log.pk} in progress)')
        self.assertContains(detail, 'value="under_maintenance" selected disabled')
        logs_page = self.client.get(reverse('maintenance_logs'))
        self.assertIn(self.mon.pk, logs_page.context['busy_equipment_ids'])
        self.assertContains(logs_page, 'This equipment already has maintenance in progress')
        self.reload(self.pc)
        self.assertEqual((self.pc.condition, self.pc.status), ('maintenance', 'online'))

    def test_fixed_with_no_blockers_clears_only_the_maintenance_restriction(self):
        self.set_status(self.mon, 'under_maintenance')
        self.reload(self.pc)
        log = MaintenanceLog.objects.get(equipment=self.mon)
        self.assertEqual((self.pc.condition, self.pc.condition_maintenance, self.pc.status),
                         ('maintenance', log, 'online'))
        self.assertFalse(self.is_usable())
        _, notes = complete_maintenance(log, self.ic, timezone.localdate(), 'fixed', 'Cable', 'good')
        self.reload(self.pc, self.mon)
        self.assertEqual((self.pc.condition, self.pc.status), ('', 'online'))
        self.assertEqual((self.mon.status, self.mon.condition), ('in_service', 'good'))
        self.assertTrue(self.is_usable())
        self.assertTrue(any('can be used again' in n for n in notes), notes)
        self.assertTrue(ActivityLog.objects.filter(action='pc_return', pc=self.pc).exists())

    def test_fixed_with_remaining_blockers_keeps_pc_restricted_until_all_are_done(self):
        # multiple active maintenance records on the same PC (different items)
        self.set_status(self.mon, 'under_maintenance')
        self.set_status(self.kb, 'under_maintenance')
        mon_log = MaintenanceLog.objects.get(equipment=self.mon)
        kb_log = MaintenanceLog.objects.get(equipment=self.kb)
        _, notes = complete_maintenance(mon_log, self.ic, timezone.localdate(), 'fixed', 'Done', 'good')
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, 'maintenance')
        self.assertTrue(self.pc.condition_reason.startswith(SYNC_PREFIX))
        self.assertIn(f'#{kb_log.pk}', self.pc.condition_reason)
        self.assertTrue(any('stays restricted' in n for n in notes), notes)
        self.assertFalse(self.is_usable())
        complete_maintenance(kb_log, self.ic, timezone.localdate(), 'fixed', 'Done', 'good')
        self.reload(self.pc)
        self.assertEqual((self.pc.condition, self.pc.status), ('', 'online'))

    def test_open_equipment_issue_blocks_release_but_is_never_auto_resolved(self):
        # Whether an issue on a required component keeps the PC out of use is
        # the reviewer's "Block this PC?" decision (blocks_pc_use), not automatic.
        Issue.objects.create(lab=self.lab, asset=self.kb, title='Loose keycap', status='open')   # not blocking
        issue = Issue.objects.create(lab=self.lab, asset=self.kb, title='Sticky keys', status='open',
                                     blocks_pc_use=True)
        self.set_status(self.mon, 'under_maintenance')
        log = MaintenanceLog.objects.get(equipment=self.mon)
        complete_maintenance(log, self.ic, timezone.localdate(), 'fixed', 'Done', 'good')
        self.reload(self.pc, issue)
        self.assertEqual((self.pc.condition, issue.status), ('issue', 'open'))
        self.assertIn('Sticky keys', self.pc.condition_reason)

    def test_restriction_owned_by_a_blocking_issue_is_never_overwritten(self):
        self.client.force_login(self.ic)
        self.client.post(reverse('issue_create'), {
            'lab': self.lab.pk, 'pc': self.pc.pk, 'title': 'Burnt smell', 'description': 'Smoke',
            'issue_type': 'hardware', 'priority': 'high', 'status': 'open', 'blocks_pc_use': 'yes',
            'assigned_technician': self.ic.pk}, **MODAL)
        issue = Issue.objects.get(title='Burnt smell')
        self.reload(self.pc)
        self.assertEqual((self.pc.condition, self.pc.condition_issue), ('issue', issue))
        self.set_status(self.mon, 'under_maintenance')
        log = MaintenanceLog.objects.get(equipment=self.mon)
        complete_maintenance(log, self.ic, timezone.localdate(), 'fixed', 'Done', 'good')
        self.reload(self.pc, issue)
        self.assertEqual((self.pc.condition, self.pc.condition_issue, issue.status), ('issue', issue, 'open'))

    def test_not_fixed_keeps_equipment_unavailable_and_follow_up_repair_releases_pc(self):
        self.set_status(self.mon, 'under_maintenance')
        first = MaintenanceLog.objects.get(equipment=self.mon)
        complete_maintenance(first, self.ic, timezone.localdate(), 'not_fixed', 'Panel dead')
        self.reload(self.pc, self.mon)
        self.assertEqual((self.mon.status, self.mon.condition), ('under_maintenance', 'damaged'))
        self.assertEqual((self.pc.condition, self.pc.status), ('maintenance', 'online'))
        self.assertFalse(self.is_usable())
        # supported follow-up: Under maintenance again starts a new record
        self.set_status(self.mon, 'under_maintenance', reason='Second attempt')
        follow_up = MaintenanceLog.objects.get(equipment=self.mon, completed=False)
        self.assertNotEqual(follow_up.pk, first.pk)
        complete_maintenance(follow_up, self.ic, timezone.localdate(), 'fixed', 'New panel', 'fair')
        self.reload(self.pc, self.mon, first)
        self.assertEqual((self.mon.status, self.mon.condition), ('in_service', 'fair'))
        self.assertEqual((self.pc.condition, self.pc.status), ('', 'online'))
        self.assertEqual((first.completed, first.outcome), (True, 'not_fixed'))   # history kept
        self.assertEqual(MaintenanceLog.objects.filter(equipment=self.mon).count(), 2)

    def test_optional_equipment_never_restricts_the_whole_pc(self):
        ups = self.item('ups', 'UPS-001')
        self.set_status(ups, 'under_maintenance')
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, '')
        self.assertIsNone(MaintenanceLog.objects.get(equipment=ups).pc_id)
        self.set_status(ups, 'retired')
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, '')
        self.assertTrue(self.is_usable())

    def test_incharge_of_another_lab_cannot_maintain_or_retire(self):
        self.client.force_login(self.ic2)
        for status in ('under_maintenance', 'retired'):
            response = self.client.post(reverse('inventory_status_update', args=[self.mon.pk]), {'status': status})
            self.assertEqual(response.status_code, 404)
        log = MaintenanceLog.objects.create(equipment=self.mon, maintenance_date=timezone.localdate(), problem='x')
        with self.assertRaises(ValidationError):
            start_maintenance(log, self.ic2)
        with self.assertRaises(ValidationError):
            retire_asset(self.mon, self.ic2, 'not mine')
        self.reload(self.mon, self.pc)
        self.assertEqual((self.mon.status, self.pc.condition), ('in_service', ''))


class RetirementReplacementTests(_Base):
    def retire_monitor(self):
        response = self.set_status(self.mon, 'retired', reason='Cracked panel')
        self.reload(self.mon, self.pc)
        return response

    def test_retired_required_component_restricts_pc_and_keeps_history(self):
        self.retire_monitor()
        self.assertEqual(self.mon.status, 'retired')
        self.assertIsNone(self.mon.assigned_pc_id)
        self.assertEqual((self.mon.retired_by, self.mon.retirement_reason), (self.admin, 'Cracked panel'))
        move = self.mon.movements.get()
        self.assertEqual((move.from_pc, move.to_pc, move.resulting_status), (self.pc, None, 'retired'))
        self.assertEqual(self.pc.condition, 'issue')
        self.assertIn('MON-001', self.pc.condition_reason)
        self.assertEqual(self.pc.status, 'online')                       # never forced Offline
        self.assertFalse(self.is_usable())
        self.assertEqual([i.pk for i in missing_replacements(self.pc.pk)], [self.mon.pk])
        detail = self.client.get(reverse('inventory_detail', args=[self.mon.pk]))
        self.assertEqual(detail.context['retired_previous_pc'], self.pc)
        # retiring again is a no-op, not a second history row
        retire_asset(self.mon, self.admin, 'again')
        self.assertEqual(self.mon.movements.count(), 1)

    def test_retired_equipment_cannot_be_reused_or_set_back_to_available(self):
        self.retire_monitor()
        self.assertEqual(self.set_status(self.mon, 'in_service').status_code, 403)
        self.assertEqual(self.client.get(reverse('inventory_update', args=[self.mon.pk])).status_code, 403)
        with self.assertRaises(ValidationError):
            transfer_asset(self.mon, self.admin, self.lab, self.pc, timezone.localdate(), 'Reuse')
        with self.assertRaises(ValidationError):
            ensure_active_maintenance(self.mon, self.admin)
        self.reload(self.mon, self.pc)
        self.assertEqual((self.mon.status, self.mon.assigned_pc_id, self.pc.condition), ('retired', None, 'issue'))

    def test_no_replacement_keeps_pc_restricted_across_other_events(self):
        self.retire_monitor()
        # an unrelated repair finishing must not lift the retirement restriction
        self.set_status(self.kb, 'under_maintenance')
        complete_maintenance(MaintenanceLog.objects.get(equipment=self.kb), self.ic, timezone.localdate(),
                             'fixed', 'Cleaned', 'good')
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, 'issue')
        self.assertIn('MON-001', self.pc.condition_reason)
        refresh_pc(self.pc.pk, self.admin)
        self.reload(self.pc)
        self.assertFalse(self.is_usable())

    def test_replacement_registered_but_not_assigned_keeps_pc_restricted(self):
        self.retire_monitor()
        response = self.register('MON-002', replacement_for=self.mon)
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None)
                         and response.context['form'].errors)
        new = InventoryItem.objects.get(asset_tag='MON-002')
        self.assertIsNone(new.assigned_pc_id)
        self.assertTrue(self.mon.movements.filter(kind='replaced', related_asset=new).exists())
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, 'issue')
        self.assertFalse(self.is_usable())
        # assigning it later (Edit) clears the retirement restriction
        self.edit_assignment(new, self.pc)
        self.reload(self.pc, new)
        self.assertEqual(new.assigned_pc, self.pc)
        self.assertEqual((self.pc.condition, self.pc.status), ('', 'online'))

    def test_correct_replacement_assigned_to_original_pc_clears_restriction(self):
        self.retire_monitor()
        response = self.register('MON-002', replacement_for=self.mon, pc=self.pc)
        self.assertEqual(response.status_code, 302)
        new = InventoryItem.objects.get(asset_tag='MON-002')
        self.reload(self.pc, self.mon)
        self.assertEqual((self.pc.condition, self.pc.status), ('', 'online'))
        self.assertTrue(self.is_usable())
        # both records and the replacement history are kept
        self.assertEqual((self.mon.status, new.status, new.assigned_pc), ('retired', 'in_service', self.pc))
        self.assertTrue(AssetMovement.objects.filter(asset=self.mon, kind='replaced', related_asset=new).exists())
        self.assertTrue(AssetMovement.objects.filter(asset=new, kind='replacement', related_asset=self.mon).exists())
        self.assertTrue(self.mon.movements.filter(from_pc=self.pc, resulting_status='retired').exists())
        # a second replacement for the same retired item is refused
        again = self.register('MON-003', replacement_for=self.mon, pc=self.pc2)
        self.assertEqual(again.status_code, 200)
        self.assertFalse(InventoryItem.objects.filter(asset_tag='MON-003').exists())

    def test_wrong_type_lab_or_workstation_is_rejected(self):
        self.retire_monitor()
        for tag, kwargs in (('KB-NEW', {'asset_type': 'keyboard', 'pc': None}),
                            ('MON-FAR', {'lab': self.lab2}),
                            ('MON-ELSEWHERE', {'pc': self.pc2})):
            response = self.register(tag, replacement_for=self.mon, **kwargs)
            self.assertEqual(response.status_code, 200, tag)
            self.assertTrue(response.context['form'].errors, tag)
            self.assertFalse(InventoryItem.objects.filter(asset_tag=tag).exists(), tag)
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, 'issue')

    def test_defective_or_unavailable_replacement_does_not_clear(self):
        self.retire_monitor()
        damaged = self.register('MON-BAD', replacement_for=self.mon, pc=self.pc, condition='damaged')
        self.assertEqual(damaged.status_code, 200)
        self.assertFalse(InventoryItem.objects.filter(asset_tag='MON-BAD').exists())
        self.register('MON-002', replacement_for=self.mon, pc=self.pc)
        new = InventoryItem.objects.get(asset_tag='MON-002')
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, '')
        # replacement goes under maintenance -> restricted again
        self.set_status(new, 'under_maintenance')
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, 'maintenance')
        complete_maintenance(MaintenanceLog.objects.get(equipment=new), self.ic, timezone.localdate(),
                             'fixed', 'Fixed', 'good')
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, '')
        # replacement moved to another PC -> the original PC is missing it again
        transfer_asset(new, self.admin, self.lab, self.pc2, timezone.localdate(), 'Needed elsewhere')
        self.reload(self.pc, self.pc2)
        self.assertEqual(self.pc.condition, 'issue')
        self.assertIn('MON-001', self.pc.condition_reason)
        self.assertEqual(self.pc2.condition, '')
        # replacement retired too -> still restricted (needs its own replacement)
        transfer_asset(new, self.admin, self.lab, self.pc, timezone.localdate(), 'Back')
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, '')
        retire_asset(new, self.admin, 'Also broke')
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, 'issue')
        # one missing monitor -> one gap, naming the most recently retired one
        # (MON-001 stays in history but no longer raises its own warning)
        self.assertEqual([i.asset_tag for i in missing_replacements(self.pc.pk)], ['MON-002'])

    def test_other_unresolved_issue_remains_after_replacement(self):
        self.retire_monitor()
        self.client.force_login(self.ic)
        self.client.post(reverse('issue_create'), {
            'lab': self.lab.pk, 'pc': self.pc.pk, 'title': 'No network', 'description': 'Port dead',
            'issue_type': 'network', 'priority': 'high', 'status': 'open', 'blocks_pc_use': 'yes',
            'assigned_technician': self.ic.pk}, **MODAL)
        issue = Issue.objects.get(title='No network')
        self.register('MON-002', replacement_for=self.mon, pc=self.pc)
        self.reload(self.pc, issue)
        self.assertEqual((self.pc.condition, issue.status), ('issue', 'open'))   # not auto-resolved
        self.assertFalse(self.is_usable())
        self.assertNotIn('MON-001', ' '.join(text for _, text in blockers(self.pc.pk)))
        self.client.force_login(self.ic)
        self.client.post(reverse('issue_resolve', args=[issue.pk]), {'resolution_notes': 'New cable fitted.'})
        self.reload(self.pc, issue)
        self.assertEqual(issue.status, 'resolved')
        self.assertEqual((self.pc.condition, self.pc.status), ('', 'online'))

    def test_replaced_maintenance_outcome_waits_for_replacement(self):
        self.set_status(self.mon, 'under_maintenance')
        log = MaintenanceLog.objects.get(equipment=self.mon)
        _, notes = complete_maintenance(log, self.ic, timezone.localdate(), 'replaced', 'Beyond repair')
        self.reload(self.pc, self.mon)
        self.assertEqual((self.mon.status, self.mon.assigned_pc_id), ('retired', None))
        self.assertEqual((self.pc.condition, self.pc.status), ('issue', 'online'))
        self.assertTrue(any('stays restricted' in n for n in notes), notes)
        self.assertFalse(Issue.objects.filter(asset=self.mon).exists())
        self.register('MON-002', replacement_for=self.mon, pc=self.pc)
        self.reload(self.pc)
        self.assertEqual((self.pc.condition, self.pc.status), ('', 'online'))

    def test_delete_of_retired_component_waiting_for_replacement_is_refused(self):
        self.retire_monitor()
        self.client.post(reverse('inventory_delete', args=[self.mon.pk]))
        self.client.post(reverse('inventory_bulk_delete'), {'selected_ids': [self.mon.pk]})
        self.assertTrue(InventoryItem.objects.filter(pk=self.mon.pk).exists())
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, 'issue')
        # once replaced, the old record may be removed as before
        self.register('MON-002', replacement_for=self.mon, pc=self.pc)
        self.client.post(reverse('inventory_delete', args=[self.mon.pk]))
        self.assertFalse(InventoryItem.objects.filter(pk=self.mon.pk).exists())
        self.reload(self.pc)
        self.assertEqual(self.pc.condition, '')

    def test_legacy_retired_item_without_history_is_not_tied_to_any_pc(self):
        InventoryItem.objects.filter(pk=self.mon.pk).update(status='retired', assigned_pc=None)
        refresh_pc(self.pc.pk, self.admin)
        self.reload(self.pc)
        self.assertEqual(missing_replacements(self.pc.pk), [])
        self.assertEqual(self.pc.condition, '')         # nothing fabricated
        # stored before it was moved to storage, retired later: not tied either
        stored = self.item('mouse', 'MS-OLD', pc=None)
        AssetMovement.objects.create(asset=stored, kind='transfer', moved_on=timezone.localdate(),
                                     from_lab=self.lab, from_pc=self.pc2, to_lab=self.lab, to_pc=None,
                                     reason='Storage', resulting_status='in_service')
        retire_asset(stored, self.admin, 'Old')
        self.reload(self.pc2)
        self.assertEqual(self.pc2.condition, '')

    def test_stale_inventory_restriction_is_cleared_when_nothing_blocks(self):
        PC.objects.filter(pk=self.pc2.pk).update(
            condition='issue', condition_reason=SYNC_PREFIX + 'Equipment "Monitor (MON-X)" is Retired.')
        refresh_pc(self.pc2.pk, self.admin)
        self.reload(self.pc2)
        self.assertEqual((self.pc2.condition, self.pc2.status), ('', 'offline'))

    def test_incharge_can_retire_own_lab_equipment_but_only_admin_registers(self):
        self.set_status(self.kb, 'retired', user=self.ic)
        self.reload(self.kb, self.pc)
        self.assertEqual((self.kb.status, self.pc.condition), ('retired', 'issue'))
        self.client.force_login(self.ic)
        response = self.client.post(reverse('inventory_create'), {
            'asset_type': 'keyboard', 'asset_tag': 'KB-IC', 'name': 'kb', 'lab': str(self.lab.pk),
            'quantity': '1', 'condition': 'good', 'replacement_for': str(self.kb.pk),
            'assigned_pc': str(self.pc.pk)})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(InventoryItem.objects.filter(asset_tag='KB-IC').exists())
