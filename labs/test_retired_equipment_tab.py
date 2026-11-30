from datetime import time
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from labs.models import Lab, InventoryItem

class RetiredEquipmentTabTests(TestCase):
    def setUp(self):
        self.lab=Lab.objects.create(name='Retired List Lab', opening_time=time(7), closing_time=time(21))
        self.admin=get_user_model().objects.create_user(email='retired-list@example.test',password='test12345!',role='admin',email_verified=True)
        self.retired=InventoryItem.objects.create(lab=self.lab,name='Old keyboard',category='Keyboard',asset_type='keyboard',asset_tag='RT-KB-1',quantity=1,condition='damaged',status='retired',retirement_reason='End of life',retired_at=timezone.now())
        self.active=InventoryItem.objects.create(lab=self.lab,name='New keyboard',category='Keyboard',asset_type='keyboard',asset_tag='RT-KB-2',quantity=1,condition='good',status='in_service')
        self.client.force_login(self.admin)

    def test_tab_lists_retired_only_and_eye_link(self):
        response=self.client.get(reverse('inventory_retired'))
        self.assertEqual(response.status_code,200)
        self.assertContains(response,'RT-KB-1')
        self.assertNotContains(response,'RT-KB-2')
        self.assertContains(response,reverse('inventory_detail',args=[self.retired.pk]))
        self.assertNotContains(response,'Replace Equipment')
        self.assertNotContains(response,'Edit equipment')

    def test_filter_and_summary_card(self):
        self.assertContains(self.client.get(reverse('inventory_retired')+'?q=RT-KB-1&type=keyboard'),'RT-KB-1')
        self.assertNotContains(self.client.get(reverse('inventory_retired')+'?q=nonexistent'),'RT-KB-1')
        r=self.client.get(reverse('inventory'))
        self.assertContains(r,reverse('inventory_retired'))
        self.assertContains(r,'Retired Equipment')

    def test_retired_assets_still_not_mutated(self):
        self.client.get(reverse('inventory_retired'))
        self.retired.refresh_from_db()
        self.assertEqual(self.retired.status,'retired')
