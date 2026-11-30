"""Security regression tests for PC control endpoints.

1. A Lab In-Charge with an assigned lab can only list, unlock, override,
   edit and see the live status of PCs in that lab (server-side checks).
   Admins, and the In-Charge's own lab, keep working.
2. The offline Manual Unlock report identifies the PC from the trusted
   agent identity (sender address / registered lab+PC name), never from a
   bare IP in the request body, so one PC cannot report for another.
"""
import json
from datetime import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import ActivityLog
from labs.models import Lab, PC

User = get_user_model()
SECRET = 'pc-control-test-secret'


class _Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab_a = Lab.objects.create(name='Ctl Lab A', opening_time=time(0), closing_time=time(23, 59))
        cls.lab_b = Lab.objects.create(name='Ctl Lab B', opening_time=time(0), closing_time=time(23, 59))
        cls.pc_a = PC.objects.create(lab=cls.lab_a, pc_id='CA-01', ip_address='10.1.0.11', status='online')
        cls.pc_b = PC.objects.create(lab=cls.lab_b, pc_id='CB-01', ip_address='10.2.0.11', status='online')
        cls.admin = User.objects.create_user(
            email='ctl-admin@example.test', password='x', role='admin', email_verified=True)
        cls.incharge_a = User.objects.create_user(
            email='ctl-inch-a@example.test', password='x', role='incharge',
            email_verified=True, assigned_lab=cls.lab_a)
        cls.student = User.objects.create_user(
            email=None, password=None, role='student', id_number='CTL-S1', first_name='Stu', last_name='Dent')


@patch('labs.network.send_override_warning', return_value=(True, 'ok'))
@patch('labs.network.unlock_pc', return_value=(True, 'ok'))
class CrossLabPcControlTests(_Base):
    def _unlock(self, pc):
        return self.client.post(reverse('manual_unlock'), {
            'pc': pc.pk, 'lab': pc.lab_id, 'guest_name': 'Walk In', 'duration_minutes': 30})

    def _override(self, pc):
        return self.client.post(reverse('override_checkin'), {
            'pc': pc.pk, 'lab': pc.lab_id, 'student_id': self.student.pk, 'duration_minutes': 30})

    def test_incharge_cannot_manual_unlock_other_lab_pc(self, unlock, _warn):
        self.client.force_login(self.incharge_a)
        self._unlock(self.pc_b)
        self.assertFalse(unlock.called)
        self.pc_b.refresh_from_db()
        self.assertEqual(self.pc_b.status, 'online')
        self.assertFalse(ActivityLog.objects.filter(pc=self.pc_b).exists())

    def test_incharge_can_manual_unlock_own_lab_pc(self, unlock, _warn):
        self.client.force_login(self.incharge_a)
        self._unlock(self.pc_a)
        self.assertTrue(unlock.called)
        self.pc_a.refresh_from_db()
        self.assertEqual(self.pc_a.status, 'in_use')

    def test_incharge_cannot_override_into_other_lab_pc(self, unlock, warn):
        self.client.force_login(self.incharge_a)
        self._override(self.pc_b)
        self.assertFalse(unlock.called)
        self.assertFalse(warn.called)
        self.pc_b.refresh_from_db()
        self.assertEqual(self.pc_b.status, 'online')
        self.assertIsNone(self.pc_b.current_user)

    def test_incharge_can_override_own_lab_pc(self, unlock, _warn):
        self.client.force_login(self.incharge_a)
        self._override(self.pc_a)
        self.assertTrue(unlock.called)
        self.pc_a.refresh_from_db()
        self.assertEqual(self.pc_a.current_user, self.student)

    def test_admin_can_still_control_any_lab(self, unlock, _warn):
        self.client.force_login(self.admin)
        self._unlock(self.pc_b)
        self.pc_b.refresh_from_db()
        self.assertEqual(self.pc_b.status, 'in_use')

    def test_pickers_do_not_list_other_lab_pcs(self, _unlock, _warn):
        PC.objects.filter(pk=self.pc_b.pk).update(status='in_use', current_user=self.student)
        self.client.force_login(self.incharge_a)
        for name in ('manual_unlock', 'override_checkin'):
            response = self.client.get(reverse(name), {'lab': self.lab_b.pk})
            self.assertEqual(response.status_code, 200)
            # A tampered ?lab=<other lab> is ignored: the In-Charge's own lab is
            # shown (updated when In-Charges were locked to their own lab).
            self.assertNotIn(self.pc_b, list(response.context.get('available_pcs', [])), name)
            self.assertEqual(list(response.context.get('busy_pcs', [])), [], name)
            self.assertNotContains(response, 'CB-01')
        own = self.client.get(reverse('manual_unlock'), {'lab': self.lab_a.pk})
        self.assertEqual(list(own.context['available_pcs']), [self.pc_a])

    def test_incharge_cannot_edit_other_lab_pc_status(self, _unlock, _warn):
        from issues.models import Issue
        self.client.force_login(self.incharge_a)
        # The manual PC Condition form was retired; its old address is gone.
        old = f'/labs/pc/{self.pc_b.pk}/update/'
        self.assertEqual(self.client.get(old).status_code, 404)
        self.assertEqual(self.client.post(old, {'condition': 'maintenance', 'reason': 'Fan noise'}).status_code, 404)
        # A PC is now restricted by a blocking report in Manage Issues, which
        # keeps the In-Charge to their own lab's PCs.
        post = {'title': 'Fan noise', 'description': 'Loud fan', 'issue_type': 'hardware', 'priority': 'high',
                'status': 'open', 'blocks_pc_use': 'yes', 'assigned_technician': self.incharge_a.pk}
        self.client.post(reverse('issue_create'), {**post, 'lab': self.lab_b.pk, 'pc': self.pc_b.pk})
        self.assertFalse(Issue.objects.filter(pc=self.pc_b).exists())
        self.pc_b.refresh_from_db()
        self.assertEqual((self.pc_b.status, self.pc_b.condition), ('online', ''))
        self.client.post(reverse('issue_create'), {**post, 'lab': self.lab_a.pk, 'pc': self.pc_a.pk})
        self.pc_a.refresh_from_db()
        self.assertEqual((self.pc_a.status, self.pc_a.condition), ('online', 'issue'))

    def test_live_status_api_only_returns_own_lab(self, _unlock, _warn):
        self.client.force_login(self.incharge_a)
        rows = self.client.get(reverse('pc_status_api')).json()['pcs']
        self.assertEqual({r['pc_id'] for r in rows}, {'CA-01'})
        self.client.force_login(self.admin)
        rows = self.client.get(reverse('pc_status_api')).json()['pcs']
        self.assertEqual({r['pc_id'] for r in rows}, {'CA-01', 'CB-01'})

    def test_power_and_release_actions_stay_lab_scoped(self, _unlock, _warn):
        self.client.force_login(self.incharge_a)
        with patch('labs.network.send_power_command', return_value=(True, 'ok'), create=True):
            for name in ('pc_shutdown', 'pc_restart', 'pc_lock', 'pc_force_release'):
                response = self.client.post(reverse(name, args=[self.pc_b.pk]))
                self.assertEqual(response.status_code, 403, name)


