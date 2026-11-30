"""Inventory Phase 4: automatic PC status vs the manual PC Condition.

docs/phase4_pc_condition_plan.md has the approved design and mapping."""
import importlib
from datetime import time, timedelta
from io import BytesIO
from unittest import mock

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from issues.models import Issue
from labs.models import PC, AssetMovement, InventoryItem, Lab, MaintenanceLog
from labs.pc_condition import return_to_service, set_condition
from labs.pc_state import state_counts, unusable_reason, usable
from notifications.models import Notification

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
data_migration = importlib.import_module('labs.migrations.0026_pc_condition_data')


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class PCConditionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab1 = Lab.objects.create(name='Lab 01', opening_time=time(0), closing_time=time(23, 59))
        cls.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(0), closing_time=time(23, 59))
        mk = User.objects.create_user
        cls.admin = mk(email='p4-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ic1 = mk(email='p4-ic1@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab1,
                     email_verified=True, first_name='Ian', last_name='One')
        cls.ic2 = mk(email='p4-ic2@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab2,
                     email_verified=True)
        cls.inst = mk(email='p4-inst@x.test', password='pw-12345678', role='instructor', email_verified=True)

    def setUp(self):
        self.pc = PC.objects.create(lab=self.lab1, pc_id='PC-01', ip_address='10.9.0.1', status='online')
        self.bare = PC.objects.create(lab=self.lab1, pc_id='PC-02', ip_address='10.9.0.2', status='offline')
        self.far = PC.objects.create(lab=self.lab2, pc_id='PC-99', ip_address='10.9.0.9', status='online')
        self.unit = InventoryItem.objects.create(
            lab=self.lab1, name='Dell OptiPlex', category='System Unit', asset_type='system_unit',
            asset_tag='SU-001', quantity=1, condition='good', assigned_pc=self.pc)

    # ------------------------------------------------------------ mapping
    def test_data_migration_maps_old_statuses_and_reverses(self):
        maint = PC.objects.create(lab=self.lab1, pc_id='OLD-M', status='online')
        flagged = PC.objects.create(lab=self.lab1, pc_id='OLD-I', status='online')
        PC.objects.filter(pk=maint.pk).update(status='maintenance')
        PC.objects.filter(pk=flagged.pk).update(status='issue')
        open_issue = Issue.objects.create(lab=self.lab1, pc=self.pc, title='Open', status='open')
        done = Issue.objects.create(lab=self.lab1, pc=self.pc, title='Done', status='resolved')
        roomwide = Issue.objects.create(lab=self.lab1, title='Aircon', status='open')
        data_migration.forward(django_apps, None)
        rows = {p.pc_id: (p.status, p.condition, p.condition_reason) for p in PC.objects.all()}
        self.assertEqual(rows['OLD-M'], ('offline', 'maintenance', data_migration.LEGACY_REASON))
        self.assertEqual(rows['OLD-I'], ('offline', 'issue', data_migration.LEGACY_REASON))
        self.assertEqual(rows['PC-01'], ('online', '', ''))                   # untouched
        self.assertEqual(rows['PC-02'], ('offline', '', ''))
        self.assertEqual({i.title: i.blocks_pc_use for i in Issue.objects.all()},
                         {'Open': True, 'Done': False, 'Aircon': False})
        self.assertEqual(PC.objects.count(), 5)                               # nothing deleted
        data_migration.backward(django_apps, None)
        self.assertEqual(PC.objects.get(pk=maint.pk).status, 'maintenance')
        self.assertEqual(PC.objects.get(pk=flagged.pk).status, 'issue')
        self.assertEqual(PC.objects.get(pk=maint.pk).condition, '')
        del open_issue, done, roomwide

    # ------------------------------------------------------------ automatic status never clears the condition
    def test_ping_updates_status_and_keeps_the_condition(self):
        # The automatic status follows the agent heartbeat (labs.pc_monitor);
        # a ping reply alone never makes a PC Online. Either way the manual
        # condition is never touched.
        from cloud_sync.models import AgentState
        from labs.network import refresh_pc_statuses
        PC.objects.filter(pk=self.bare.pk).update(condition='maintenance', condition_reason='Fan')
        with mock.patch('labs.network._ping_once', return_value=True), \
                mock.patch('labs.network._on_cloud', return_value=False):
            refresh_pc_statuses(PC.objects.filter(pk=self.bare.pk))
            self.bare.refresh_from_db()
            self.assertEqual((self.bare.status, self.bare.condition), ('offline', 'maintenance'))   # no agent
            AgentState.objects.create(pc=self.bare, last_heartbeat=timezone.now())
            refresh_pc_statuses(PC.objects.filter(pk=self.bare.pk))
        self.bare.refresh_from_db()
        self.assertEqual((self.bare.status, self.bare.condition), ('online', 'maintenance'))

    # ------------------------------------------------------------ usable rule
    def test_usable_rule(self):
        lab_pcs = PC.objects.filter(lab=self.lab1)
        self.assertEqual(set(usable(lab_pcs)), {self.pc, self.bare})          # offline stays usable
        Issue.objects.create(lab=self.lab1, pc=self.bare, title='Sticky key', blocks_pc_use=False)
        self.assertIn(self.bare, usable(lab_pcs))                             # non-blocking: usable
        Issue.objects.create(lab=self.lab1, pc=self.bare, title='No display', blocks_pc_use=True)
        self.assertNotIn(self.bare, usable(lab_pcs))
        self.assertIn('blocks', unusable_reason(self.bare))
        InventoryItem.objects.filter(pk=self.unit.pk).update(status='missing')
        self.assertNotIn(self.pc, usable(lab_pcs))
        self.assertIn('Missing', unusable_reason(self.pc))
        InventoryItem.objects.filter(pk=self.unit.pk).update(status='in_service')
        PC.objects.filter(pk=self.pc.pk).update(condition='maintenance')
        self.assertNotIn(self.pc, usable(lab_pcs))
        # a legacy "Has issue" (no issue record behind it) still blocks
        PC.objects.filter(pk=self.far.pk).update(condition='issue')
        self.assertFalse(usable(PC.objects.filter(pk=self.far.pk)).exists())

    def test_manual_unlock_and_allocation_skip_unusable_pcs(self):
        from scheduling.allocation import eligible_pc_ids
        PC.objects.filter(pk=self.pc.pk).update(condition='maintenance')
        self.assertEqual(eligible_pc_ids(self.lab1), [self.bare.pk])
        self.client.force_login(self.ic1)
        PC.objects.filter(pk=self.bare.pk).update(status='online')
        listed = list(self.client.get(reverse('manual_unlock'), {'lab': self.lab1.pk}).context['available_pcs'])
        self.assertEqual(listed, [self.bare])

    def test_counts_use_the_condition_first_and_add_up(self):
        PC.objects.filter(pk=self.pc.pk).update(condition='maintenance')
        PC.objects.filter(pk=self.far.pk).update(condition='issue')
        c = state_counts(PC.objects.all())
        self.assertEqual((c['online'], c['in_use'], c['offline'], c['maintenance'], c['issue'], c['total']),
                         (0, 0, 1, 1, 1, 3))
        self.assertEqual(c['reachable'], 2)                                   # pc and far are online

    # ------------------------------------------------------------ PC Condition service
    # The PC Condition modal (pc_update) and the Return to service modal were
    # retired from PC Power Status (test_pc_power_manual_cleanup). Their rules
    # still live in labs.pc_condition, so these tests call it directly with
    # the same values the old form posted.
    def post_condition(self, pc, user=None, **data):
        """Returns a Result: .ok, .errors (field -> messages), .record."""
        from django.core.exceptions import ValidationError

        class Result:
            ok, errors, record = False, {}, None

        def obj(model, value):
            return model.objects.filter(pk=value).first() if value not in (None, '') else None

        blocks = {'yes': True, 'no': False}.get(data.get('blocks_pc_use'))
        result = Result()
        try:
            with self.captureOnCommitCallbacks(execute=True):
                _, result.record, _ = set_condition(
                    pc, user or self.ic1, data.get('condition', ''), data.get('reason', ''),
                    equipment_choice=data.get('equipment_choice', 'choose'),
                    equipment=obj(InventoryItem, data.get('equipment')),
                    also_assign=data.get('also_assign') == 'on',
                    issue_title=data.get('issue_title', ''), issue_details=data.get('issue_details', ''),
                    priority=data.get('priority', ''), blocks=blocks,
                    technician=obj(User, data.get('technician')),
                    equipment_condition=data.get('equipment_condition', ''))
            result.ok = True
        except ValidationError as exc:
            result.errors = exc.message_dict if hasattr(exc, 'error_dict') else {'__all__': exc.messages}
        return result

    # Affected equipment (PC Condition redesign): only the chosen item changes.
    def monitor(self, pc=None, tag='MON-001', lab=None):
        return InventoryItem.objects.create(
            lab=lab or self.lab1, name='Acer monitor', category='Monitor', asset_type='monitor', asset_tag=tag,
            quantity=1, condition='good', assigned_pc=pc)

    def issue_post(self, **extra):
        return dict(condition='issue', reason='Flickers', issue_title='Screen flickers',
                    issue_details='Screen flickers during programming sessions', priority='high',
                    blocks_pc_use='yes', **extra)

    def test_condition_modal_is_retired_and_replacement_workflows_are_available(self):
        from django.urls import NoReverseMatch
        self.client.force_login(self.ic1)
        for name in ('pc_update', 'pc_return_service'):
            with self.assertRaises(NoReverseMatch):
                reverse(name, args=[self.pc.pk])
        for path in (f'/labs/pc/{self.pc.pk}/update/', f'/labs/pc/{self.pc.pk}/return-to-service/'):
            self.assertEqual(self.client.get(path, **MODAL).status_code, 404)
        # PC Power Status shows only the automatic status; no condition form.
        page = self.client.get(reverse('pc_status')).content.decode()
        for removed in ('name="equipment_condition"', 'name="issue_title"', '/update/', 'return-to-service'):
            self.assertNotIn(removed, page)
        # Has issue: Manage Issues asks whether the report blocks the PC and
        # can link this PC's equipment. Under maintenance: Maintenance Logs.
        form = self.client.get(reverse('issue_create')).context['form']
        self.assertIn('blocks_pc_use', form.fields)
        self.assertIn(self.unit, form.fields['asset'].queryset)
        self.assertIn(self.pc, form.fields['pc'].queryset)
        self.assertNotIn(self.far, form.fields['pc'].queryset)
        self.assertEqual(self.client.get(reverse('maintenance_schedule')).status_code, 200)

    def test_issue_block_choice_and_details_are_saved_on_pc_and_issue(self):
        mon = self.monitor(self.pc)
        post = self.issue_post(equipment_choice='choose', equipment=mon.pk,
                               equipment_condition='fair', technician=self.ic1.pk)
        post['blocks_pc_use'] = 'no'
        post['issue_details'] = 'The display intermittently goes black during classes.'
        response = self.post_condition(self.pc, **post)
        self.assertTrue(response.ok, response.errors)
        issue = Issue.objects.get(pc=self.pc)
        mon.refresh_from_db()
        self.assertFalse(issue.blocks_pc_use)
        self.assertEqual(issue.description, post['issue_details'])
        self.assertEqual(issue.assigned_technician, self.ic1)
        self.assertEqual((mon.status, mon.condition), ('has_issue', 'fair'))
        self.assertTrue(usable(PC.objects.filter(pk=self.pc.pk)).exists())

    def test_inline_bulk_equipment_uses_inventory_validation_and_links_to_pc(self):
        r = self.post_condition(self.bare, condition='issue', reason='Cable problem',
                                issue_title='Damaged cable', issue_details='Disconnecting',
                                priority='medium', blocks_pc_use='yes',
                                equipment_choice='add', new_type='other',
                                new_name='Cable', equipment_condition='fair')
        self.assertIn('equipment', r.errors)
        self.assertFalse(InventoryItem.objects.filter(name='Cable').exists())
        self.assertFalse(Issue.objects.filter(pc=self.bare).exists())

    def test_missing_issue_fields_fail_without_record_changes(self):
        mon = self.monitor(self.pc)
        for missing in ('issue_title', 'priority', 'blocks_pc_use'):
            data = self.issue_post(equipment_choice='choose', equipment=mon.pk)
            data.pop(missing)
            self.assertIn(missing, self.post_condition(self.pc, **data).errors)
        data = self.issue_post(equipment_choice='choose', equipment=mon.pk)
        data['reason'] = ''
        self.assertIn('reason', self.post_condition(self.pc, **data).errors)
        self.assertFalse(Issue.objects.filter(pc=self.pc).exists())
        mon.refresh_from_db()
        self.assertEqual(mon.status, 'in_service')

    def test_issue_updates_inventory_status_and_physical_condition_and_filter(self):
        mon = self.monitor(self.pc)
        r = self.post_condition(self.pc, **self.issue_post(
            equipment_choice='choose', equipment=mon.pk, equipment_condition='fair'))
        self.assertTrue(r.ok, r.errors)
        mon.refresh_from_db()
        self.unit.refresh_from_db()
        self.assertEqual((mon.status, mon.condition), ('has_issue', 'fair'))
        self.assertEqual((self.unit.status, self.unit.condition), ('in_service', 'good'))
        self.client.force_login(self.ic1)
        inventory = self.client.get(reverse('inventory'), {'type': 'monitor', 'status': 'has_issue'})
        self.assertEqual(inventory.status_code, 200)
        self.assertContains(inventory, mon.asset_tag)
        self.assertContains(inventory, 'Has issue')
        self.assertContains(inventory, 'Fair')
        no_matches = self.client.get(reverse('inventory'), {'type': 'monitor', 'status': 'in_service'})
        self.assertNotContains(no_matches, mon.asset_tag)

    def test_issue_return_to_service_restores_inventory_status(self):
        from django.core.exceptions import ValidationError
        mon = self.monitor(self.pc)
        r = self.post_condition(self.pc, **self.issue_post(
            equipment_choice='choose', equipment=mon.pk, equipment_condition='damaged'))
        self.assertTrue(r.ok, r.errors)
        mon.refresh_from_db()
        self.assertEqual((mon.status, mon.condition), ('has_issue', 'damaged'))
        with self.assertRaises(ValidationError):
            return_to_service(self.pc, self.ic1, 'Checked monitor', 'good')
        self.pc.refresh_from_db()
        issue = self.pc.condition_issue
        Issue.objects.filter(pk=issue.pk).update(status='resolved')
        InventoryItem.objects.filter(pk=mon.pk).update(condition='good', status='in_service')
        return_to_service(self.pc, self.ic1, 'Verified that monitor works')
        mon.refresh_from_db()
        self.pc.refresh_from_db()
        self.assertEqual((mon.status, mon.condition), ('in_service', 'good'))
        self.assertEqual(self.pc.condition, '')

    def test_whole_workstation_has_no_inventory_status_side_effect(self):
        mon = self.monitor(self.pc)
        r = self.post_condition(self.pc, **self.issue_post(equipment_choice='whole'))
        self.assertIn('equipment', r.errors)
        mon.refresh_from_db()
        self.unit.refresh_from_db()
        self.assertEqual((mon.status, mon.condition), ('in_service', 'good'))
        self.assertEqual((self.unit.status, self.unit.condition), ('in_service', 'good'))

    def test_equipment_condition_uses_saved_inventory_choices_and_keeps_item_condition(self):
        mon = self.monitor(self.pc)
        InventoryItem.objects.filter(pk=mon.pk).update(condition='fair')
        self.assertEqual([c[0] for c in InventoryItem.CONDITION], ['good', 'fair', 'damaged'])
        # No equipment condition chosen: the item's saved condition is kept.
        r = self.post_condition(self.pc, condition='maintenance', reason='Check',
                                equipment_choice='choose', equipment=mon.pk)
        self.assertTrue(r.ok, r.errors)
        mon.refresh_from_db()
        self.assertEqual((mon.condition, mon.status), ('fair', 'under_maintenance'))

    def test_maintenance_saves_selected_equipment_condition_in_inventory(self):
        mon = self.monitor(self.pc)
        r = self.post_condition(self.pc, condition='maintenance', reason='Checking pixels',
                                equipment_choice='choose', equipment=mon.pk, equipment_condition='fair')
        self.assertTrue(r.ok, r.errors)
        mon.refresh_from_db()
        self.unit.refresh_from_db()
        self.pc.refresh_from_db()
        self.assertEqual((mon.condition, mon.status), ('fair', 'under_maintenance'))
        self.assertEqual((self.unit.condition, self.unit.status), ('good', 'in_service'))
        self.assertEqual(self.pc.condition, 'maintenance')

    def test_issue_explicit_equipment_condition_overrides_automatic_damaged(self):
        mon = self.monitor(self.pc)
        r = self.post_condition(self.pc, **self.issue_post(
            equipment_choice='choose', equipment=mon.pk, equipment_condition='fair'))
        self.assertTrue(r.ok, r.errors)
        mon.refresh_from_db()
        self.assertEqual((mon.condition, mon.status), ('fair', 'has_issue'))
        self.assertEqual(Issue.objects.get(pc=self.pc).asset_id, mon.pk)

    def test_inventory_selected_category_reads_updated_condition(self):
        mon = self.monitor(self.pc)
        self.post_condition(self.pc, condition='maintenance', reason='Display inspection',
                            equipment_choice='choose', equipment=mon.pk, equipment_condition='fair')
        self.client.force_login(self.admin)
        response = self.client.get(reverse('inventory'), {'type': 'monitor'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, mon.asset_tag)
        self.assertContains(response, 'Fair')
        mon.refresh_from_db()
        self.assertEqual(mon.condition, 'fair')

    def test_inline_added_equipment_uses_selected_condition(self):
        r = self.post_condition(self.pc, condition='maintenance', reason='Preventive maintenance',
                                equipment_choice='add', new_type='keyboard', new_asset_tag='KB-SYNC',
                                equipment_condition='good')
        self.assertIn('equipment', r.errors)
        self.assertFalse(InventoryItem.objects.filter(asset_tag='KB-SYNC').exists())

    def test_no_equipment_does_not_modify_inventory_condition(self):
        r = self.post_condition(self.pc, condition='maintenance', reason='Whole workstation',
                                equipment_choice='whole', equipment_condition='damaged')
        self.assertIn('equipment', r.errors)
        self.assertFalse(MaintenanceLog.objects.filter(pc=self.pc).exists())
        self.unit.refresh_from_db()
        self.assertEqual(self.unit.condition, 'good')
        r = self.post_condition(self.pc, condition='maintenance', reason='Whole workstation',
                                equipment_choice='whole')
        self.assertIn('equipment', r.errors)
        self.assertFalse(MaintenanceLog.objects.filter(pc=self.pc).exists())

    def test_rejects_invalid_inventory_condition_without_side_effects(self):
        mon = self.monitor(self.pc)
        r = self.post_condition(self.pc, condition='maintenance', reason='Checking',
                                equipment_choice='choose', equipment=mon.pk,
                                equipment_condition='missing')
        self.assertIn('equipment_condition', r.errors)
        mon.refresh_from_db()
        self.assertEqual((mon.condition, mon.status), ('good', 'in_service'))
        self.assertFalse(MaintenanceLog.objects.filter(pc=self.pc).exists())

    def test_dropdown_lists_this_pcs_items_and_unassigned_items_of_the_lab_only(self):
        mon = self.monitor(self.pc)
        loose = self.monitor(None, 'MON-LOOSE')
        other = self.monitor(self.bare, 'MON-OTHER-PC')
        self.monitor(None, 'MON-FAR', lab=self.lab2)
        for status in ('retired', 'disposed', 'missing', 'for_disposal'):
            InventoryItem.objects.create(lab=self.lab1, name=status, category='Mouse', asset_type='mouse',
                                         asset_tag=f'M-{status}', quantity=1, condition='good', status=status,
                                         assigned_pc=self.pc if status == 'missing' else None)
        from labs.pc_condition import candidate_items, item_label
        choices = list(candidate_items(self.pc))
        self.assertEqual({item_label(i) for i in choices}, {'MON-001 · Monitor', 'SU-001 · System unit'})
        self.assertNotIn(loose, choices)
        self.assertNotIn(other, choices)
        for rejected in (loose, other):
            r = self.post_condition(self.pc, condition='maintenance', reason='x', equipment=rejected.pk)
            self.assertIn('equipment', r.errors)

    def test_monitor_has_issue_changes_only_the_monitor(self):
        mon = self.monitor(self.pc)
        r = self.post_condition(self.pc, **self.issue_post(equipment_choice='choose', equipment=mon.pk))
        self.assertTrue(r.ok, r.errors)
        mon.refresh_from_db()
        self.unit.refresh_from_db()
        self.pc.refresh_from_db()
        issue = Issue.objects.get(pc=self.pc)
        self.assertEqual((issue.asset, issue.blocks_pc_use), (mon, True))
        self.assertEqual((mon.condition, mon.status), ('damaged', 'has_issue'))       # selected item updated
        self.assertEqual((self.unit.condition, self.unit.status), ('good', 'in_service'))   # untouched
        self.assertEqual((self.pc.condition, self.pc.condition_issue, self.pc.status), ('issue', issue, 'online'))
        self.assertIn(issue, mon.linked_issues.all())                          # in the monitor's history
        self.assertNotIn(self.pc, usable(PC.objects.all()))
        self.assertTrue(Notification.objects.filter(notification_type='pc_maintenance').exists())

    def test_monitor_under_maintenance_changes_only_the_monitor(self):
        mon = self.monitor(self.pc)
        r = self.post_condition(self.pc, condition='maintenance', reason='Dead pixels', technician=self.ic1.pk,
                                equipment_choice='choose', equipment=mon.pk)
        self.assertTrue(r.ok, r.errors)
        mon.refresh_from_db()
        self.unit.refresh_from_db()
        self.pc.refresh_from_db()
        log = MaintenanceLog.objects.get(pc=self.pc)
        self.assertEqual((log.equipment, log.state, log.problem, log.assigned_technician),
                         (mon, 'in_progress', 'Dead pixels', self.ic1))
        self.assertEqual((mon.status, mon.condition), ('under_maintenance', 'good'))
        self.assertEqual(self.unit.status, 'in_service')                        # untouched
        self.assertEqual((self.pc.condition, self.pc.condition_maintenance, self.pc.status),
                         ('maintenance', log, 'online'))                        # automatic status untouched
        self.assertTrue(ActivityLog.objects.filter(action='pc_condition', pc=self.pc,
                                                   details__contains='MON-001').exists())
        self.assertIn(log, mon.maintenance_logs.all())

    def test_add_equipment_inline(self):
        base = dict(condition='maintenance', reason='Keys stuck',
                    equipment_choice='add', new_type='keyboard')
        r = self.post_condition(self.pc, **base, new_asset_tag='KB-001')
        self.assertIn('equipment', r.errors)
        self.assertFalse(InventoryItem.objects.filter(asset_tag='KB-001').exists())
        self.assertFalse(MaintenanceLog.objects.filter(pc=self.pc).exists())

    def test_unassigned_item_with_also_assign(self):
        loose = self.monitor(None, 'MON-LOOSE')
        r = self.post_condition(self.bare, **self.issue_post(
            equipment_choice='choose', equipment=loose.pk, also_assign='on'))
        self.assertIn('equipment', r.errors)
        loose.refresh_from_db()
        self.assertIsNone(loose.assigned_pc)
        self.assertFalse(Issue.objects.filter(pc=self.bare).exists())
        other = self.monitor(self.bare, 'MON-B2')
        r = self.post_condition(self.pc, **self.issue_post(
            equipment_choice='choose', equipment=other.pk))
        self.assertIn('equipment', r.errors)

    def test_whole_workstation_changes_no_item(self):
        from labs.pc_condition import candidate_items
        self.assertFalse(candidate_items(self.bare).exists())   # no active equipment assigned
        before = list(InventoryItem.objects.values_list('pk', 'status', 'condition', 'assigned_pc'))
        r = self.post_condition(self.bare, condition='maintenance', reason='Dead PSU',
                                equipment_choice='whole')
        self.assertIn('equipment', r.errors)
        self.assertFalse(MaintenanceLog.objects.exists())
        self.assertEqual(list(InventoryItem.objects.values_list('pk', 'status', 'condition', 'assigned_pc')), before)

    def test_retry_and_tampered_post_create_nothing(self):
        mon = self.monitor(self.pc)
        data = self.issue_post(equipment_choice='choose', equipment=mon.pk)
        self.post_condition(self.pc, **data)
        r = self.post_condition(self.pc, **data)
        self.assertFalse(r.ok)
        self.assertIn('already flagged Has issue', ' '.join(r.errors.get('__all__', [])))
        self.assertEqual(Issue.objects.filter(pc=self.pc).count(), 1)
        add = dict(condition='maintenance', reason='x', equipment_choice='add',
                   new_type='mouse', new_asset_tag='MS-1')
        r = self.post_condition(self.bare, **add)
        self.assertIn('equipment', r.errors)
        self.assertFalse(InventoryItem.objects.filter(asset_tag='MS-1').exists())
        far = self.monitor(None, 'MON-FAR', lab=self.lab2)
        old = self.monitor(None, 'MON-OLD')
        InventoryItem.objects.filter(pk=old.pk).update(status='retired')
        PC.objects.filter(pk=self.pc.pk).update(condition='', condition_issue=None)
        for bad in (far, old):
            r = self.post_condition(self.pc, **self.issue_post(
                equipment_choice='choose', equipment=bad.pk, also_assign='on'))
            self.assertIn('equipment', r.errors)
        self.assertEqual(Issue.objects.filter(pc=self.pc).count(), 1)

    def test_automatic_values_are_rejected_and_issue_fields_required(self):
        for value in ('online', 'offline', 'in_use', ''):
            r = self.post_condition(self.pc, condition=value, reason='x')
            self.assertIn('condition', r.errors)
        r = self.post_condition(self.pc, condition='issue', reason='x')
        self.assertIn('issue_title', r.errors)
        r = self.post_condition(self.pc, condition='issue', reason='x', issue_title='t', priority='low')
        self.assertIn('blocks_pc_use', r.errors)
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.condition), ('online', ''))
        # Add / Edit PC have no Status field any more
        from labs.forms import PCForm
        self.assertNotIn('status', PCForm().fields)
        self.client.force_login(self.admin)
        self.client.post(reverse('pc_edit', args=[self.pc.pk]),
                         {'lab': self.lab1.pk, 'pc_id': 'PC-01', 'ip_address': '10.9.0.1', 'status': 'in_use'})
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'online')

    def test_warning_lists_the_session_and_reservations_without_touching_them(self):
        from scheduling.models import Session, SessionPCAllocation
        PC.objects.filter(pk=self.pc.pk).update(status='in_use', current_user=self.inst)
        future = Session.objects.create(lab=self.lab1, subject='Networking', date=timezone.localdate() + timedelta(days=2),
                                        start_time=time(9), end_time=time(10), requester_type='walk_in',
                                        pcs_requested=1)
        SessionPCAllocation.objects.create(session=future, pc=self.pc)
        from labs.pc_condition import commitments
        # PC-02 is usable, so the reservation warning is intentionally absent.
        warning = commitments(self.pc)
        self.assertEqual((warning['no_alternative_pc'], warning['occupant'], warning['upcoming']), (False, '', []))
        r = self.post_condition(self.pc, condition='maintenance', reason='Fan', equipment=self.unit.pk)
        self.assertTrue(r.ok, r.errors)
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.current_user), ('in_use', self.inst))   # session not ended
        self.assertTrue(SessionPCAllocation.objects.filter(session=future, pc=self.pc).exists())

    def test_incharge_is_locked_to_own_lab(self):
        from django.core.exceptions import ValidationError
        self.client.force_login(self.ic1)
        for path in (f'/labs/pc/{self.far.pk}/update/', f'/labs/pc/{self.far.pk}/return-to-service/'):
            self.assertEqual(self.client.get(path).status_code, 404)
            self.assertEqual(self.client.post(path, {'condition': 'maintenance', 'reason': 'x'}).status_code, 404)
        far_mon = self.monitor(self.far, 'MON-FAR-PC', lab=self.lab2)
        r = self.post_condition(self.far, condition='maintenance', reason='x', equipment=far_mon.pk)
        self.assertFalse(r.ok)
        self.assertIn('own laboratory', ' '.join(r.errors.get('__all__', [])))
        PC.objects.filter(pk=self.far.pk).update(condition='maintenance')
        with self.assertRaises(ValidationError):
            return_to_service(self.far, self.ic1, 'Not my lab')
        self.far.refresh_from_db()
        far_mon.refresh_from_db()
        self.assertEqual(self.far.condition, 'maintenance')
        self.assertEqual(far_mon.status, 'in_service')
        self.assertFalse(MaintenanceLog.objects.filter(pc=self.far).exists())

    # ------------------------------------------------------------ return to service
    def test_return_requires_completed_records_and_never_forces_status(self):
        from labs.maintenance_workflows import complete_maintenance
        bare_item = self.monitor(self.bare, 'MON-BARE-MAINT')
        pc, log, _ = set_condition(self.bare, self.ic1, 'maintenance', 'Dead PSU',
                                   equipment_choice='choose', equipment=bare_item)
        mon = self.monitor(self.pc)
        _, issue, _ = set_condition(self.pc, self.ic1, 'issue', 'No display', issue_title='No display',
                                    priority='high', blocks=True, equipment_choice='choose', equipment=self.unit)
        pc2, log2, _ = set_condition(self.pc, self.ic1, 'maintenance', 'Open the case',
                                     equipment_choice='choose', equipment=self.unit)
        self.assertEqual((pc2.condition, pc2.condition_issue, log2.issue), ('maintenance', issue, issue))
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError) as ctx:
            return_to_service(self.pc, self.ic1, '')
        self.assertIn('notes', ctx.exception.message_dict)
        with self.assertRaises(ValidationError) as ctx:
            return_to_service(self.pc, self.ic1, 'Replaced cable')
        self.assertIn('cannot return to service yet', ' '.join(ctx.exception.messages))
        issue.refresh_from_db()
        log2.refresh_from_db()
        self.assertEqual((issue.status, log2.completed), ('open', False))
        # Completing it as Fixed (and resolving its report) releases the PC
        # automatically: no blocker is left, so no manual return is needed.
        with self.captureOnCommitCallbacks(execute=True):
            _, notes = complete_maintenance(log2, self.ic1, timezone.localdate(), 'fixed', 'Replaced cable',
                                            'good', resolve_issue=True)
        self.assertTrue(any('can be used again' in n for n in notes), notes)
        self.pc.refresh_from_db()
        issue.refresh_from_db()
        log2.refresh_from_db()
        self.unit.refresh_from_db()
        self.assertEqual((self.pc.condition, self.pc.status), ('', 'online'))
        self.assertEqual((issue.status, log2.outcome, log2.completed), ('resolved', 'fixed', True))
        self.assertEqual((self.unit.status, self.unit.condition), ('in_service', 'good'))
        mon.refresh_from_db()
        self.assertEqual((mon.status, mon.condition, mon.last_checked), ('in_service', 'good', None))
        self.assertTrue(ActivityLog.objects.filter(action='pc_return', pc=self.pc).exists())
        complete_maintenance(log, self.ic1, timezone.localdate(), 'fixed', 'New PSU', 'good')
        self.bare.refresh_from_db()
        log.refresh_from_db()
        self.assertEqual((self.bare.condition, self.bare.status, log.outcome), ('', 'offline', 'fixed'))
        with self.assertRaises(ValidationError):            # nothing left to clear by hand
            return_to_service(self.bare, self.ic1, 'Verified working')
        del pc

    def test_return_to_service_updates_only_the_linked_item(self):
        from django.core.exceptions import ValidationError
        mon = self.monitor(self.pc)
        set_condition(self.pc, self.ic1, 'issue', 'Flicker', issue_title='Flicker',
                      priority='low', blocks=True, equipment_choice='choose', equipment=mon)
        with self.assertRaises(ValidationError):
            return_to_service(self.pc, self.ic1, 'New cable', 'fair')
        self.pc.refresh_from_db()
        Issue.objects.filter(pk=self.pc.condition_issue_id).update(status='resolved')
        InventoryItem.objects.filter(pk=mon.pk).update(status='in_service', condition='fair')
        return_to_service(self.pc, self.ic1, 'Verified new cable')
        mon.refresh_from_db()
        self.unit.refresh_from_db()
        self.assertEqual((mon.status, mon.condition), ('in_service', 'fair'))
        self.assertEqual((self.unit.condition, self.unit.last_checked), ('good', None))

    def test_return_refused_while_another_blocker_remains(self):
        from django.core.exceptions import ValidationError
        from labs.maintenance_workflows import complete_maintenance
        set_condition(self.bare, self.ic1, 'maintenance', 'Dead PSU',
                      equipment_choice='choose', equipment=self.monitor(self.bare, 'MON-BARE-BLOCK'))
        other = Issue.objects.create(lab=self.lab1, pc=self.bare, title='Cracked case', blocks_pc_use=True)
        with self.assertRaises(ValidationError) as ctx:
            return_to_service(self.bare, self.ic1, 'Done')
        self.assertIn('Cracked case', ' '.join(ctx.exception.messages))
        from labs.pc_condition import return_to_service_blockers
        self.assertIn('Cracked case', ' '.join(return_to_service_blockers(self.bare)))
        # Completing the repair (Fixed) does NOT clear a restriction while the
        # other blocking issue is open: it stays restricted for that issue.
        self.bare.refresh_from_db()
        _, notes = complete_maintenance(self.bare.condition_maintenance, self.ic1,
                                        timezone.localdate(), 'fixed', 'New PSU', 'good')
        self.bare.refresh_from_db()
        self.assertEqual(self.bare.condition, 'issue')
        self.assertIn('Cracked case', self.bare.condition_reason)
        self.assertTrue(any('stays restricted' in n for n in notes), notes)
        self.assertNotIn(self.bare, usable(PC.objects.filter(pk=self.bare.pk)))
        # Resolving that issue (its own workflow) then lets the PC be used.
        from labs.pc_condition import clear_pc_issue_when_resolved
        other.status = 'resolved'
        other.save(update_fields=['status'])
        clear_pc_issue_when_resolved(other, self.ic1)
        self.bare.refresh_from_db()
        self.assertEqual((self.bare.condition, self.bare.status), ('', 'offline'))

    # ------------------------------------------------------------ Maintenance Logs <-> PC
    def test_starting_maintenance_on_a_system_unit_restricts_its_pc(self):
        from labs.maintenance_workflows import complete_maintenance, start_maintenance
        log = MaintenanceLog.objects.create(equipment=self.unit, maintenance_date=timezone.localdate(), problem='HDD')
        start_maintenance(log, self.ic1)
        self.pc.refresh_from_db()
        log.refresh_from_db()
        self.assertEqual((self.pc.condition, self.pc.condition_maintenance, log.pc), ('maintenance', log, self.pc))
        self.assertEqual(self.pc.status, 'online')                          # automatic status untouched
        # Fixed with nothing else blocking: the restriction this maintenance
        # owns is released automatically (no manual Return to service).
        _, notes = complete_maintenance(log, self.ic1, timezone.localdate(), 'fixed', 'New HDD', 'good')
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.condition, self.pc.status), ('', 'online'))
        self.assertTrue(any('can be used again' in n for n in notes), notes)
        # Regression: no note sends staff to the retired PC Power Status action.
        self.assertFalse(any('PC Power Status' in n for n in notes), notes)
        self.assertTrue(ActivityLog.objects.filter(action='pc_return', pc=self.pc,
                                                   details__contains=f'Maintenance #{log.pk}').exists())
        # Not fixed: the PC stays restricted (the unit is still Under maintenance);
        # a follow-up maintenance takes the restriction over and its Fixed
        # completion releases it.
        log2 = MaintenanceLog.objects.create(equipment=self.unit, maintenance_date=timezone.localdate(), problem='HDD')
        start_maintenance(log2, self.ic1)
        complete_maintenance(log2, self.ic1, timezone.localdate(), 'not_fixed', 'Still failing')
        self.pc.refresh_from_db()
        self.unit.refresh_from_db()
        self.assertEqual((self.unit.status, self.unit.condition), ('under_maintenance', 'damaged'))
        self.assertEqual(self.pc.condition, 'maintenance')
        self.assertNotIn(self.pc, usable(PC.objects.filter(pk=self.pc.pk)))
        follow_up = MaintenanceLog.objects.create(equipment=self.unit, maintenance_date=timezone.localdate(),
                                                  problem='Replace HDD')
        start_maintenance(follow_up, self.ic1)
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.condition_maintenance, follow_up)
        complete_maintenance(follow_up, self.ic1, timezone.localdate(), 'fixed', 'New HDD', 'good')
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.condition, self.pc.status), ('', 'online'))

    def test_completion_form_does_not_point_to_the_retired_return_action(self):
        # Regression: the help text under "Also return PC to service" used to
        # say the PC stays out of use until "Return to service" on PC Power
        # Status, an action that no longer exists.
        from labs.maintenance_workflows import start_maintenance
        log = MaintenanceLog.objects.create(equipment=self.unit, maintenance_date=timezone.localdate(), problem='HDD')
        start_maintenance(log, self.ic1)
        self.client.force_login(self.ic1)
        page = self.client.get(reverse('maintenance_complete', args=[log.pk]), **MODAL)
        self.assertEqual(page.status_code, 200)
        # The release is automatic now: no checkbox, an explanation instead.
        self.assertNotContains(page, 'name="return_pc"')
        self.assertContains(page, 'id="restrictedPcNote"')
        self.assertContains(page, 'PC-01 is Under maintenance for this record')
        self.assertContains(page, 'only when nothing else blocks it')
        self.assertNotContains(page, '"Return to service" on PC Power Status')

    def test_pc_only_maintenance_offers_fixed_or_not_fixed(self):
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            set_condition(self.bare, self.ic1, 'maintenance', 'Dead PSU',
                          equipment_choice='whole')
        self.assertFalse(MaintenanceLog.objects.filter(pc=self.bare).exists())

    # ------------------------------------------------------------ Manage Issues
    def test_blocking_issue_from_manage_issues_flags_the_pc(self):
        # Report review: the Instructor's report is Pending and changes
        # nothing; the reviewer decides "Block this PC?" on Confirm.
        # The simplified form needs the affected equipment of the chosen PC.
        kb = InventoryItem.objects.create(lab=self.lab1, name='Bare keyboard', category='Keyboard', asset_type='keyboard',
                                          asset_tag='KB-BARE', quantity=1, condition='good', assigned_pc=self.bare)
        self.client.force_login(self.inst)
        base = {'lab': self.lab1.pk, 'pc': self.bare.pk, 'asset': kb.pk, 'title': 'No power', 'description': 'Dead',
                'issue_type': 'power', 'priority': 'high'}
        self.client.post(reverse('issue_create'), base, **MODAL)
        self.client.post(reverse('issue_create'), {**base, 'title': 'Smoke', 'description': 'Smoke.'}, **MODAL)
        self.bare.refresh_from_db()
        self.assertEqual(self.bare.condition, '')                              # pending: untouched
        no_power, smoke = Issue.objects.get(title='No power'), Issue.objects.get(title='Smoke')
        self.client.force_login(self.ic1)
        self.client.post(reverse('issue_confirm', args=[no_power.pk]), {'block_pc': 'no'})
        self.bare.refresh_from_db()
        self.assertEqual(self.bare.condition, '')
        self.client.post(reverse('issue_confirm', args=[smoke.pk]), {'block_pc': 'yes'})
        self.bare.refresh_from_db()
        self.assertEqual((self.bare.condition, self.bare.condition_issue.title), ('issue', 'Smoke'))
        # without a PC the question isn't asked and the issue doesn't block
        self.client.force_login(self.inst)
        self.client.post(reverse('issue_create'), {**base, 'pc': '', 'title': 'Room'}, **MODAL)
        self.assertFalse(Issue.objects.get(title='Room').blocks_pc_use)

    # ------------------------------------------------------------ PC import
    def test_import_accepts_only_a_condition(self):
        csv = ('Lab,PC ID,IP Address,Condition\n'
               'Lab 01,IM-1,10.9.1.1,\n'
               'Lab 01,IM-2,10.9.1.2,Under maintenance\n'
               'Lab 01,IM-3,10.9.1.3,Available\n'
               'Lab 01,IM-4,10.9.1.4,in_use\n'
               'Lab 01,IM-5,10.9.1.5,Has issue\n')
        self.client.force_login(self.admin)
        r = self.client.post(reverse('pc_import'),
                             {'file': SimpleUploadedFile('pcs.csv', csv.encode(), content_type='text/csv')})
        rows = {p.pc_id: (p.status, p.condition) for p in PC.objects.filter(pc_id__startswith='IM-')}
        self.assertEqual(rows, {'IM-1': ('offline', ''), 'IM-2': ('offline', 'maintenance'),
                                'IM-5': ('offline', 'issue')})
        errors = r.context['results']['errors']
        self.assertEqual(len(errors), 2)
        self.assertIn('Row 4', errors[0])
        self.assertIn('set automatically', errors[0])
        # an old file with a Status column holding a condition still works
        old = 'Lab,PC ID,IP Address,Status\nLab 01,IM-6,10.9.1.6,maintenance\n'
        self.client.post(reverse('pc_import'),
                         {'file': SimpleUploadedFile('old.csv', old.encode(), content_type='text/csv')})
        self.assertEqual(PC.objects.get(pc_id='IM-6').condition, 'maintenance')

    # ------------------------------------------------------------ activity log (inventory)
    def test_inventory_add_edit_delete_and_bulk_delete_are_logged(self):
        self.client.force_login(self.admin)
        post = {'asset_type': 'monitor', 'asset_tag': 'MON-55', 'name': 'Acer 22', 'category': 'Monitor',
                'quantity': 1, 'condition': 'good', 'status': 'in_service', 'lab': self.lab1.pk}
        self.client.post(reverse('inventory_create'), post)
        item = InventoryItem.objects.get(asset_tag='MON-55')
        self.client.post(reverse('inventory_update', args=[item.pk]), {**post, 'name': 'Acer 22in'})
        self.client.post(reverse('inventory_delete', args=[item.pk]))
        spare = InventoryItem.objects.create(lab=self.lab2, name='Mouse box', category='Mouse', quantity=10,
                                             condition='good')
        self.client.post(reverse('inventory_bulk_delete'), {'selected_ids': [spare.pk]})
        logs = list(ActivityLog.objects.filter(action__startswith='inventory_').order_by('pk')
                    .values_list('action', 'actor', 'target_identifier', 'details'))
        self.assertEqual([l[0] for l in logs], ['inventory_add', 'inventory_edit', 'inventory_delete',
                                                'inventory_delete'])
        self.assertTrue(all(l[1] == self.admin.pk for l in logs))
        self.assertIn('"Acer 22" [MON-55] in Lab 01 added by', logs[0][3])
        self.assertIn('changed: Equipment Name', logs[1][3])
        self.assertIn('"Acer 22in" [MON-55] in Lab 01 deleted by', logs[2][3])
        self.assertEqual(logs[3][2], 'Mouse box')
        self.assertIn('Lab 02', logs[3][3])
        self.assertIn('bulk delete', logs[3][3])

    # ------------------------------------------------------------ live API, sync
    def test_live_api_and_page_show_both_badges(self):
        PC.objects.filter(pk=self.pc.pk).update(condition='maintenance')
        self.client.force_login(self.ic1)
        rows = {r['pc_id']: r for r in self.client.get(reverse('pc_status_api')).json()['pcs']}
        self.assertEqual((rows['PC-01']['status'], rows['PC-01']['condition'], rows['PC-01']['blocks_use']),
                         ('online', 'maintenance', True))
        # PC Power Status shows only the automatic monitoring statuses; the
        # manual condition is managed by Issues / Maintenance (no button here).
        response = self.client.get(reverse('pc_status'))
        page = response.content.decode()
        self.assertIn('online-conn', page)
        self.assertNotIn('Return to service', page)
        self.assertEqual([c for c, _ in response.context['status_choices']], ['online', 'blocked', 'offline', 'in_use'])
        # An online PC kept out of use is Blocked, not Available (it keeps
        # its automatic status 'online'); the buckets still add up.
        self.assertEqual((response.context['available_count'], response.context['blocked_count'],
                          response.context['offline_count'], response.context['in_use_count']), (0, 1, 1, 0))
        filtered = self.client.get(reverse('pc_status'), {'status': 'online'}).context['page_obj'].object_list
        self.assertEqual([p.pc_id for p in filtered], [])
        blocked = self.client.get(reverse('pc_status'), {'status': 'blocked'}).context['page_obj'].object_list
        self.assertEqual([p.pc_id for p in blocked], ['PC-01'])
        # a manual condition is not an automatic status filter: ignored, not a 500
        ignored = self.client.get(reverse('pc_status'), {'status': 'maintenance'}).context['page_obj'].object_list
        self.assertEqual([p.pc_id for p in ignored], ['PC-01', 'PC-02'])

    def test_condition_replicates_but_its_local_links_do_not(self):
        from cloud_sync.replica import POLICIES
        policy = next(p for p in POLICIES if p.label == 'labs.PC')
        self.assertIn('condition_issue', policy.exclude)
        self.assertIn('condition_maintenance', policy.exclude)
        self.assertNotIn('condition', policy.exclude)
        self.assertIn('status', policy.exclude)                                 # automatic: runtime only
