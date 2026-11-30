"""PC Condition only accepts equipment assigned to the selected workstation.

The PC Condition form/route was retired (see test_pc_power_manual_cleanup);
the assignment rule is still enforced by labs.pc_condition, which these tests
exercise directly."""
from datetime import time
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import Resolver404, resolve

from labs.models import InventoryItem, Lab, MaintenanceLog, PC
from labs.pc_condition import candidate_items, set_condition


class PCAssignedEquipmentOnlyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(
            name='Assigned PC Lab', opening_time=time(7), closing_time=time(21))
        cls.admin = get_user_model().objects.create_user(
            email='pc-assigned@example.test', password='safe-password',
            role='admin', email_verified=True)

    def setUp(self):
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC-01', status='offline')
        self.other_pc = PC.objects.create(lab=self.lab, pc_id='PC-02', status='offline')
        self.mon = InventoryItem.objects.create(
            lab=self.lab, name='Monitor', category='Monitor', asset_type='monitor',
            asset_tag='ASSIGNED-MON', quantity=1, condition='good',
            assigned_pc=self.pc)
        self.loose = InventoryItem.objects.create(
            lab=self.lab, name='Spare Keyboard', category='Keyboard',
            asset_type='keyboard', asset_tag='LOOSE-KEY', quantity=1,
            condition='good')
        self.other = InventoryItem.objects.create(
            lab=self.lab, name='Other Mouse', category='Mouse',
            asset_type='mouse', asset_tag='OTHER-MOUSE', quantity=1,
            condition='good', assigned_pc=self.other_pc)

    def test_only_assigned_equipment_is_a_candidate(self):
        options = set(candidate_items(self.pc))
        self.assertIn(self.mon, options)
        self.assertNotIn(self.loose, options)
        self.assertNotIn(self.other, options)
        InventoryItem.objects.filter(pk=self.mon.pk).update(status='missing')
        self.assertNotIn(self.mon, set(candidate_items(self.pc)))

    def test_removed_condition_form_route_is_not_reachable(self):
        with self.assertRaises(Resolver404):
            resolve(f'/labs/pc/{self.pc.pk}/update/')
        self.client.force_login(self.admin)
        response = self.client.post(f'/labs/pc/{self.pc.pk}/update/', {
            'condition': 'maintenance', 'reason': 'x', 'equipment': str(self.mon.pk)})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(MaintenanceLog.objects.filter(pc=self.pc).exists())
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.condition, '')

    def test_unassigned_or_other_pc_item_rejected_without_side_effects(self):
        for item in (self.loose, self.other):
            with self.assertRaises(ValidationError) as ctx:
                set_condition(self.pc, self.admin, 'maintenance', 'Device needs checking',
                              equipment_choice='choose', equipment=item, equipment_condition='fair')
            self.assertIn('equipment', ctx.exception.message_dict)
            self.assertFalse(MaintenanceLog.objects.filter(pc=self.pc).exists())
            item.refresh_from_db()
            self.assertEqual((item.status, item.condition), ('in_service', 'good'))

    def test_direct_service_call_cannot_bypass_assignment(self):
        for item in (self.loose, self.other):
            with self.assertRaises(ValidationError):
                set_condition(
                    self.pc, self.admin, 'maintenance', 'Check',
                    equipment_choice='choose', equipment=item)
            with self.assertRaises(ValidationError):
                set_condition(
                    self.pc, self.admin, 'issue', 'Check',
                    equipment_choice='add', equipment=item,
                    issue_title='Fault', priority='low', blocks=True)

    def test_valid_assigned_equipment_is_linked(self):
        pc, log, _ = set_condition(self.pc, self.admin, 'maintenance', 'Device needs checking',
                                   equipment_choice='choose', equipment=self.mon,
                                   equipment_condition='fair')
        self.assertEqual(log, MaintenanceLog.objects.get(pc=self.pc))
        self.assertEqual(log.equipment_id, self.mon.pk)
        self.mon.refresh_from_db()
        self.assertEqual((self.mon.condition, self.mon.status), ('fair', 'under_maintenance'))
        self.assertEqual(pc.condition, 'maintenance')
