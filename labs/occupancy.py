"""One ID number = one PC at a time.

Shared by every path that unlocks a PC for an ID (lock-screen login with a
reservation / roster / group / walk-in / override code, Admin/In-Charge
Override check-in) and every path that ends a PC session (agent logout,
end of session, force release, stale-agent release, power loss).

Who is on a PC right now is the PC's OPEN check-in: the SessionCheckIn row
for that PC with no checked_out_at, for the reservation the PC shows
(pc.current_session; both empty for an Override with no reservation).
A new login on a PC closes the previous person's open row there, and every
path that frees a PC closes its open rows, so at most one stays open.
IDs compare case-insensitively, ignoring surrounding spaces.
"""
import hashlib
import threading
from contextlib import contextmanager

from django.db import connection
from django.utils import timezone

LOCK_WAIT_SECONDS = 15
BUSY_MESSAGE = 'Another login with this ID is being processed right now. Please wait a moment and try again.'


def normalize_id(value):
    """The form an ID is compared in (with iexact): surrounding spaces removed."""
    return str(value or '').strip()


def already_logged_in_message(other_pc):
    return (
        f"This ID is already logged in on {other_pc.pc_id} ({other_pc.lab.name}). "
        "Please log out there first, or ask your Lab In-Charge for help if that session is stuck."
    )


def active_pc_for_id(id_number, exclude_pc=None):
    """The PC (other than `exclude_pc`) this ID is logged in on right now, or None."""
    from labs.models import PC
    from scheduling.models import SessionCheckIn

    key = normalize_id(id_number)
    if not key:
        return None
    exclude_pk = getattr(exclude_pc, 'pk', exclude_pc)

    open_rows = (SessionCheckIn.objects
                 .filter(id_number__iexact=key, checked_out_at__isnull=True, pc__status='in_use')
                 .select_related('pc', 'pc__lab').order_by('-checked_in_at'))
    if exclude_pk:
        open_rows = open_rows.exclude(pc_id=exclude_pk)
    for row in open_rows:
        if row.pc.current_session_id == row.session_id:   # the login that PC is showing now
            return row.pc

    # A PC in use under this account with no open check-in on file (data
    # from before check-ins were closed, or a session adopted from the
    # agent): the account itself is the person on it. A PC that HAS an open
    # check-in is someone else (e.g. a group member shown under the
    # instructor's account), so it does not count.
    pcs = PC.objects.filter(status='in_use', current_user__id_number__iexact=key).select_related('lab')
    if exclude_pk:
        pcs = pcs.exclude(pk=exclude_pk)
    for pc in pcs:
        if not SessionCheckIn.objects.filter(pc=pc, checked_out_at__isnull=True,
                                             session_id=pc.current_session_id).exists():
            return pc
    return None


def log_blocked_login(id_number, pc, other_pc, actor=None, via=''):
    """Audit entry for a refused second login. Logged as a failed unlock
    ('no check-in was recorded'), so attendance never counts it as a login."""
    from accounts.models import ActivityLog
    ActivityLog.objects.create(
        actor=actor, action='pc_unlock', target_identifier=normalize_id(id_number)[:150], pc=pc,
        details=(
            f"Blocked second login for {normalize_id(id_number)} on {pc.pc_id} (already on {other_pc.pc_id}). "
            f"{pc.pc_id} ({pc.lab.name}) stayed locked; {other_pc.pc_id} is in {other_pc.lab.name}"
            + (f'; attempted via {via}' if via else '')
            + '. No check-in was recorded.'
        ),
    )


def close_open_checkins(pc, at=None, ended_by=None, keep_id=None):
    """End the PC's open check-in(s) at `at` (default now). `keep_id` keeps
    that ID's row open (a re-login on the same PC). Returns rows closed."""
    from scheduling.models import SessionCheckIn
    rows = SessionCheckIn.objects.filter(pc=pc, checked_out_at__isnull=True)
    if keep_id:
        rows = rows.exclude(id_number__iexact=normalize_id(keep_id))
    fields = {'checked_out_at': at or timezone.now()}
    if ended_by is not None:
        fields['ended_by'] = ended_by
    return rows.update(**fields)


def describe_occupant(pc):
    """'Name (ID)' of whoever the PC shows, for log messages."""
    from scheduling.models import SessionCheckIn
    row = (SessionCheckIn.objects.filter(pc=pc, checked_out_at__isnull=True, session_id=pc.current_session_id)
           .order_by('-checked_in_at').first())
    if pc.current_guest_name:
        return f'guest "{pc.current_guest_name}"'
    name = pc.current_user.display_name if pc.current_user else ''
    ident = row.id_number if row else (pc.current_user.id_number if pc.current_user else '')
    return f'{name} ({ident})' if name and ident else (name or ident or 'someone')


def last_activity_or_now(pc, now=None):
    """When the session really stopped: the agent's last activity report
    (never later than now)."""
    now = now or timezone.now()
    return min(pc.last_active, now) if pc.last_active else now


_local_locks = {}
_local_guard = threading.Lock()


@contextmanager
def id_login_lock(id_number, wait=LOCK_WAIT_SECONDS):
    """Serialise logins for ONE ID across PCs, threads and server processes,
    so "is this ID on another PC?" and the check-in that follows happen as
    one step: a second attempt with the same ID waits here, then sees the
    first one's check-in and is refused. Other IDs are never blocked.
    Uses a MariaDB/MySQL named lock (GET_LOCK) - no table or migration;
    other databases fall back to an in-process lock. Yields False if the
    lock could not be had within `wait` seconds."""
    key = normalize_id(id_number).casefold()
    if not key:
        yield True
        return
    if connection.vendor == 'mysql':
        name = 'compulab-id-' + hashlib.sha1(key.encode('utf-8')).hexdigest()[:40]
        with connection.cursor() as cursor:
            cursor.execute('SELECT GET_LOCK(%s, %s)', [name, wait])
            got = (cursor.fetchone() or [0])[0] == 1
        try:
            yield got
        finally:
            if got:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT RELEASE_LOCK(%s)', [name])
        return
    with _local_guard:
        lock = _local_locks.setdefault(key, threading.Lock())
    got = lock.acquire(timeout=wait)
    try:
        yield got
    finally:
        if got:
            lock.release()
