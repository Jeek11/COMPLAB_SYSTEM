"""PC agent shared-secret checks and the rotation window (labs/agent_auth.py)."""
import json
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from django.test import TestCase, override_settings
from django.urls import reverse

from labs.agent_auth import is_valid_agent_secret
from labs.models import Lab, PC

NEW, OLD = 'new-secret-value', 'old-secret-value'


def ok_response():
    class R:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    return R()


class SecretCheckTests(TestCase):
    @override_settings(PC_AGENT_SHARED_SECRET=NEW, PC_AGENT_PREVIOUS_SECRETS=[])
    def test_default_single_secret_behaviour(self):
        self.assertTrue(is_valid_agent_secret(NEW))
        for bad in (OLD, '', None, 123, NEW + ' ', NEW.upper()):
            self.assertFalse(is_valid_agent_secret(bad), bad)

    @override_settings(PC_AGENT_SHARED_SECRET='', PC_AGENT_PREVIOUS_SECRETS=[OLD])
    def test_no_current_secret_accepts_nothing(self):
        self.assertFalse(is_valid_agent_secret(OLD))
        self.assertFalse(is_valid_agent_secret(''))

    @override_settings(PC_AGENT_SHARED_SECRET=NEW, PC_AGENT_PREVIOUS_SECRETS=[OLD])
    def test_rotation_window_accepts_old_and_new(self):
        self.assertTrue(is_valid_agent_secret(NEW))
        self.assertTrue(is_valid_agent_secret(OLD))
        self.assertFalse(is_valid_agent_secret('something-else'))


class InboundEndpointTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pc = PC.objects.create(lab=Lab.objects.create(name='Rot Lab'), pc_id='ROT-1', ip_address='10.7.0.1')

    def info(self, secret):
        return self.client.get(reverse('pc_agent_info_api'), {'secret': secret}, REMOTE_ADDR='10.7.0.1').status_code

    def heartbeat(self, secret):
        return self.client.post(reverse('pc_agent_heartbeat_api'), data=json.dumps({'secret': secret}),
                                content_type='application/json', REMOTE_ADDR='10.7.0.1').status_code

    @override_settings(PC_AGENT_SHARED_SECRET=NEW, PC_AGENT_PREVIOUS_SECRETS=[])
    def test_old_secret_refused_without_rotation_window(self):
        self.assertEqual(self.info(OLD), 403)
        self.assertEqual(self.heartbeat(OLD), 403)
        self.assertEqual(self.info(NEW), 200)
        self.assertEqual(self.heartbeat(NEW), 200)

    @override_settings(PC_AGENT_SHARED_SECRET=NEW, PC_AGENT_PREVIOUS_SECRETS=[OLD])
    def test_not_yet_updated_agent_keeps_working_during_rotation(self):
        self.assertEqual(self.info(OLD), 200)
        self.assertEqual(self.heartbeat(OLD), 200)
        self.assertEqual(self.info('wrong'), 403)


class OutboundCommandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pc = PC.objects.create(lab=Lab.objects.create(name='Out Lab'), pc_id='OUT-1', ip_address='192.0.2.9')

    @staticmethod
    def sent_secrets(urlopen):
        return [json.loads(call.args[0].data)['secret'] for call in urlopen.call_args_list]

    @override_settings(PC_AGENT_SHARED_SECRET=NEW, PC_AGENT_PREVIOUS_SECRETS=[])
    @patch('urllib.request.urlopen')
    def test_default_sends_current_secret_once(self, urlopen):
        from labs.network import lock_pc, unlock_pc
        urlopen.return_value = ok_response()
        self.assertTrue(unlock_pc(self.pc)[0])
        self.assertTrue(lock_pc(self.pc)[0])
        self.assertEqual(self.sent_secrets(urlopen), [NEW, NEW])

    @override_settings(PC_AGENT_SHARED_SECRET=NEW, PC_AGENT_PREVIOUS_SECRETS=[])
    @patch('urllib.request.urlopen')
    def test_rejected_secret_without_window_reports_mismatch(self, urlopen):
        from labs.network import unlock_pc
        urlopen.side_effect = HTTPError('u', 403, 'forbidden', None, None)
        success, message = unlock_pc(self.pc)
        self.assertFalse(success)
        self.assertIn('PC_AGENT_SHARED_SECRET', message)
        self.assertEqual(urlopen.call_count, 1)

    @override_settings(PC_AGENT_SHARED_SECRET=NEW, PC_AGENT_PREVIOUS_SECRETS=[OLD])
    @patch('urllib.request.urlopen')
    def test_not_yet_updated_agent_gets_old_secret_after_403(self, urlopen):
        from labs.network import send_override_warning, unlock_pc
        urlopen.side_effect = [HTTPError('u', 403, 'forbidden', None, None), ok_response(),
                               HTTPError('u', 403, 'forbidden', None, None), ok_response()]
        self.assertTrue(unlock_pc(self.pc)[0])
        self.assertTrue(send_override_warning(self.pc, 30, 'Admin')[0])
        self.assertEqual(self.sent_secrets(urlopen), [NEW, OLD, NEW, OLD])

    @override_settings(PC_AGENT_SHARED_SECRET=NEW, PC_AGENT_PREVIOUS_SECRETS=[OLD])
    @patch('urllib.request.urlopen')
    def test_other_errors_are_not_retried(self, urlopen):
        from labs.network import unlock_pc
        urlopen.side_effect = URLError('connection refused')
        success, message = unlock_pc(self.pc)
        self.assertFalse(success)
        self.assertIn('Could not reach agent', message)
        self.assertEqual(urlopen.call_count, 1)
