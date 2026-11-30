"""Regression tests for browser timed override/manual unlock and Edge expiry."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from labs.access_expiry import DURATION_CHOICES, get_duration_minutes, expire_timed_pc_access
from labs.models import Lab, PC


class TimedAccessTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Timed Access Lab')
        self.pc = PC.objects.create(lab=self.lab, pc_id='T-01', ip_address='192.0.2.44', status='online')
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(email='qa-timed-admin@example.invalid', password='test', role='admin', email_verified=True)
        self.student = user_model.objects.create_user(email='qa-timed-student@example.invalid', password='test', role='student', id_number='123456', email_verified=True)
        self.client.force_login(self.admin)

    def test_duration_whitelist(self):
        self.assertEqual(get_duration_minutes('60'), 60)
        for minutes, _ in DURATION_CHOICES:
            self.assertEqual(get_duration_minutes(str(minutes)), minutes)
        for wrong in (None, '', '-1', '0', '1', '100', '999999', '1.5', True):
            with self.assertRaises(ValueError):
                get_duration_minutes(wrong)

    def test_both_forms_display_duration_selector(self):
        for view in ('manual_unlock', 'override_checkin'):
            response = self.client.get(reverse(view) + f'?lab={self.lab.pk}')
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'name="duration_minutes"')
            self.assertContains(response, '8 hours')

    @patch('urllib.request.urlopen')
    def test_network_timed_unlock_uses_dedicated_route(self, urlopen):
        from labs.network import unlock_pc
        from json import loads
        r = urlopen.return_value.__enter__.return_value
        r.status = 200
        result, _ = unlock_pc(self.pc, duration_minutes=60)
        self.assertTrue(result)
        req = urlopen.call_args.args[0]
        self.assertEqual(req.full_url, 'http://192.0.2.44:5555/unlock-timed')
        self.assertEqual(loads(req.data)['duration_minutes'], 60)

    @patch('urllib.request.urlopen')
    def test_old_agent_cannot_accept_timed_unlock(self, urlopen):
        from labs.network import unlock_pc
        from urllib.error import HTTPError
        urlopen.side_effect = HTTPError('http://192.0.2.44:5555/unlock-timed', 404, 'not found', None, None)
        success, message = unlock_pc(self.pc, duration_minutes=60)
        self.assertFalse(success)
        self.assertIn('Agent needs an update', message)

    @patch('labs.network.supports_timed_unlock', return_value=False)
    @patch('labs.network.send_override_warning')
    def test_old_agent_does_not_interrupt_occupied_pc(self, warning, supports):
        self.pc.status = 'in_use'
        self.pc.current_user = self.student
        self.pc.save()
        response = self.client.post(reverse('override_checkin'), {
            'lab': self.lab.pk, 'pc': self.pc.pk,
            'student_id': self.student.pk, 'confirm_override': '1',
            'duration_minutes': '60',
        })
        # Use a registered instructor (not an admin) so account check passes.
        self.assertEqual(response.status_code, 302)
        warning.assert_not_called()
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'in_use')

    @patch('labs.network.unlock_pc', return_value=(True, 'sent'))
    def test_guest_unlock_records_expiration(self, unlock):
        start = timezone.now()
        response = self.client.post(reverse('manual_unlock'), {
            'lab': self.lab.pk, 'pc': self.pc.pk, 'guest_name': 'Juan Dela Cruz', 'duration_minutes': '120',
        })
        self.assertEqual(response.status_code, 302)
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.current_guest_name, 'Juan Dela Cruz')
        self.assertTrue(start + timedelta(minutes=119) < self.pc.manual_access_expires_at < timezone.now() + timedelta(minutes=121))
        unlock.assert_called_once()
        self.assertEqual(unlock.call_args.kwargs['duration_minutes'], 120)

    @patch('labs.network.unlock_pc', return_value=(True, 'sent'))
    def test_override_records_expiration(self, unlock):
        response = self.client.post(reverse('override_checkin'), {
            'lab': self.lab.pk, 'pc': self.pc.pk, 'student_id': self.student.pk, 'confirm_override': 1,
            'duration_minutes': '30',
        })
        self.assertEqual(response.status_code, 302)
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.current_user, self.student)
        self.assertTrue(self.pc.current_login_via_override)
        self.assertTrue(timezone.now() + timedelta(minutes=29) < self.pc.manual_access_expires_at < timezone.now() + timedelta(minutes=31))
        unlock.assert_called_once()
        self.assertEqual(unlock.call_args.kwargs['duration_minutes'], 30)

    @patch('labs.network.unlock_pc', return_value=(True, 'sent'))
    def test_invalid_duration_refuses_unlock(self, unlock):
        response = self.client.post(reverse('manual_unlock'), {
            'lab': self.lab.pk, 'pc': self.pc.pk, 'guest_name': 'Juan', 'duration_minutes': '6000',
        })
        self.assertEqual(response.status_code, 302)
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'online')
        unlock.assert_not_called()

    @patch('labs.network.unlock_pc', return_value=(False, 'agent unavailable'))
    def test_failed_agent_unlock_does_not_mark_in_use(self, unlock):
        self.client.post(reverse('manual_unlock'), {
            'lab': self.lab.pk, 'pc': self.pc.pk, 'guest_name': 'Juan', 'duration_minutes': '60',
        })
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'online')
        self.assertIsNone(self.pc.manual_access_expires_at)

    @patch('labs.network.lock_pc', return_value=(False, 'offline'))
    def test_expiry_does_not_free_pc_without_lock_ack(self, lock):
        self.pc.status = 'in_use'
        self.pc.current_guest_name = 'Juan'
        self.pc.manual_access_expires_at = timezone.now() - timedelta(seconds=1)
        self.pc.save()
        self.assertEqual(expire_timed_pc_access(), 0)
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'in_use')
        self.assertIsNotNone(self.pc.manual_access_expires_at)
        lock.assert_called_once()

    @patch('labs.network.lock_pc', return_value=(True, 'sent'))
    def test_expiry_sends_lock_and_clears_state(self, lock):
        self.pc.status = 'in_use'
        self.pc.current_guest_name = 'Juan'
        self.pc.manual_access_expires_at = timezone.now() - timedelta(seconds=1)
        self.pc.save()
        self.assertEqual(expire_timed_pc_access(), 1)
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'online')
        self.assertEqual(self.pc.current_guest_name, '')
        self.assertIsNone(self.pc.manual_access_expires_at)
        lock.assert_called_once()
