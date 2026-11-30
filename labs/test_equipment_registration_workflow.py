"""Run: python manage.py test labs.test_equipment_registration_workflow"""
from datetime import time, timedelta
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from labs.models import Lab, InventoryItem, MaintenanceLog
from issues.models import Issue


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class EquipmentRegistrationWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Registration Lab', opening_time=time(7), closing_time=time(21))
        cls.other_lab = Lab.objects.create(name='Another Registration Lab', opening_time=time(7), closing_time=time(21))
        create = get_user_model().objects.create_user
        cls.admin = create(email='registration-admin@example.test', password='testpassword', role='admin', email_verified=True)
        cls.incharge = create(email='registration-ic@example.test', password='testpassword', role='incharge', assigned_lab=cls.lab, email_verified=True)
        cls.other_incharge = create(email='other-ic@example.test', password='testpassword', role='incharge', assigned_lab=cls.other_lab, email_verified=True)
        cls.instructor = create(email='registration-instructor@example.test', password='testpassword', role='instructor', email_verified=True)

    def setUp(self):
        self.client.force_login(self.admin)

    def payload(self, tag='MON-REG-1', condition='good', **more):
        data = {'asset_type':'monitor','asset_tag':tag,'name':'Test monitor','lab':str(self.lab.pk),
                'quantity':'1','condition':condition,'registration_token':tag}
        data.update(more)
        return data

    def test_good_creates_only_equipment(self):
        response=self.client.post(reverse('inventory_create'),self.payload())
        self.assertEqual(response.status_code,302)
        item=InventoryItem.objects.get(asset_tag='MON-REG-1')
        self.assertEqual((item.condition,item.status),('good','in_service'))
        self.assertFalse(MaintenanceLog.objects.filter(equipment=item).exists())
        self.assertFalse(Issue.objects.filter(asset=item).exists())

    def test_fair_now_creates_linked_started_maintenance(self):
        response=self.client.post(reverse('inventory_create'),self.payload(condition='fair',
           maintenance_date=str(timezone.localdate()),maintenance_problem='Display flickers',
           maintenance_technician=str(self.incharge.pk),maintenance_start_now='on'))
        self.assertEqual(response.status_code,302)
        item=InventoryItem.objects.get(asset_tag='MON-REG-1')
        task=MaintenanceLog.objects.get(equipment=item)
        self.assertEqual(item.status,'under_maintenance')
        self.assertEqual(task.assigned_technician,self.incharge)
        self.assertEqual(task.state,'in_progress')

    def test_fair_future_creates_scheduled_maintenance_without_starting(self):
        response=self.client.post(reverse('inventory_create'),self.payload(condition='fair',
            maintenance_date=str(timezone.localdate()+timedelta(days=3)),
            maintenance_problem='Preventive check'))
        self.assertEqual(response.status_code,302)
        item=InventoryItem.objects.get(asset_tag='MON-REG-1')
        self.assertEqual(item.status,'in_service')
        self.assertEqual(MaintenanceLog.objects.get(equipment=item).state,'scheduled')

    def test_damaged_creates_linked_issue(self):
        response=self.client.post(reverse('inventory_create'),self.payload(condition='damaged',
            issue_title='Screen is broken',issue_description='Cracked display',
            issue_type='hardware',issue_priority='high', issue_status='open',issue_assigned_to=str(self.incharge.pk)))
        self.assertEqual(response.status_code,302)
        item=InventoryItem.objects.get(asset_tag='MON-REG-1')
        issue=Issue.objects.get(asset=item)
        self.assertEqual((item.condition,item.status),('damaged','has_issue'))
        self.assertEqual((issue.lab,issue.assigned_technician),(self.lab,self.incharge))

    def test_cannot_mark_new_damaged_report_resolved_without_verification(self):
        response = self.client.post(reverse('inventory_create'), self.payload(condition='damaged',
            issue_title='Damaged monitor', issue_description='Cracked panel', issue_type='hardware',
            issue_priority='high', issue_status='resolved', issue_assigned_to=str(self.incharge.pk)))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(InventoryItem.objects.exists())
        self.assertFalse(Issue.objects.exists())

    def test_missing_substep_keeps_inventory_empty(self):
        response=self.client.post(reverse('inventory_create'),self.payload(condition='damaged'))
        self.assertEqual(response.status_code,200)
        self.assertContains(response,'Complete the required maintenance or issue details')
        self.assertFalse(InventoryItem.objects.filter(asset_tag='MON-REG-1').exists())
        self.assertFalse(Issue.objects.exists())

    def test_wrong_lab_technician_rejected_atomically(self):
        response=self.client.post(reverse('inventory_create'),self.payload(condition='fair',
            maintenance_date=str(timezone.localdate()), maintenance_problem='Loose connection',
            maintenance_technician=str(self.other_incharge.pk)))
        self.assertEqual(response.status_code,200)
        self.assertFalse(InventoryItem.objects.filter(asset_tag='MON-REG-1').exists())
        self.assertFalse(MaintenanceLog.objects.exists())

    def test_double_submit_token_does_not_duplicate_bulk(self):
        data=self.payload(tag='bulk-registration-1',asset_type='other',asset_tag='',quantity='5',name='Network cables')
        first=self.client.post(reverse('inventory_create'),data)
        self.assertEqual(first.status_code,302)
        second=self.client.post(reverse('inventory_create'),data)
        self.assertEqual(second.status_code,200)
        self.assertEqual(InventoryItem.objects.filter(name='Network cables').count(),1)

    def test_edit_form_does_not_require_conditional_steps(self):
        existing=InventoryItem.objects.create(asset_type='monitor',asset_tag='EDIT-REG-1',name='Monitor',
             category='Monitor',quantity=1,condition='good',lab=self.lab)
        response=self.client.post(reverse('inventory_update',args=[existing.pk]),self.payload(
            tag='EDIT-REG-1',condition='fair'))
        self.assertEqual(response.status_code,302)
        existing.refresh_from_db()
        self.assertEqual(existing.condition,'fair')
        self.assertFalse(MaintenanceLog.objects.filter(equipment=existing).exists())
