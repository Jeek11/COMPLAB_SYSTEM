# Retired Inventory details remain visible and cannot be edited through URLs.
from datetime import time
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from labs.models import AssetMovement, InventoryItem, Lab, PC

class RetiredEquipmentReadOnlyTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Retired Test Lab', opening_time=time(7), closing_time=time(21))
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC-R01')
        self.admin = get_user_model().objects.create_user(email='retired-readonly@example.test', password='pw-12345678', role='admin', email_verified=True)
        self.item = InventoryItem.objects.create(lab=self.lab, name='Old keyboard', category='Keyboard', asset_type='keyboard', asset_tag='KB-RET-1', quantity=1, condition='damaged', status='retired', retirement_reason='End of life', retired_by=self.admin, retired_at=timezone.now())
        AssetMovement.objects.create(asset=self.item, kind='transfer', moved_on=timezone.localdate(), from_lab=self.lab, from_pc=self.pc, to_lab=self.lab, reason='Removed after retirement', actor=self.admin)
        self.client.force_login(self.admin)

    def test_retired_eye_view_shows_retirement_and_history(self):
        r=self.client.get(reverse('inventory_detail',args=[self.item.pk]), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code,200)
        body=r.content.decode()
        self.assertIn('Retirement summary',body)
        self.assertIn('End of life',body)
        self.assertIn('PC-R01',body)
        self.assertIn('Transfers and replacements',body)
        self.assertNotIn('Edit equipment',body)
        self.assertNotIn('Update status',body)
        self.assertNotIn('Replace Equipment',body)

    def test_retired_edit_get_post_and_status_post_forbidden(self):
        edit=reverse('inventory_update',args=[self.item.pk])
        status=reverse('inventory_status_update',args=[self.item.pk])
        self.assertEqual(self.client.get(edit).status_code,403)
        self.assertEqual(self.client.post(edit,{}).status_code,403)
        self.assertEqual(self.client.post(status,{'status':'in_service'}).status_code,403)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status,'retired')
        self.assertEqual(self.item.retirement_reason,'End of life')

    def test_active_assets_keep_edit_access(self):
        self.item.status='in_service'
        self.item.condition='good'
        self.item.save(update_fields=['status','condition'])
        self.assertEqual(self.client.get(reverse('inventory_update',args=[self.item.pk])).status_code,200)
