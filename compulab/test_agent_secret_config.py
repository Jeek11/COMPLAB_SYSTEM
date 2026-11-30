"""PC agent secret configuration: read only from the environment, no built-in
default, fail closed when missing, validated, and never printed."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from django.core.checks import run_checks
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from compulab import checks as project_checks
from labs.models import Lab, PC

PROJECT = Path(__file__).resolve().parent.parent
VALID = 'Kq3v9ZxT2mWp7LrB5nHd8sYf'          # 24 chars, test-only value
AGENT_SIDE = 'agent-configured-test-secret'   # what a deployed agent holds in this test


def load_settings_with(value):
    """PC_AGENT_SHARED_SECRET as seen by a fresh interpreter. Setting the
    variable (even to '') wins over .env, which python-dotenv never overrides."""
    env = {k: v for k, v in os.environ.items() if k not in ('PC_AGENT_SHARED_SECRET', 'DJANGO_SETTINGS_MODULE')}
    env['PC_AGENT_SHARED_SECRET'] = value
    out = subprocess.run(
        [sys.executable, '-c', 'import compulab.settings as s; print(repr(s.PC_AGENT_SHARED_SECRET))'],
        cwd=PROJECT, env=env, capture_output=True, text=True, timeout=120, check=True,
    )
    return out.stdout.strip().splitlines()[-1], out.stderr


def agent_check_ids():
    return {m.id for m in run_checks(include_deployment_checks=True) if m.id and m.id.startswith('compulab.W00')}


class SettingsLoadingTests(SimpleTestCase):
    def test_missing_secret_has_no_default_and_warns_without_value(self):
        for value in ('', '   '):
            loaded, stderr = load_settings_with(value)
            self.assertEqual(loaded, "''")
            self.assertIn('PC_AGENT_SHARED_SECRET is not set', stderr)

    def test_configured_secret_is_used_as_is(self):
        loaded, stderr = load_settings_with(VALID)
        self.assertEqual(loaded, repr(VALID))
        self.assertNotIn('not set', stderr)
        self.assertNotIn(VALID, stderr)

    def test_no_secret_literal_in_settings_or_checks_source(self):
        for name in ('settings.py', 'checks.py'):
            source = (PROJECT / 'compulab' / name).read_text(encoding='utf-8')
            self.assertNotIn("or '", source.split('PC_AGENT_SHARED_SECRET =', 1)[-1].splitlines()[0],
                             f'{name}: PC_AGENT_SHARED_SECRET must not have an inline default')
        for digest in project_checks.EXPOSED_PC_AGENT_SECRET_SHA256:
            self.assertRegex(digest, r'^[0-9a-f]{64}$')  # fingerprints only, never values


class SecretValidationCheckTests(SimpleTestCase):
    @override_settings(PC_AGENT_SHARED_SECRET='')
    def test_missing_secret_is_reported(self):
        self.assertIn('compulab.W003', agent_check_ids())

    def test_unsuitable_secrets_are_reported(self):
        for bad in ('short', ' padded-but-long-enough-value ', 'change-me-to-a-long-random-value'):
            with self.subTest(value_length=len(bad)), override_settings(PC_AGENT_SHARED_SECRET=bad):
                ids = agent_check_ids()
                self.assertIn('compulab.W004', ids)
                self.assertNotIn('compulab.W003', ids)

    @override_settings(PC_AGENT_SHARED_SECRET=VALID)
    def test_valid_secret_raises_no_agent_secret_warning(self):
        self.assertFalse({'compulab.W002', 'compulab.W003', 'compulab.W004'} & agent_check_ids())

    def test_known_exposed_secret_is_flagged_by_fingerprint(self):
        fingerprint = hashlib.sha256(VALID.encode()).hexdigest()
        with override_settings(PC_AGENT_SHARED_SECRET=VALID), \
                patch.object(project_checks, 'EXPOSED_PC_AGENT_SECRET_SHA256', frozenset({fingerprint})):
            self.assertIn('compulab.W002', agent_check_ids())

    def test_messages_never_contain_the_secret(self):
        for value in (VALID, 'short-secret', 'change-me-placeholder-value'):
            with override_settings(PC_AGENT_SHARED_SECRET=value), \
                    patch.object(project_checks, 'EXPOSED_PC_AGENT_SECRET_SHA256',
                                 frozenset({hashlib.sha256(value.encode()).hexdigest()})):
                for message in run_checks(include_deployment_checks=True):
                    self.assertNotIn(value, f'{message.msg} {message.hint}')


class FailClosedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pc = PC.objects.create(lab=Lab.objects.create(name='Cfg Lab'), pc_id='CFG-1', ip_address='10.8.0.1')

    def heartbeat(self, secret):
        return self.client.post(reverse('pc_agent_heartbeat_api'), data=json.dumps({'secret': secret}),
                                content_type='application/json', REMOTE_ADDR='10.8.0.1').status_code

    @override_settings(PC_AGENT_SHARED_SECRET='', PC_AGENT_PREVIOUS_SECRETS=[])
    def test_missing_secret_refuses_every_agent_request(self):
        for attempt in ('', AGENT_SIDE, VALID):
            self.assertEqual(self.heartbeat(attempt), 403)

    @override_settings(PC_AGENT_SHARED_SECRET='', PC_AGENT_PREVIOUS_SECRETS=[])
    @patch('urllib.request.urlopen')
    def test_missing_secret_commands_are_rejected_by_agents(self, urlopen):
        from labs.network import unlock_pc

        def agent(request, timeout=None):  # a deployed agent with its own secret
            if json.loads(request.data).get('secret') != AGENT_SIDE:
                raise HTTPError(request.full_url, 403, 'forbidden', None, None)
            raise AssertionError('agent must not accept a command signed without the secret')
        urlopen.side_effect = agent
        success, message = unlock_pc(self.pc)
        self.assertFalse(success)
        self.assertNotIn(AGENT_SIDE, message)

    @override_settings(PC_AGENT_SHARED_SECRET=VALID, PC_AGENT_PREVIOUS_SECRETS=[])
    def test_configured_secret_authenticates_agents(self):
        self.assertEqual(self.heartbeat(VALID), 200)
        self.assertEqual(self.heartbeat('wrong'), 403)
