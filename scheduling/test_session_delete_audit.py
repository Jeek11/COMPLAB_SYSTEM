"""Audit trail for removing a session from the official schedule
(scheduling.views.delete_session)."""
from datetime import time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from labs.models import Lab
from scheduling.models import ClassRoster, Session, SessionCheckIn

User = get_user_model()


class SessionDeleteAuditTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Audit Lab', opening_time=time(7), closing_time=time(21))
        cls.incharge = User.objects.create_user(
            email='audit-inch@example.test', password='x', role='incharge', email_verified=True,
            first_name='Ina', last_name='Charge', assigned_lab=cls.lab)
        cls.admin = User.objects.create_user(
            email='audit-admin@example.test', password='x', role='admin', email_verified=True)
        cls.instructor = User.objects.create_user(
            email='audit-inst@example.test', password='x', role='instructor', email_verified=True)
        cls.roster = ClassRoster.objects.create(course_code='AUD1', subject='Audit', lab=cls.lab)

    def setUp(self):
        self.session = Session.objects.create(
            lab=self.lab, roster=self.roster, requester_type='instructor',
            requester_name='Secret Person', requester_id_number='ID-99887',
            reservation_code='ZXQ987', subject='Networking',
            date=timezone.localdate() + timedelta(days=1), start_time=time(9), end_time=time(10))
        SessionCheckIn.objects.create(session=self.session, id_number='S-1')
        self.url = reverse('session_delete', args=[self.session.pk])

    def test_staff_delete_writes_one_audit_entry_with_context(self):
        self.client.force_login(self.incharge)
        pk = self.session.pk
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Session.objects.filter(pk=pk).exists())  # existing behaviour kept
        entry = ActivityLog.objects.get(action='session_delete')
        self.assertEqual(entry.actor, self.incharge)
        self.assertEqual(entry.target_identifier, f'Session #{pk}')
        self.assertIsNotNone(entry.created_at)
        for expected in ('Networking', 'Audit Lab', '09:00-10:00', 'roster "AUD1', '1 check-in(s)',
                         'audit-inch@example.test'):
            self.assertIn(expected, entry.details)
        # Sensitive values are never written to the log.
        for secret in ('ZXQ987', 'ID-99887', 'Secret Person'):
            self.assertNotIn(secret, entry.details)
            self.assertNotIn(secret, entry.target_identifier)

    def test_entry_survives_and_shows_in_log_history(self):
        self.client.force_login(self.incharge)
        self.client.post(self.url)
        self.client.force_login(self.admin)
        response = self.client.get(reverse('log_history'), {'action': 'session_delete'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'Session #{self.session.pk}')
        self.assertContains(response, 'Scheduled Session Deleted')

    def test_unauthorised_or_get_requests_delete_nothing_and_log_nothing(self):
        self.client.post(self.url)  # anonymous
        self.client.force_login(self.instructor)
        self.client.post(self.url)
        self.client.force_login(self.incharge)
        self.client.get(self.url)  # GET never deletes
        self.assertTrue(Session.objects.filter(pk=self.session.pk).exists())
        self.assertFalse(ActivityLog.objects.filter(action='session_delete').exists())

    def test_failed_audit_write_keeps_the_session(self):
        self.client.force_login(self.incharge)
        with patch('accounts.models.ActivityLog.objects.create', side_effect=RuntimeError('db down')):
            with self.assertRaises(RuntimeError):
                self.client.post(self.url)
        self.assertTrue(Session.objects.filter(pk=self.session.pk).exists())

    def test_failed_delete_leaves_no_orphan_audit_entry(self):
        self.client.force_login(self.incharge)
        with patch.object(Session, 'delete', side_effect=RuntimeError('locked')):
            with self.assertRaises(RuntimeError):
                self.client.post(self.url)
        self.assertFalse(ActivityLog.objects.filter(action='session_delete').exists())
        self.assertTrue(Session.objects.filter(pk=self.session.pk).exists())
