"""DJANGO_SECRET_KEY: read only from the environment, no built-in default,
missing configuration stops start-up, and the key is never printed."""
import os
import subprocess
import sys
from pathlib import Path

from django.core.checks import run_checks
from django.test import SimpleTestCase, override_settings

PROJECT = Path(__file__).resolve().parent.parent
STRONG = 'tK8-Qm2zR_vX5yLp9WcN3bHj7sDf1GaE6uYo4iPq0ZrT2xVk'  # test-only value, 48 chars
STRONG_LONG = STRONG + 'Ab3Cd'                              # 53 chars, passes Django's W009 rule


def load_settings(env_overrides):
    """Import compulab.settings in a fresh interpreter. Values set here win over
    .env (python-dotenv never overrides variables that are already set)."""
    env = {k: v for k, v in os.environ.items()
           if k not in ('DJANGO_SECRET_KEY', 'DJANGO_SECRET_KEY_NEXT', 'DJANGO_SETTINGS_MODULE')}
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, '-c', 'import compulab.settings as s; print("LEN", len(s.SECRET_KEY))'],
        cwd=PROJECT, env=env, capture_output=True, text=True, timeout=120,
    )


class SecretKeyLoadingTests(SimpleTestCase):
    def test_missing_or_blank_key_stops_startup_with_clear_error(self):
        for value in ('', '   '):
            with self.subTest(value=repr(value)):
                result = load_settings({'DJANGO_SECRET_KEY': value})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('ImproperlyConfigured', result.stderr)
                self.assertIn('DJANGO_SECRET_KEY is not set', result.stderr)
                self.assertNotIn('django-insecure-', result.stderr + result.stdout)

    def test_configured_key_is_used_and_never_printed(self):
        result = load_settings({'DJANGO_SECRET_KEY': STRONG})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'LEN {len(STRONG)}', result.stdout)
        self.assertNotIn(STRONG, result.stdout + result.stderr)

    def test_prepared_next_key_is_not_used(self):
        result = subprocess.run(
            [sys.executable, '-c', 'import compulab.settings as s; '
                                   'print("ACTIVE_IS_CONFIGURED", s.SECRET_KEY == "' + STRONG + '")'],
            cwd=PROJECT, capture_output=True, text=True, timeout=120,
            env={**{k: v for k, v in os.environ.items() if k != 'DJANGO_SETTINGS_MODULE'},
                 'DJANGO_SECRET_KEY': STRONG, 'DJANGO_SECRET_KEY_NEXT': STRONG_LONG},
        )
        self.assertIn('ACTIVE_IS_CONFIGURED True', result.stdout, result.stderr)

    def test_settings_source_has_no_hardcoded_key(self):
        source = (PROJECT / 'compulab' / 'settings.py').read_text(encoding='utf-8')
        self.assertNotIn('django-insecure-', source)
        self.assertIn("SECRET_KEY = os.environ.get('DJANGO_SECRET_KEY', '').strip()", source)


class SecretKeyStrengthCheckTests(SimpleTestCase):
    """Django's own deploy check (security.W009) flags weak/insecure keys."""

    def deploy_ids(self):
        return {m.id for m in run_checks(include_deployment_checks=True)}

    @override_settings(SECRET_KEY='django-insecure-' + 'x1y2z3' * 10)
    def test_insecure_prefixed_key_is_flagged(self):
        self.assertIn('security.W009', self.deploy_ids())

    @override_settings(SECRET_KEY='short-key')
    def test_short_key_is_flagged(self):
        self.assertIn('security.W009', self.deploy_ids())

    @override_settings(SECRET_KEY=STRONG_LONG)
    def test_strong_key_passes(self):
        self.assertNotIn('security.W009', self.deploy_ids())
