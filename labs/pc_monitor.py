"""Automatic PC connection monitoring: the ONE rule for Online / Offline.

Connection (lab server):
    Online   the PC's agent sent a valid heartbeat within
             AGENT_HEARTBEAT_TIMEOUT_SECONDS (cloud_sync.AgentState.last_heartbeat,
             written with THIS server's clock, never the agent's).
    Offline  anything else: powered off, agent stopped or crashed, cable
             unplugged, unreachable, or the agent never reported at all.

A ping reply alone never makes a PC Online or Available (a PC can answer ping
while its agent is stopped); it is only kept as detail for the status line.

Who applies it:
  * labs.network.refresh_pc_statuses() - the existing background checker
    (every PC_STATUS_CHECK_INTERVAL_SECONDS) and "Check now" write the
    automatic PC.status from it, under a row lock;
  * the agent heartbeat (cloud_sync.agents.apply_heartbeat) restores a PC to
    Online / In Use the moment a valid heartbeat arrives;
  * pages and APIs read it through stale_q() / effective_status(), so a PC
    whose heartbeat just expired shows Offline even before the next checker
    pass (a stale stored "online" never wins over an expired connection).

Operational availability, shown only while Online, in this priority:
    Under maintenance > Has issue (blocking) > In use > Available
(see availability()). PC.condition / maintenance / issue records are never
written here.
"""
import datetime
import time

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

_PROCESS_STARTED = time.monotonic()


def heartbeat_timeout():
    from cloud_sync.agents import heartbeat_timeout as timeout
    return timeout()


def monitoring_enabled():
    """The lab server monitors its PCs; the cloud copy shows what the lab reports."""
    return getattr(settings, 'CLOUD_SYNC_ROLE', 'edge') != 'cloud'


def heartbeat_cutoff(now=None):
    return (now or timezone.now()) - datetime.timedelta(seconds=heartbeat_timeout())


def in_startup_grace():
    """Right after this server process starts, agents need one heartbeat interval
    to reach it again. Until a full timeout has passed, the background checker
    does not expire anyone, so a server restart never flips every PC to Offline."""
    return time.monotonic() - _PROCESS_STARTED < heartbeat_timeout()


def fresh_pc_ids(pc_ids, now=None):
    """The given PCs whose agent heartbeat is current."""
    from cloud_sync.models import AgentState
    ids = [pk for pk in pc_ids if pk]
    if not ids:
        return set()
    return set(AgentState.objects.filter(pc_id__in=ids, last_heartbeat__gte=heartbeat_cutoff(now))
               .values_list('pc_id', flat=True))


def stale_q(now=None, prefix=''):
    """PCs whose agent has reported before but whose heartbeat has expired.
    (A PC that never reported is set Offline by the background checker.)"""
    if not monitoring_enabled():
        return Q(pk__in=[])
    return Q(**{f'{prefix}agent_state__last_heartbeat__lt': heartbeat_cutoff(now)})


def power_q(value, now=None, prefix=''):
    """Filter for the automatic power state as pages show it: an expired
    heartbeat always counts as Offline, never as Online / In Use."""
    stale = stale_q(now, prefix)
    status = f'{prefix}status'
    if value == 'offline':
        return Q(**{status: 'offline'}) | stale
    if value == 'in_use':
        return Q(**{status: 'in_use'}) & ~stale
    if value == 'online':
        return Q(**{status: 'online'}) & ~stale
    return Q()


def effective_status(pc, now=None):
    """PC.status as pages show it (a display value, never saved): Offline when
    the agent's heartbeat has expired."""
    if not monitoring_enabled() or pc.status == 'offline':
        return pc.status
    try:
        state = pc.agent_state
    except Exception:          # no AgentState yet: the background checker decides
        return pc.status
    if state.last_heartbeat and state.last_heartbeat < heartbeat_cutoff(now):
        return 'offline'
    return pc.status


def last_seen(pc):
    try:
        return pc.agent_state.last_heartbeat
    except Exception:
        return None


def seen_ago(when, now=None):
    """'5 seconds ago', '2 minutes ago', 'never'."""
    if not when:
        return 'never'
    seconds = max(int(((now or timezone.now()) - when).total_seconds()), 0)
    for size, unit in ((86400, 'day'), (3600, 'hour'), (60, 'minute')):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return f"{seconds} second{'s' if seconds != 1 else ''} ago"


AVAILABILITY_LABELS = {
    'offline': 'Not available', 'maintenance': 'Blocked (maintenance)', 'issue': 'Blocked (issue)',
    'in_use': 'In use', 'available': 'Available',
}


def availability(status, reasons):
    """Operational availability for one PC: Offline first, then Under
    maintenance, Has issue (a blocking one), In use, Available.

    status   the effective power status (effective_status()).
    reasons  its restriction reasons [(kind, text), ...] from
             labs.incharge_dashboard.restriction_reasons()."""
    if status == 'offline':
        return 'offline'
    kinds = {kind for kind, _ in reasons or ()}
    if 'maintenance' in kinds:
        return 'maintenance'
    if 'issue' in kinds:
        return 'issue'
    if status == 'in_use':
        return 'in_use'
    return 'available'
