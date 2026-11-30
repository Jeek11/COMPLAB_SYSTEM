"""Focused regressions for Inventory / reported issue status consistency."""
from datetime import time
from io import StringIO
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from labs.models import InventoryItem, Lab
from issues.models import Issue
from issues.views import _mark_linked_asset_has_issue

class LinkedIssueInventoryStatusTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Link Test Lab', opening_time=time(7), closing_time=time(21))
        self.user = get_user_model().objects.create_user(
            email='linked-status@x.test', password='valid123456', role='admin', email_verified=True)
        self.item = InventoryItem.objects.create(
            lab=self.lab, name='Monitor', category='Monitor', asset_type='monitor',
            asset_tag='SYNC-MON-01', quantity=1, condition='good', status='in_service')
        self.client.force_login(self.user)

    def test_unresolved_issue_sets_asset_has_issue_without_changing_condition(self):
        issue = Issue.objects.create(lab=self.lab, asset=self.item, title='No display')
        _mark_linked_asset_has_issue(issue)
        self.item.refresh_from_db()
        self.assertEqual((self.item.status, self.item.condition), ('has_issue', 'good'))

    def test_resolved_issue_does_not_change_asset(self):
        issue = Issue.objects.create(lab=self.lab, asset=self.item, title='Fixed', status='resolved')
        _mark_linked_asset_has_issue(issue)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, 'in_service')

    def test_unresolved_issue_prevents_manual_return_to_service(self):
        Issue.objects.create(lab=self.lab, asset=self.item, title='No display')
        InventoryItem.objects.filter(pk=self.item.pk).update(status='has_issue')
        self.client.post(reverse('inventory_status_update', args=[self.item.pk]), {'status':'in_service'})
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, 'has_issue')

    def test_detail_has_single_linked_report_history(self):
        Issue.objects.create(lab=self.lab, asset=self.item, title='No display')
        response = self.client.get(reverse('inventory_detail', args=[self.item.pk]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertEqual(html.count('No display'), 1)
        self.assertEqual(html.count('Linked reports history'), 1)

    def test_reconciliation_is_dry_run_until_apply(self):
        Issue.objects.create(lab=self.lab, asset=self.item, title='Legacy issue')
        out = StringIO()
        call_command('reconcile_inventory_issues', stdout=out)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, 'in_service')
        self.assertIn('DRY RUN', out.getvalue())
        call_command('reconcile_inventory_issues', '--apply', stdout=StringIO())
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, 'has_issue')
