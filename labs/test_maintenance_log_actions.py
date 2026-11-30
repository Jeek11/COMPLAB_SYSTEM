"""Tests for Maintenance Logs Excel/PDF exports and safe removal."""
from datetime import time
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from labs.models import InventoryItem, Lab, MaintenanceLog


class MaintenanceLogActionsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab1 = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(7), closing_time=time(21))
        user = get_user_model()
        cls.admin = user.objects.create_user(email='maint-admin@test.local', password='pass12345678',
                                             role='admin', email_verified=True)
        cls.incharge = user.objects.create_user(email='maint-ic@test.local', password='pass12345678',
                                                role='incharge', email_verified=True, assigned_lab=cls.lab1)
        cls.other_incharge = user.objects.create_user(email='maint-other@test.local', password='pass12345678',
                                                      role='incharge', email_verified=True, assigned_lab=cls.lab2)
        cls.item1 = InventoryItem.objects.create(lab=cls.lab1, name='Monitor', asset_type='monitor',
                                                 asset_tag='M-001', quantity=1, condition='good')
        cls.item2 = InventoryItem.objects.create(lab=cls.lab2, name='Printer', asset_type='printer',
                                                 asset_tag='P-002', quantity=1, condition='good')

    def setUp(self):
        today = timezone.localdate()
        self.planned = MaintenanceLog.objects.create(equipment=self.item1, maintenance_date=today,
                                                     problem='Routine cleaning')
        self.active = MaintenanceLog.objects.create(equipment=self.item1, maintenance_date=today,
                                                    problem='Repair', started_on=today)
        self.completed = MaintenanceLog.objects.create(equipment=self.item1, maintenance_date=today,
                                                       problem='Finished', completed=True)
        self.remote = MaintenanceLog.objects.create(equipment=self.item2, maintenance_date=today,
                                                    problem='Remote printer maintenance')

    def test_excel_export_respects_search_state_and_native_format(self):
        from openpyxl import load_workbook
        self.client.force_login(self.admin)
        response = self.client.get(reverse('maintenance_logs_export'), {
            'format': 'excel', 'q': 'Routine', 'state': 'scheduled',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'],
                         'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.assertTrue(response.content.startswith(b'PK'))
        workbook = load_workbook(BytesIO(response.content), read_only=True)
        sheet = workbook.active
        content = ' '.join(str(c.value or '') for row in sheet.iter_rows() for c in row)
        self.assertIn('Routine cleaning', content)
        self.assertNotIn('Remote printer maintenance', content)

    def test_pdf_export_respects_filters_and_is_pdf(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('maintenance_logs_export'), {
            'format': 'pdf', 'q': 'Routine', 'state': 'scheduled',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response.content.startswith(b'%PDF'))
        self.assertIn('maintenance_logs.pdf', response['Content-Disposition'])

    def test_csv_is_not_an_option(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('maintenance_logs_export'), {'format': 'csv'})
        self.assertEqual(response.status_code, 400)

    def test_incharge_export_is_limited_to_own_lab(self):
        from openpyxl import load_workbook
        self.client.force_login(self.incharge)
        response = self.client.get(reverse('maintenance_logs_export'), {'format': 'excel'})
        sheet = load_workbook(BytesIO(response.content), read_only=True).active
        data = ' '.join(str(c.value or '') for row in sheet.iter_rows() for c in row)
        self.assertIn('Routine cleaning', data)
        self.assertNotIn('Remote printer maintenance', data)

    def test_delete_only_unstarted_scheduled_and_admin(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('maintenance_log_delete', args=[self.planned.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(MaintenanceLog.objects.filter(pk=self.planned.pk).exists())
        self.assertTrue(InventoryItem.objects.filter(pk=self.item1.pk).exists())
        self.assertTrue(ActivityLog.objects.filter(target_identifier=f'maintenance:{self.planned.pk}').exists())
        for log in (self.active, self.completed):
            self.client.post(reverse('maintenance_log_delete', args=[log.pk]))
            self.assertTrue(MaintenanceLog.objects.filter(pk=log.pk).exists())

    def test_non_admin_cannot_delete_even_in_assigned_lab(self):
        self.client.force_login(self.incharge)
        response = self.client.post(reverse('maintenance_log_delete', args=[self.planned.pk]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(MaintenanceLog.objects.filter(pk=self.planned.pk).exists())

    def test_delete_get_is_not_allowed(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('maintenance_log_delete', args=[self.planned.pk])).status_code, 405)

    def test_cross_lab_incharge_cannot_export_other_lab(self):
        from openpyxl import load_workbook
        self.client.force_login(self.other_incharge)
        response = self.client.get(reverse('maintenance_logs_export'), {'format': 'excel'})
        sheet = load_workbook(BytesIO(response.content), read_only=True).active
        data = ' '.join(str(c.value or '') for row in sheet.iter_rows() for c in row)
        self.assertNotIn('Routine cleaning', data)
        self.assertIn('Remote printer maintenance', data)

    def test_separate_export_buttons_and_select_all_are_in_existing_filter_panel(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('maintenance_logs'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('id="mlSelectAll"', html)
        self.assertIn('js-ml-row-select', html)
        self.assertIn('Export Excel', html)
        self.assertIn('Export PDF', html)
        self.assertNotIn('class="ml-export"', html)

    def test_excel_export_selected_rows_only(self):
        from openpyxl import load_workbook
        self.client.force_login(self.admin)
        response = self.client.get(reverse('maintenance_logs_export'), {
            'format': 'excel', 'selected': [str(self.planned.pk), str(self.completed.pk)]
        })
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.content), read_only=True).active
        data = ' '.join(str(c.value or '') for row in sheet.iter_rows() for c in row)
        self.assertIn('Routine cleaning', data)
        self.assertIn('Finished', data)
        self.assertNotIn('Remote printer maintenance', data)
        self.assertNotIn('Repair', data)

    def test_selected_export_cannot_access_other_laboratories(self):
        from openpyxl import load_workbook
        self.client.force_login(self.incharge)
        response = self.client.get(reverse('maintenance_logs_export'), {
            'format': 'excel', 'selected': [str(self.remote.pk), str(self.planned.pk)]
        })
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.content), read_only=True).active
        data = ' '.join(str(c.value or '') for row in sheet.iter_rows() for c in row)
        self.assertIn('Routine cleaning', data)
        self.assertNotIn('Remote printer maintenance', data)

    def test_invalid_selected_identifier_rejected(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('maintenance_logs_export'), {
            'format': 'pdf', 'selected': 'bad-id'
        })
        self.assertEqual(response.status_code, 400)

    def test_selected_export_also_respects_applied_filters(self):
        from openpyxl import load_workbook
        self.client.force_login(self.admin)
        response = self.client.get(reverse('maintenance_logs_export'), {
            'format': 'excel', 'q': 'Routine',
            'selected': [str(self.planned.pk), str(self.active.pk)],
        })
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.content), read_only=True).active
        data = ' '.join(str(c.value or '') for row in sheet.iter_rows() for c in row)
        self.assertIn('Routine cleaning', data)
        self.assertNotIn('Repair', data)


class MaintenanceBulkDeleteTests(MaintenanceLogActionsTests):
    """Bulk action reuses maintenance selection and never removes active history."""

    def test_bulk_button_in_filter_area_and_hidden_until_selected(self):
        self.client.force_login(self.admin)
        html = self.client.get(reverse('maintenance_logs')).content.decode()
        self.assertIn('id="mlDeleteSelected"', html)
        self.assertIn('ml-bulk-delete', html)
        self.assertIn('id="mlSelectAll"', html)
        self.assertIn('id="mlBulkSelectedInputs"', html)

    def test_admin_bulk_deletes_only_selected_scheduled(self):
        self.client.force_login(self.admin)
        extra = MaintenanceLog.objects.create(
            equipment=self.item1, maintenance_date=timezone.localdate(), problem='Extra planned')
        response = self.client.post(reverse('maintenance_logs_bulk_delete'), {
            'selected': [str(self.planned.pk), str(extra.pk)],
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(MaintenanceLog.objects.filter(pk__in=[self.planned.pk, extra.pk]).exists())
        self.assertTrue(MaintenanceLog.objects.filter(pk=self.active.pk).exists())
        self.assertTrue(InventoryItem.objects.filter(pk=self.item1.pk).exists())
        self.assertEqual(ActivityLog.objects.filter(
            target_identifier__in=[f'maintenance:{self.planned.pk}', f'maintenance:{extra.pk}']
        ).count(), 2)

    def test_mixed_selection_does_not_delete_anything(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('maintenance_logs_bulk_delete'), {
            'selected': [str(self.planned.pk), str(self.completed.pk)]})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(MaintenanceLog.objects.filter(pk=self.planned.pk).exists())
        self.assertTrue(MaintenanceLog.objects.filter(pk=self.completed.pk).exists())

    def test_non_admin_forbidden(self):
        self.client.force_login(self.incharge)
        response = self.client.post(reverse('maintenance_logs_bulk_delete'), {
            'selected': [str(self.planned.pk)]})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(MaintenanceLog.objects.filter(pk=self.planned.pk).exists())

    def test_bulk_requires_post_and_valid_selection(self):
        self.client.force_login(self.admin)
        url = reverse('maintenance_logs_bulk_delete')
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {'selected': ['invalid']}).status_code, 400)
        self.assertEqual(self.client.post(url, {'selected': []}).status_code, 400)
        self.assertTrue(MaintenanceLog.objects.filter(pk=self.planned.pk).exists())

    def test_unknown_identifier_prevents_partial_deletion(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(reverse('maintenance_logs_bulk_delete'), {
            'selected': [str(self.planned.pk), '999999999']
        }).status_code, 400)
        self.assertTrue(MaintenanceLog.objects.filter(pk=self.planned.pk).exists())
