"""Single, timezone-aware definition of Present vs Late for PC check-ins.

An arrival exactly at the 15-minute cutoff is Present; later is Late.
Manual overrides are deliberate instructor decisions and may correct PC data.
"""
from datetime import datetime, timedelta
from django.conf import settings
from django.utils import timezone


def session_start(session):
    dt = datetime.combine(session.date, session.start_time)
    return timezone.make_aware(dt) if timezone.is_naive(dt) else dt


def session_end(session):
    dt = datetime.combine(session.date, session.end_time)
    return timezone.make_aware(dt) if timezone.is_naive(dt) else dt


def grace_minutes():
    return max(0, int(getattr(settings, 'LATE_GRACE_MINUTES', 15)))


def checkin_status(session, checked_in_at):
    """Classify an actual PC login timestamp; only in-session times count."""
    if checked_in_at is None:
        return None
    if timezone.is_naive(checked_in_at):
        checked_in_at = timezone.make_aware(checked_in_at)
    start, end = session_start(session), session_end(session)
    if not start <= checked_in_at <= end:
        return None
    return 'late' if checked_in_at > start + timedelta(minutes=grace_minutes()) else 'present'
