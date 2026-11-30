"""Removal of the standalone Inventory Replace action (historical records remain)."""
from django.test import SimpleTestCase
from django.urls import NoReverseMatch, Resolver404, reverse, resolve
from labs.models import AssetMovement, MaintenanceLog


class ReplacementActionRemovedTests(SimpleTestCase):
    def test_removed_route_name(self):
        with self.assertRaises(NoReverseMatch):
            reverse('inventory_replace', args=[1])

    def test_old_get_and_post_path_no_longer_resolve(self):
        with self.assertRaises(Resolver404):
            resolve('/labs/inventory/1/replace/')

    def test_historical_audit_schema_and_maintenance_outcome_preserved(self):
        self.assertIn('replacement', dict(AssetMovement.KIND))
        self.assertIn('replaced', dict(AssetMovement.KIND))
        self.assertIn('replaced', dict(MaintenanceLog.OUTCOME))
