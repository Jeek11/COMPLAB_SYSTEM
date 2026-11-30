"""Equipment resolution requires explicit after-repair condition verification."""
from datetime import time
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from labs.models import Lab, PC, InventoryItem
from issues.models import Issue


class ResolutionConfirmationTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Verification Lab', opening_time=time(7), closing_time=time(21))
        self.admin = get_user_model().objects.create_user(email='verify-resolution@x.test', password='pw-12345678', role='admin', email_verified=True)
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC 01', status='offline')
        self.asset = InventoryItem.objects.create(lab=self.lab, name='Monitor', asset_type='monitor', asset_tag='VERIFY-001', assigned_pc=self.pc, quantity=1, condition='damaged', status='has_issue')
        self.issue = Issue.objects.create(lab=self.lab, pc=self.pc, asset=self.asset, reported_by=self.admin, title='No image', blocks_pc_use=True)
        self.pc.condition = 'issue'
        self.pc.condition_issue = self.issue
        self.pc.save(update_fields=['condition', 'condition_issue'])
        self.client.force_login(self.admin)

    def submit(self, **data):
        payload = {'resolution_notes': 'Display replaced and verified.'}
        payload.update(data)
        self.client.post(reverse('issue_resolve', args=[self.issue.pk]), payload)
        self.issue.refresh_from_db()
        self.asset.refresh_from_db()
        self.pc.refresh_from_db()

    def test_form_includes_required_verification_for_equipment(self):
        response = self.client.get(reverse('issue_detail', args=[self.issue.pk]))
        self.assertContains(response, 'name="verified_equipment_condition"')
        self.assertContains(response, 'name="equipment_working"')

    def test_missing_verification_does_not_resolve_or_modify_asset(self):
        self.submit()
        self.assertEqual(self.issue.status, 'open')
        self.assertEqual(self.asset.condition, 'damaged')
        self.assertEqual(self.asset.status, 'has_issue')
        self.assertEqual(self.pc.condition, 'issue')

    def test_not_working_leaves_issue_open(self):
        self.submit(equipment_working='no', verified_equipment_condition='damaged')
        self.assertEqual(self.issue.status, 'open')
        self.assertEqual(self.asset.status, 'has_issue')
        self.assertEqual(self.pc.condition, 'issue')

    def test_verified_good_updates_condition_status_and_pc(self):
        self.submit(equipment_working='yes', verified_equipment_condition='good')
        self.assertEqual(self.issue.status, 'resolved')
        self.assertEqual(self.asset.condition, 'good')
        self.assertEqual(self.asset.status, 'in_service')
        self.assertEqual(self.pc.condition, '')
        self.assertEqual(self.pc.status, 'offline')

    def test_verified_fair_is_serviceable_not_falsely_good(self):
        self.submit(equipment_working='yes', verified_equipment_condition='fair')
        self.assertEqual(self.issue.status, 'resolved')
        self.assertEqual(self.asset.condition, 'fair')
        self.assertEqual(self.asset.status, 'in_service')

    def test_damaged_cannot_be_verified_working(self):
        self.submit(equipment_working='yes', verified_equipment_condition='damaged')
        self.assertEqual(self.issue.status, 'open')
        self.assertEqual(self.asset.condition, 'damaged')

    def test_other_open_issue_prevents_asset_status_reset(self):
        Issue.objects.create(lab=self.lab, pc=self.pc, asset=self.asset, title='Other defect', reported_by=self.admin, blocks_pc_use=True)
        self.submit(equipment_working='yes', verified_equipment_condition='good')
        self.assertEqual(self.issue.status, 'resolved')
        self.assertEqual(self.asset.status, 'has_issue')
        self.assertEqual(self.pc.condition, 'issue')

    def test_pc_only_issue_still_uses_notes_without_equipment_fields(self):
        self.issue.asset = None
        self.issue.save(update_fields=['asset'])
        self.submit()
        self.assertEqual(self.issue.status, 'resolved')
        # The PC's required monitor is still marked Has issue (and Damaged),
        # so the workstation stays restricted until that is cleared too.
        self.assertEqual(self.pc.condition, 'issue')
        from labs.pc_restrictions import refresh_pc
        InventoryItem.objects.filter(pk=self.asset.pk).update(status='in_service', condition='good')
        refresh_pc(self.pc.pk, self.admin)
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.condition, '')
