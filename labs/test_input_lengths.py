"""Length validation for inputs that reach size-limited columns.

MariaDB currently runs WITHOUT strict mode, so over-long values are silently
cut. These tests switch strict mode on for the TEST connection only (the
production configuration is untouched) to prove each path either refuses
the input with a clear message or stores it cut to the column size — and
never raises a database error if strict mode is enabled later.
"""
import json
from datetime import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DataError, connection, transaction
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import ActivityLog
from labs.models import Lab, PC
from notifications.models import Notification
from scheduling.models import SessionCheckIn

User = get_user_model()
SECRET = 'length-test-secret'


@override_settings(PC_AGENT_SHARED_SECRET=SECRET)
class StrictModeInputLengthTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Length Lab', opening_time=time(0), closing_time=time(23, 59))
        cls.pc = PC.objects.create(lab=cls.lab, pc_id='LEN-01', ip_address='10.9.8.7', status='online')
        cls.incharge = User.objects.create_user(
            email='len-inch@example.test', password='x', role='incharge',
            email_verified=True, assigned_lab=cls.lab)

    def setUp(self):
        with connection.cursor() as cursor:
            cursor.execute('SELECT @@SESSION.sql_mode')
            original = cursor.fetchone()[0]
            cursor.execute("SET SESSION sql_mode = 'STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION'")

        def restore():
            with connection.cursor() as cursor:
                cursor.execute('SET SESSION sql_mode = %s', [original])
        self.addCleanup(restore)

    def test_strict_mode_is_really_active_for_these_tests(self):
        with self.assertRaises(DataError), transaction.atomic():
            PC.objects.create(lab=self.lab, pc_id='X' * 11)  # pc_id max_length=10

    # -- lab PC lock screen (agent API): interactive, so refuse clearly --
    def _agent_login(self, id_number):
        return self.client.post(
            reverse('pc_agent_login_api'),
            data=json.dumps({'secret': SECRET, 'id_number': id_number, 'reservation_code': 'NOPE12'}),
            content_type='application/json', REMOTE_ADDR='10.9.8.7',
        ).json()

    def test_agent_login_refuses_over_long_id_number(self):
        result = self._agent_login('9' * 51)
        self.assertFalse(result['ok'])
        self.assertIn('too long', result['error'])
        self.assertFalse(SessionCheckIn.objects.exists())

    def test_agent_login_still_accepts_a_50_character_id_number(self):
        result = self._agent_login('9' * 50)
        self.assertFalse(result['ok'])
        self.assertNotIn('too long', result['error'])  # normal "no reservation" answer

    # -- offline Manual Unlock report: already happened, so never refused --
    def test_offline_unlock_report_with_long_name_is_stored_cut_not_lost(self):
        long_name = 'Guest ' + 'N' * 300
        response = self.client.post(
            reverse('manual_unlock_log_api'),
            data=json.dumps({'secret': SECRET, 'pc_ip': '10.9.8.7', 'guest_name': long_name,
                             'incharge_name': 'In Charge'}),
            content_type='application/json', REMOTE_ADDR='10.9.8.7',  # sent by the PC itself
        )
        self.assertEqual(response.json(), {'ok': True})
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.current_guest_name, long_name[:150])
        self.assertEqual(SessionCheckIn.objects.get().guest_name, long_name[:150])
        entry = ActivityLog.objects.get(action='pc_unlock')
        self.assertIn(long_name, entry.details)  # full text kept in the audit details

    # -- web Manual Unlock form: interactive, so refuse clearly --
    def test_manual_unlock_form_refuses_name_over_150_characters(self):
        self.client.force_login(self.incharge)
        with patch('labs.network.unlock_pc', return_value=(True, 'ok')) as unlock:
            response = self.client.post(reverse('manual_unlock'), {
                'pc': self.pc.pk, 'lab': self.lab.pk, 'guest_name': 'G' * 151, 'duration_minutes': 30,
            }, follow=True)
        self.assertFalse(unlock.called)
        self.assertContains(response, 'too long')
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'online')

    def test_manual_unlock_form_accepts_a_150_character_name(self):
        self.client.force_login(self.incharge)
        with patch('labs.network.unlock_pc', return_value=(True, 'ok')):
            self.client.post(reverse('manual_unlock'), {
                'pc': self.pc.pk, 'lab': self.lab.pk, 'guest_name': 'G' * 150, 'duration_minutes': 30,
            })
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.current_guest_name, 'G' * 150)

    # -- system-generated audit entries and notifications --
    def test_activity_log_with_long_identifier_saves(self):
        entry = ActivityLog.objects.create(action='register', target_identifier='e' * 300)
        entry.refresh_from_db()
        self.assertEqual(entry.target_identifier, 'e' * 150)

    def test_notification_with_long_title_saves(self):
        note = Notification.objects.create(user=self.incharge, title='T' * 260)
        note.refresh_from_db()
        self.assertEqual(note.title, 'T' * 200)
        short = Notification.objects.create(user=self.incharge, title='Normal title')
        self.assertEqual(short.title, 'Normal title')
