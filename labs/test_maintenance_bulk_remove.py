"""Regression tests: Maintenance Logs selection is removable from UI for all states.

These records are *hidden*, never destroyed; repair workflows remain intact.
"""
from datetime import time
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from labs.models import InventoryItem, Lab, MaintenanceLog

class MaintenanceBulkRemoveAllStatesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Maintenance removal test lab', opening_time=time(7), closing_time=time(21))
        cls.other_lab = Lab.objects.create(name='Other maintenance removal lab', opening_time=time(7), closing_time=time(21))
        User = get_user_model()
        cls.admin = User.objects.create_user(email='bulk-all-admin@test.local',password='pass12345678',role='admin',email_verified=True)
        cls.incharge = User.objects.create_user(email='bulk-all-ic@test.local',password='pass12345678',role='incharge',email_verified=True,assigned_lab=cls.lab)
        cls.item = InventoryItem.objects.create(lab=cls.lab, name='Keyboard',asset_type='keyboard',asset_tag='BULK-KB-01',quantity=1,condition='good')
        cls.other_item = InventoryItem.objects.create(lab=cls.other_lab,name='Monitor',asset_type='monitor',asset_tag='BULK-MON-02',quantity=1,condition='good')

    def setUp(self):
        today=timezone.localdate()
        self.scheduled=MaintenanceLog.objects.create(equipment=self.item,maintenance_date=today,problem='Scheduled test')
        self.active=MaintenanceLog.objects.create(equipment=self.item,maintenance_date=today,started_on=today,problem='Active test')
        self.fixed=MaintenanceLog.objects.create(equipment=self.item,maintenance_date=today,completed=True,outcome='fixed',problem='Fixed test')
        self.remote=MaintenanceLog.objects.create(equipment=self.other_item,maintenance_date=today,completed=True,outcome='fixed',problem='Other lab fixed test')

    def test_admin_can_remove_fixed_active_and_scheduled_from_visible_list(self):
        self.client.force_login(self.admin)
        ids=[self.scheduled.pk,self.active.pk,self.fixed.pk]
        response=self.client.post(reverse('maintenance_logs_bulk_remove'),{'selected':list(map(str,ids))})
        self.assertEqual(response.status_code,302)
        self.assertEqual(MaintenanceLog.objects.filter(pk__in=ids,maintenance_list_hidden=True).count(),3)
        self.assertEqual(MaintenanceLog.objects.filter(pk__in=ids).count(),3)
        self.assertContains(self.client.get(reverse('maintenance_logs')),'Other lab fixed test')
        self.assertNotContains(self.client.get(reverse('maintenance_logs')),'Fixed test')

    def test_incharge_cannot_remove_even_own_lab(self):
        self.client.force_login(self.incharge)
        response=self.client.post(reverse('maintenance_logs_bulk_remove'),{'selected':[str(self.fixed.pk)]})
        self.assertEqual(response.status_code,403)
        self.assertFalse(MaintenanceLog.objects.get(pk=self.fixed.pk).maintenance_list_hidden)

    def test_invalid_or_mixed_selection_rejected_atomically(self):
        self.client.force_login(self.admin)
        response=self.client.post(reverse('maintenance_logs_bulk_remove'),{'selected':[str(self.fixed.pk),'invalid']})
        self.assertEqual(response.status_code,400)
        self.assertFalse(MaintenanceLog.objects.get(pk=self.fixed.pk).maintenance_list_hidden)

    def test_get_cannot_remove(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('maintenance_logs_bulk_remove')).status_code,405)

    def test_list_and_excel_export_exclude_removed_records(self):
        from io import BytesIO
        from openpyxl import load_workbook
        self.client.force_login(self.admin)
        self.client.post(reverse('maintenance_logs_bulk_remove'),{'selected':[str(self.fixed.pk)]})
        html=self.client.get(reverse('maintenance_logs')).content.decode()
        self.assertNotIn('Fixed test',html)
        excel=self.client.get(reverse('maintenance_logs_export'),{'format':'excel'})
        sheet=load_workbook(BytesIO(excel.content),read_only=True).active
        content=' '.join(str(c.value or '') for row in sheet.iter_rows() for c in row)
        self.assertNotIn('Fixed test',content)
        self.assertIn('Active test',content)
