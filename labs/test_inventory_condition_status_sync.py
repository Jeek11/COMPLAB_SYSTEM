"""Regression coverage for condition/status independence and inspection blockers.

These rules intentionally do NOT implement a fixed Good->In service,
Fair->Has issue, or Damaged->Retired mapping.
"""
from datetime import time

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from issues.models import Issue
from labs.asset_workflows import record_inspection
from labs.models import InventoryItem, Lab

User = get_user_model()


class InventoryConditionStatusSyncTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(
            name="Condition Sync Lab", opening_time=time(7), closing_time=time(21)
        )
        cls.admin = User.objects.create_user(
            email="condition-sync-admin@example.test",
            password="test-password-only",
            role="admin",
            email_verified=True,
        )

    def setUp(self):
        self.asset = InventoryItem.objects.create(
            lab=self.lab,
            name="Test monitor",
            category="Monitor",
            asset_type="monitor",
            asset_tag="SYNC-MON-1",
            quantity=1,
            condition="good",
            status="in_service",
        )

    def report(self, title="Screen not working"):
        return Issue.objects.create(
            lab=self.lab,
            asset=self.asset,
            reported_by=self.admin,
            title=title,
            description="Observed issue during use.",
            issue_type="hardware",
            status="open",
        )

    def inspect(self, condition):
        return record_inspection(
            self.asset,
            self.admin,
            timezone.localdate(),
            True,
            condition,
            "Verified physical condition",
        )

    def test_good_with_no_open_issue_remains_in_service(self):
        self.inspect("good")
        self.asset.refresh_from_db()
        self.assertEqual((self.asset.condition, self.asset.status), ("good", "in_service"))

    def test_fair_alone_does_not_force_has_issue(self):
        self.inspect("fair")
        self.asset.refresh_from_db()
        self.assertEqual((self.asset.condition, self.asset.status), ("fair", "in_service"))

    def test_good_does_not_overrule_an_unresolved_issue(self):
        report = self.report()
        self.inspect("good")
        self.asset.refresh_from_db()
        report.refresh_from_db()
        self.assertEqual(self.asset.condition, "good")
        self.assertEqual(self.asset.status, "has_issue")
        self.assertEqual(report.status, "open")

    def test_damaged_does_not_automatically_retire_equipment(self):
        self.inspect("damaged")
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.condition, "damaged")
        self.assertEqual(self.asset.status, "under_maintenance")
        self.assertNotEqual(self.asset.status, "retired")

    def test_found_missing_item_keeps_an_unrelated_open_issue(self):
        # A prior 'Missing' discrepancy may be cleared upon finding the item;
        # an unrelated hardware issue must remain open and block service.
        self.asset.status = "missing"
        self.asset.save(update_fields=["status"])
        report = self.report("Monitor has intermittent display")
        self.inspect("good")
        self.asset.refresh_from_db()
        report.refresh_from_db()
        self.assertEqual((self.asset.condition, self.asset.status), ("good", "has_issue"))
        self.assertEqual(report.status, "open")
