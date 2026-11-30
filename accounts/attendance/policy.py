"""Server-side class attendance time window and Late policy.

Default is kept in one place; projects may override LATE_GRACE_MINUTES
in compulab/settings.py. Never rely on browser-supplied timestamps.
"""

from datetime import timedelta

from django.conf import settings

LATE_GRACE_MINUTES = 15


def grace_minutes():
    value = int(getattr(settings, 'LATE_GRACE_MINUTES', LATE_GRACE_MINUTES))
    if value < 0:
        raise ValueError('LATE_GRACE_MINUTES must be nonnegative')
    return value


def session_window(session):
    from datetime import datetime
    from django.utils import timezone

    begin = datetime.combine(session.date, session.start_time)
    finish = datetime.combine(session.date, session.end_time)
    if timezone.is_naive(begin):
        begin = timezone.make_aware(begin)
    if timezone.is_naive(finish):
        finish = timezone.make_aware(finish)
    return begin, finish


def session_phase(session, now=None):
    from django.utils import timezone

    now = now if now is not None else timezone.now()
    begin, finish = session_window(session)
    if now < begin:
        return 'upcoming'
    if now >= finish:
        return 'ended'
    return 'running'


def attendance_status_for_time(session, occurred_at):
    """Return the server-computed status for a successful roster login/mark.

    Precondition: user is enrolled and the event is inside the session.
    The grace end is inclusive, e.g. 08:15:00 remains Present.
    """
    begin, finish = session_window(session)
    if occurred_at < begin or occurred_at >= finish:
        raise ValueError('Attendance event must be inside the session window')
    return ('late' if occurred_at > begin + timedelta(minutes=grace_minutes())
            else 'present')
