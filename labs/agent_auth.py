"""Shared-secret handling between the server and the lab PC agents.

The secret is checked in BOTH directions: agents send it with every
login/heartbeat/activity report, and the server sends it with every
unlock/lock/power/warning command (the agent rejects a mismatch with 403).

Rotation support: during a changeover, list the old value(s) in
PC_AGENT_PREVIOUS_SECRETS (comma-separated, in .env). Then:
  * inbound calls signed with the new OR an old secret are accepted;
  * outbound commands are sent with the new secret first, and only if an
    agent answers 403 (not yet updated) are they retried with an old one.
With PC_AGENT_PREVIOUS_SECRETS empty (the default) behaviour is exactly the
single-secret behaviour this project always had. Comparisons are
timing-safe (hmac.compare_digest).
"""
import hmac

from django.conf import settings


def current_secret():
    return getattr(settings, 'PC_AGENT_SHARED_SECRET', '') or ''


def previous_secrets():
    current = current_secret()
    return [s for s in getattr(settings, 'PC_AGENT_PREVIOUS_SECRETS', []) or [] if s and s != current]


def accepted_secrets():
    """Secrets an incoming agent request may carry (none if no secret is set)."""
    current = current_secret()
    return [current, *previous_secrets()] if current else []


def is_valid_agent_secret(value):
    if not isinstance(value, str) or not value:
        return False
    candidate = value.encode('utf-8')
    matched = False
    for secret in accepted_secrets():
        # Compare against every accepted value (no early exit) so the time
        # taken does not reveal which one, if any, matched.
        matched |= hmac.compare_digest(candidate, secret.encode('utf-8'))
    return matched


def outbound_secrets():
    """Order in which the server signs commands to an agent."""
    return accepted_secrets() or ['']
