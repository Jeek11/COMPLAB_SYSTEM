"""DEBUG only follows DJANGO_DEBUG after the explicit cut-over switch.

Each case imports compulab.settings in a fresh interpreter with a controlled
environment (values set here win over .env, which load_dotenv never overrides).
"""
import os
import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase

PROJECT = Path(__file__).resolve().parent.parent


def debug_with(**env):
    clean = {k: v for k, v in os.environ.items()
             if k not in ('COMPULAB_DEBUG_FROM_ENV', 'DJANGO_DEBUG', 'DJANGO_SETTINGS_MODULE')}
    clean.update(env)
    out = subprocess.run(
        [sys.executable, '-c', 'import compulab.settings as s; print(s.DEBUG)'],
        cwd=PROJECT, env=clean, capture_output=True, text=True, timeout=120, check=True,
    )
    return out.stdout.strip().splitlines()[-1]


class DebugSwitchTests(SimpleTestCase):
    def test_without_switch_debug_is_unchanged_even_if_django_debug_is_false(self):
        self.assertEqual(debug_with(DJANGO_DEBUG='false'), 'True')
        self.assertEqual(debug_with(DJANGO_DEBUG='true'), 'True')

    def test_with_switch_debug_follows_django_debug(self):
        self.assertEqual(debug_with(COMPULAB_DEBUG_FROM_ENV='1', DJANGO_DEBUG='false'), 'False')
        self.assertEqual(debug_with(COMPULAB_DEBUG_FROM_ENV='1', DJANGO_DEBUG='true'), 'True')

    def test_switch_with_unset_django_debug_fails_safe_to_false(self):
        self.assertEqual(debug_with(COMPULAB_DEBUG_FROM_ENV='1', DJANGO_DEBUG=''), 'False')