@override_settings(PC_AGENT_SHARED_SECRET=SECRET)
class OfflineUnlockReportIdentityTests(_Base):
    def report(self, sender_ip, **body):
        payload = {'secret': SECRET, 'guest_name': 'Offline Guest', 'incharge_name': 'In Charge', **body}
        return self.client.post(reverse('manual_unlock_log_api'), data=json.dumps(payload),
                                content_type='application/json', REMOTE_ADDR=sender_ip)

    def assert_untouched(self, pc):
        pc.refresh_from_db()
        self.assertEqual(pc.status, 'online')
        self.assertEqual(pc.current_guest_name, '')

    def test_pc_reporting_its_own_unlock_is_recorded(self):
        response = self.report('10.1.0.11', pc_ip='10.1.0.11')  # legacy body field, consistent
        self.assertEqual(response.json(), {'ok': True})
        self.pc_a.refresh_from_db()
        self.assertEqual((self.pc_a.status, self.pc_a.current_guest_name), ('in_use', 'Offline Guest'))

    def test_pc_reporting_by_registered_name_is_recorded(self):
        response = self.report('10.1.0.11', lab_name='Ctl Lab A', pc_id='CA-01')
        self.assertEqual(response.json(), {'ok': True})

    def test_pc_cannot_report_for_another_pc_via_body_ip(self):
        response = self.report('10.1.0.11', pc_ip='10.2.0.11')
        self.assertFalse(response.json()['ok'])
        self.assert_untouched(self.pc_b)

    def test_pc_cannot_report_for_another_pc_via_name(self):
        response = self.report('10.1.0.11', lab_name='Ctl Lab B', pc_id='CB-01')
        self.assertFalse(response.json()['ok'])
        self.assert_untouched(self.pc_b)

    def test_unregistered_device_cannot_report_with_only_a_body_ip(self):
        response = self.report('10.9.9.9', pc_ip='10.1.0.11')
        self.assertFalse(response.json()['ok'])
        self.assert_untouched(self.pc_a)

    def test_wrong_secret_is_refused(self):
        response = self.client.post(
            reverse('manual_unlock_log_api'),
            data=json.dumps({'secret': 'nope', 'guest_name': 'G', 'incharge_name': 'I'}),
            content_type='application/json', REMOTE_ADDR='10.1.0.11')
        self.assertEqual(response.status_code, 403)
        self.assert_untouched(self.pc_a)
