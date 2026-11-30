"""Tests for replacement links created from Add Equipment, not the removed Replace button."""
from datetime import time
from django.test import TestCase
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from labs.models import InventoryItem, AssetMovement, Lab, PC
from labs.replacement_registration import ReplacementRegistrationForm, record_replacement_registration

class ReplacementForRegistrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab=Lab.objects.create(name='Replacement Lab',opening_time=time(7),closing_time=time(20))
        cls.other_lab=Lab.objects.create(name='Other Replacement Lab',opening_time=time(7),closing_time=time(20))
        cls.pc=PC.objects.create(lab=cls.lab,pc_id='PC-R1')
        cls.admin=get_user_model().objects.create_user(email='replacement-form@test.local',password='test-password',role='admin',email_verified=True)

    def setUp(self):
        self.old=InventoryItem.objects.create(name='Old keyboard',category='Keyboard',asset_type='keyboard',asset_tag='KB-OLD',quantity=1,condition='damaged',status='retired',lab=self.lab)
        self.new=InventoryItem.objects.create(name='New keyboard',category='Keyboard',asset_type='keyboard',asset_tag='KB-NEW',quantity=1,condition='good',status='in_service',lab=self.lab,assigned_pc=self.pc)

    def test_link_preserves_retired_record_and_writes_both_history_rows(self):
        AssetMovement.objects.create(asset=self.old,kind='transfer',moved_on=timezone.localdate(),from_lab=self.lab,from_pc=self.pc,to_lab=self.lab,to_pc=None,reason='Retired',actor=self.admin)
        record_replacement_registration(self.new,self.old,self.admin)
        self.old.refresh_from_db()
        self.assertEqual(self.old.status,'retired')
        self.assertIsNone(self.old.assigned_pc_id)
        self.assertEqual(self.old.movements.filter(kind='replaced',related_asset=self.new).count(),1)
        self.assertEqual(self.new.movements.filter(kind='replacement',related_asset=self.old).count(),1)

    def test_reject_duplicate(self):
        record_replacement_registration(self.new,self.old,self.admin)
        with self.assertRaises(ValidationError):
            record_replacement_registration(self.new,self.old,self.admin)

    def test_reject_wrong_type(self):
        self.new.asset_type='monitor';self.new.save(update_fields=['asset_type'])
        with self.assertRaises(ValidationError):record_replacement_registration(self.new,self.old,self.admin)

    def test_reject_wrong_lab(self):
        self.new.lab=self.other_lab;self.new.save(update_fields=['lab'])
        with self.assertRaises(ValidationError):record_replacement_registration(self.new,self.old,self.admin)

    def test_reject_damaged_new_asset(self):
        self.new.condition='damaged';self.new.save(update_fields=['condition'])
        with self.assertRaises(ValidationError):record_replacement_registration(self.new,self.old,self.admin)

    def test_reject_wrong_pc(self):
        AssetMovement.objects.create(asset=self.old,kind='transfer',moved_on=timezone.localdate(),from_lab=self.lab,from_pc=self.pc,to_lab=self.lab,to_pc=None,reason='Retired',actor=self.admin)
        other_pc=PC.objects.create(lab=self.lab,pc_id='PC-R2')
        self.new.assigned_pc=other_pc;self.new.save(update_fields=['assigned_pc'])
        with self.assertRaises(ValidationError):record_replacement_registration(self.new,self.old,self.admin)
        self.assertFalse(AssetMovement.objects.filter(kind__in=('replaced','replacement')).exists())

    def test_unassigned_replacement_is_recorded_but_assignment_still_pending(self):
        # Registering it before it is installed is allowed; the workstation
        # stays restricted until it is assigned (labs.test_retirement_replacement).
        AssetMovement.objects.create(asset=self.old,kind='transfer',moved_on=timezone.localdate(),from_lab=self.lab,from_pc=self.pc,to_lab=self.lab,to_pc=None,reason='Retired',actor=self.admin)
        self.new.assigned_pc=None;self.new.save(update_fields=['assigned_pc'])
        record_replacement_registration(self.new,self.old,self.admin)
        self.assertEqual(self.old.movements.filter(kind='replaced',related_asset=self.new).count(),1)

    def test_form_renders_optional_replacement_for(self):
        form=ReplacementRegistrationForm()
        self.assertIn('replacement_for',form.fields)
        self.assertIn(self.old, list(form.fields['replacement_for'].queryset))
