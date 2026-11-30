"""Project-level system checks (registered from accounts.apps.AccountsConfig.ready).

These only report problems; they never change behaviour, and they never
include secret values in their messages.
"""
import hashlib
import sys

import django
from django.conf import settings
from django.core import checks

# SHA-256 fingerprints of PC agent secret values that are known to be exposed
# (committed to git history). Stored as fingerprints, never as the values, so
# this file does not add another copy of a credential.
EXPOSED_PC_AGENT_SECRET_SHA256 = frozenset({
    '2bfc915a3068d21e7f514cf5172a12cdefb31262c3331b2091a997a174af69d3',
})
MIN_PC_AGENT_SECRET_LENGTH = 16
PLACEHOLDER_MARKERS = ('change-me', 'changeme', 'placeholder', 'example', 'your-secret', 'secret-here')


@checks.register(checks.Tags.compatibility)
def check_python_supported_by_django(app_configs=None, **kwargs):
    """Django 5.0 supports Python 3.10-3.12. On Python 3.14 its template
    Context copy breaks, so every page using an inclusion tag or
    `{% include ... only %}` (e.g. the attendance summary, Django admin)
    crashes with "'super' object has no attribute 'dicts'"."""
    if django.VERSION[:2] < (5, 1) and sys.version_info >= (3, 13):
        return [checks.Warning(
            f'Django {django.get_version()} does not support Python '
            f'{sys.version_info.major}.{sys.version_info.minor}.',
            hint='Run CompuLab with the Python 3.12 environment (.venv312); '
                 'the start_*.bat launchers pick it automatically.',
            id='compulab.W001',
        )]
    return []


@checks.register(checks.Tags.security)
def check_pc_agent_secret_configured(app_configs=None, **kwargs):
    """The secret must come from the environment; there is no default.
    Missing or unusable configuration fails closed (agents are refused)."""
    secret = getattr(settings, 'PC_AGENT_SHARED_SECRET', '') or ''
    if not secret.strip():
        return [checks.Warning(
            'PC_AGENT_SHARED_SECRET is not set. Every lab PC agent request will be refused '
            'and no unlock/lock/power command will be accepted by the agents.',
            hint='Add PC_AGENT_SHARED_SECRET to .env with the same value as each lab PC '
                 "agent's agent_config.json \"secret\".",
            id='compulab.W003',
        )]
    lowered = secret.lower()
    if secret != secret.strip() or len(secret) < MIN_PC_AGENT_SECRET_LENGTH or any(
            marker in lowered for marker in PLACEHOLDER_MARKERS):
        return [checks.Warning(
            'PC_AGENT_SHARED_SECRET is not suitable (too short, has surrounding whitespace, '
            'or looks like a placeholder).',
            hint=f'Use a random value of at least {MIN_PC_AGENT_SECRET_LENGTH} characters, e.g. '
                 'python -c "import secrets; print(secrets.token_urlsafe(32))", and set the same '
                 'value on every agent (see the rotation procedure).',
            id='compulab.W004',
        )]
    return []


@checks.register(checks.Tags.security, deploy=True)
def check_pc_agent_secret_not_exposed(app_configs=None, **kwargs):
    """Shown by `manage.py check --deploy` only."""
    secret = getattr(settings, 'PC_AGENT_SHARED_SECRET', '') or ''
    if secret and hashlib.sha256(secret.encode('utf-8')).hexdigest() in EXPOSED_PC_AGENT_SECRET_SHA256:
        return [checks.Warning(
            'PC_AGENT_SHARED_SECRET is a value known to be exposed in the git history.',
            hint='Rotate it with the coordinated procedure (PC_AGENT_PREVIOUS_SECRETS keeps '
                 'not-yet-updated agents working during the changeover).',
            id='compulab.W002',
        )]
    return []
