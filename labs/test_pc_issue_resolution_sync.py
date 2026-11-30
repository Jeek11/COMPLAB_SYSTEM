"""Issue resolution must restore only the linked PC and asset, when safe."""
from datetime import time
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from issues.models import Issue
from labs.models import Lab, PC, InventoryItem
from labs.pc_condition import clear_pc_issue_when_resolved


class PCIssueResolutionSyncTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Sync Lab', opening_time=time(7), closing_time=time(21))
        self.user = get_user_model().objects.create_user(
            email='pc-resolve-test@x.test', password='test-password-123', role='admin', email_verified=True)
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC 01', status='offline')
        self.asset = InventoryItem.objects.create(
            lab=self.lab, assigned_pc=self.pc, name='Test Monitor', asset_type='monitor',
            asset_tag='SYNC-MON-001', quantity=1, condition='good', status='has_issue')
        self.issue = Issue.objects.create(
            lab=self.lab, pc=self.pc, asset=self.asset, title='No display',
            reported_by=self.user, blocks_pc_use=True)
        self.pc.condition = 'issue'
        self.pc.condition_issue = self.issue
        self.pc.condition_reason = 'No display'
        self.pc.save(update_fields=['condition', 'condition_issue', 'condition_reason'])
        self.client.force_login(self.user)

    def resolve(self, issue=None):
        issue = issue or self.issue
        response = self.client.post(reverse('issue_resolve', args=[issue.pk]),
                                    {'resolution_notes': 'Confirmed repaired and checked.',
                                     'equipment_working': 'yes', 'verified_equipment_condition': 'good'})
        issue.refresh_from_db()
        self.pc.refresh_from_db()
        self.asset.refresh_from_db()
        return response

    def test_resolving_linked_issue_restores_pc_and_inventory_without_faking_online(self):
        self.resolve()
        self.assertEqual(self.issue.status, 'resolved')
        self.assertEqual(self.pc.condition, '')
        self.assertIsNone(self.pc.condition_issue_id)
        self.assertEqual(self.pc.status, 'offline')
        self.assertEqual(self.asset.status, 'in_service')
        self.assertEqual(self.asset.condition, 'good')

    def test_another_blocking_issue_prevents_pc_reset(self):
        other = Issue.objects.create(lab=self.lab, pc=self.pc, reported_by=self.user,
                                     title='Power fault', blocks_pc_use=True)
        self.resolve()
        self.assertEqual(self.pc.condition, 'issue')
        self.assertEqual(self.pc.condition_issue_id, other.pk)
        # No other linked equipment issue; the asset itself can still recover.
        self.assertEqual(self.asset.status, 'in_service')
        self.resolve(other)
        self.assertEqual(self.pc.condition, '')

    def test_resolving_unrelated_issue_does_not_clear_pc_condition(self):
        other = Issue.objects.create(lab=self.lab, pc=self.pc, reported_by=self.user,
                                     title='Another report', blocks_pc_use=False)
        self.resolve(other)
        self.assertEqual(self.pc.condition, 'issue')
        self.assertEqual(self.pc.condition_issue_id, self.issue.pk)
        self.assertEqual(self.asset.status, 'has_issue')

    def test_helper_does_not_clear_nonresolved_issue(self):
        self.assertFalse(clear_pc_issue_when_resolved(self.issue, self.user))
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.condition, 'issue')
