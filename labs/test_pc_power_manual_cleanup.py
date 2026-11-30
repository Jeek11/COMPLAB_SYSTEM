"""Regression tests for intentionally retired manual PC control URLs."""
from django.test import SimpleTestCase
from django.urls import NoReverseMatch, Resolver404, resolve, reverse


class PCManualControlRemovedTests(SimpleTestCase):
    def test_manual_url_names_not_registered(self):
        for name in ('pc_update', 'pc_return_service'):
            with self.assertRaises(NoReverseMatch):
                reverse(name, args=[1])

    def test_old_routes_not_registered(self):
        for path in ('/labs/pc/1/update/', '/labs/pc/1/return-to-service/'):
            with self.assertRaises(Resolver404):
                resolve(path)
