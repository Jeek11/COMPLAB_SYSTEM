"""
Server side of the lab PC agents' direct reporting (works the same on the lab
server and on the cloud).

* Heartbeats  - "I'm alive, this is my state". Duplicate / out-of-order ones are
                ignored, so a failover or a replayed offline queue cannot rewind a PC.
* Events      - logout / end-session, with a unique event_id: applied at most once,
                and ignored if a newer session has started on that PC since.
* Connectivity- turns "last heartbeat + who can the agent reach" into one of:
                connected / agent disconnected / offline, plus whether the lab server
                or the cloud is the unavailable one.

A PC is never created here. The agent can only report for a PC the admin already
registered (lab name + PC id), which is what prevents duplicate PC records.
"""
import datetime

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import AgentEvent, AgentState

PROTECTED_STATUSES = ('maintenance', 'issue')   # an admin set these; a heartbeat must not undo them
RECENT_ACTIVITY_GRACE = 20                      # seconds a server-side login is trusted over an older agent report


def role():
    return getattr(settings, 'CLOUD_SYNC_ROLE', 'edge')


def heartbeat_timeout():
    """Seconds without a heartbeat before an agent counts as disconnected."""
    return getattr(settings, 'AGENT_HEARTBEAT_TIMEOUT_SECONDS', 60)


def _dt(value):
    return parse_datetime(value) if isinstance(value, str) and value else None


def pc_for_identity(lab_name, pc_id):
    from labs.models import PC
    return PC.objects.select_related('lab').filter(lab__name=lab_name, pc_id=pc_id).first()


# ----------------------------------------------------------------------------
# Heartbeats
# ----------------------------------------------------------------------------
def apply_heartbeat(pc, hb):
    """Returns (http_status, body)."""
    now = timezone.now()
    state, _ = AgentState.objects.get_or_create(pc=pc)

    agent_uuid = (hb.get('agent_uuid') or '')[:40]
    fresh_before = bool(state.last_heartbeat and (now - state.last_heartbeat).total_seconds() <= heartbeat_timeout())
    if state.via == 'direct' and fresh_before and state.agent_uuid and agent_uuid and state.agent_uuid != agent_uuid:
        # a second machine is claiming a PC whose own agent is alive: refuse, never merge two PCs
        AgentState.objects.filter(pk=state.pk).update(identity_conflict=True)
        return 409, {'ok': False, 'error': 'another agent is already reporting as this PC'}

    boot_id = (hb.get('boot_id') or '')[:40]
    try:
        seq = int(hb.get('seq') or 0)
    except (TypeError, ValueError):
        seq = 0
    sent_at = _dt(hb.get('sent_at'))
    queued = bool(hb.get('queued'))

    same_boot = bool(boot_id) and boot_id == state.boot_id
    if same_boot and seq and seq <= state.last_seq:
        return 200, {'ok': True, 'duplicate': True}
    if sent_at and state.last_sent_at and same_boot and sent_at < state.last_sent_at:
        return 200, {'ok': True, 'stale': True}
    if queued and sent_at and state.last_sent_at and sent_at <= state.last_sent_at:
        return 200, {'ok': True, 'stale': True}

    st = hb.get('state') or {}
    AgentState.objects.filter(pk=state.pk).update(
        agent_uuid=agent_uuid or state.agent_uuid,
        hostname=(hb.get('hostname') or '')[:100], agent_ip=(hb.get('ip') or '')[:45],
        agent_version=(hb.get('agent_version') or '')[:30],
        boot_id=boot_id, last_seq=seq or state.last_seq,
        last_sent_at=sent_at or state.last_sent_at, last_heartbeat=now,
        via='direct', relay_state='', active_server=(hb.get('active_server') or '')[:10],
        edge_reachable=hb.get('edge_reachable'), cloud_reachable=hb.get('cloud_reachable'),
        locked=st.get('locked'), ui_running=bool(hb.get('ui_running', True)),
        queue_depth=int(hb.get('queue_depth') or 0), identity_conflict=False,
    )
    if not queued:
        _reconcile_runtime(pc, st, now)
    return 200, {'ok': True, 'server_time': now.isoformat(), 'role': role()}


def _reconcile_runtime(pc, st, now):
    """The agent knows whether the screen is locked; the server may have been out of the
    loop (a failover) and disagree. Align the server with the agent, carefully."""
    from accounts.models import ActivityLog
    from django.contrib.auth import get_user_model
    from labs.models import PC
    from scheduling.models import Session

    pc = PC.objects.select_related('lab', 'current_user').get(pk=pc.pk)
    locked = st.get('locked')
    recent = bool(pc.last_active and (now - pc.last_active).total_seconds() < RECENT_ACTIVITY_GRACE)
    changes = {}

    if locked is True:
        had_someone = bool(pc.current_user_id or pc.current_session_id or pc.current_guest_name)
        if had_someone and not recent:
            from labs.occupancy import close_open_checkins, last_activity_or_now
            close_open_checkins(pc, at=last_activity_or_now(pc, now))
            changes.update(current_user=None, current_session=None, current_guest_name='',
                           current_login_via_override=False)
            if pc.status not in PROTECTED_STATUSES:
                changes['status'] = 'online'
            ActivityLog.objects.create(
                actor=pc.current_user, action='pc_lock', pc=pc,
                target_identifier=pc.current_user.display_name if pc.current_user else '',
                details=f'{pc.pc_id} ({pc.lab.name}) shown as locked by the PC agent after a server change.')
        elif pc.status in ('offline', 'in_use') and not had_someone and pc.status not in PROTECTED_STATUSES:
            changes['status'] = 'online'
    elif locked is False:
        if not (pc.current_user_id or pc.current_guest_name):
            user = None
            id_number = (st.get('user_id_number') or '').strip()
            from labs.occupancy import active_pc_for_id, log_blocked_login
            other_pc = active_pc_for_id(id_number, exclude_pc=pc) if id_number else None
            if other_pc is not None:
                log_blocked_login(id_number, pc, other_pc, via='PC agent report after a server change')
                if changes:
                    PC.objects.filter(pk=pc.pk).update(**changes)
                return
            if id_number:
                user = get_user_model().objects.filter(id_number=id_number).first()
            if user is not None:
                today = timezone.localdate()
                now_time = timezone.localtime().time()
                session = Session.objects.filter(
                    lab=pc.lab, date=today, start_time__lte=now_time, end_time__gte=now_time,
                    requester_id_number=id_number).first()
                changes.update(current_user=user, current_session=session)
            else:
                changes['current_guest_name'] = (st.get('student_name') or 'Unknown user')[:150]
        if pc.status not in PROTECTED_STATUSES:
            changes['status'] = 'in_use'
        changes['last_active'] = now
    if pc.status == 'offline' and 'status' not in changes and pc.status not in PROTECTED_STATUSES:
        changes['status'] = 'online'       # a valid heartbeat: the connection is back
    if changes:
        PC.objects.filter(pk=pc.pk).update(**changes)   # update(): runtime state is not a replicated change


# ----------------------------------------------------------------------------
# Events
# ----------------------------------------------------------------------------
def apply_event(pc, ev):
    """Returns 'applied', 'duplicate' or 'stale'. Safe to call again with the same event."""
    from accounts.models import ActivityLog
    from labs.models import PC
    from scheduling.models import SessionCheckIn

    event_id = ev['event_id']
    if AgentEvent.objects.filter(event_id=event_id).exists():
        return 'duplicate'
    kind = (ev.get('kind') or '')[:20]
    occurred = _dt(ev.get('occurred_at'))
    payload = ev.get('payload') or {}

    outcome = 'applied'
    newest = SessionCheckIn.objects.filter(pc=pc).order_by('-checked_in_at').first()
    if occurred and newest is not None and newest.checked_in_at > occurred:
        outcome = 'stale'   # someone logged in after this event happened: do not log them out
    elif kind in ('logout', 'end_session'):
        pc = PC.objects.select_related('lab', 'current_user').get(pk=pc.pk)
        reason = payload.get('reason', 'manual')
        if pc.current_user_id or pc.current_session_id or pc.current_guest_name:
            previous = pc.current_user
            if reason == 'expired':
                detail = f'{pc.pc_id} ({pc.lab.name}) re-locked, reservation time ended.'
            elif reason == 'remote_lock':
                detail = f'{pc.pc_id} ({pc.lab.name}) locked remotely by a Lab In-Charge.'
            elif reason == 'override':
                detail = f'{pc.pc_id} ({pc.lab.name}) session ended by Admin/In-Charge Override.'
            else:
                detail = f'{pc.pc_id} ({pc.lab.name}) locked by the student (session ended).'
            ActivityLog.objects.create(
                actor=previous, action='pc_lock', pc=pc,
                target_identifier=previous.display_name if previous else '', details=detail)
        from labs.occupancy import close_open_checkins
        close_open_checkins(pc, at=occurred or timezone.now())
        changes = dict(current_user=None, current_session=None, current_guest_name='',
                       current_login_via_override=False)
        if pc.status not in PROTECTED_STATUSES:
            changes['status'] = 'online'
        PC.objects.filter(pk=pc.pk).update(**changes)
    else:
        outcome = 'ignored'
    AgentEvent.objects.create(event_id=event_id, pc=pc, kind=kind, occurred_at=occurred, outcome=outcome)
    return outcome


# ----------------------------------------------------------------------------
# What the dashboards show
# ----------------------------------------------------------------------------
def _edge_fresh(now):
    from .mirror import edge_last_seen
    seen = edge_last_seen()
    interval = getattr(settings, 'CLOUD_SYNC_INTERVAL_SECONDS', 60)
    return bool(seen) and (now - seen).total_seconds() <= interval * 3


def connectivity(pc, state=None, now=None, edge_fresh=None):
    """One dict per PC: code (connected / agent_disconnected / offline / unknown),
    a short label, and detail that names which server is unavailable."""
    now = now or timezone.now()
    if state is None:
        state = getattr(pc, 'agent_state', None)
    fresh = bool(state and state.last_heartbeat and (now - state.last_heartbeat).total_seconds() <= heartbeat_timeout())

    if role() == 'cloud':
        edge_ok = _edge_fresh(now) if edge_fresh is None else edge_fresh
        if state and state.via == 'direct' and fresh:
            detail = 'Reporting directly to the cloud.'
            if state.edge_reachable is False:
                detail = 'Edge server unavailable: this PC is reporting directly to the cloud.'
            return {'code': 'connected', 'label': 'Agent connected', 'detail': detail,
                    'edge': 'unavailable' if state.edge_reachable is False else 'ok', 'cloud': 'ok'}
        if edge_ok:
            code = state.relay_state if state and state.relay_state else ('unknown' if not state else 'offline')
            return {'code': code, 'label': _LABELS.get(code, 'Unknown'),
                    'detail': 'As reported by the lab server.', 'edge': 'ok', 'cloud': 'ok'}
        code = 'offline' if state and state.last_heartbeat else 'unknown'
        return {'code': code, 'label': _LABELS[code],
                'detail': 'No heartbeat, and the edge server is unavailable.', 'edge': 'unavailable', 'cloud': 'ok'}

    # lab server: the agent heartbeat is the connection (labs.pc_monitor)
    from labs.network import last_ping
    from labs.pc_monitor import seen_ago
    seen = state.last_heartbeat if state else None
    ago = seen_ago(seen, now)
    if fresh:
        detail = f'Agent heartbeat is current (last seen {ago}).'
        cloud = 'ok'
        if state.cloud_reachable is False:
            cloud, detail = 'unavailable', f'Cloud server unavailable from this PC (the agent is using the lab server). Last seen {ago}.'
        return {'code': 'connected', 'label': f'Agent connected · seen {ago}', 'detail': detail,
                'edge': 'ok', 'cloud': cloud, 'last_seen': seen}
    if last_ping(pc.pk):
        return {'code': 'agent_disconnected', 'label': f'Agent disconnected · last seen {ago}',
                'detail': 'The PC answers ping but its agent is not reporting, so it is shown Offline.',
                'edge': 'ok', 'cloud': 'unknown', 'last_seen': seen}
    if seen:
        return {'code': 'offline', 'label': f'PC offline · last seen {ago}',
                'detail': 'No agent heartbeat (powered off, agent stopped or network cut).',
                'edge': 'ok', 'cloud': 'unknown', 'last_seen': seen}
    return {'code': 'unknown', 'label': 'No agent data', 'detail': 'This PC\'s agent has never reported, so it is shown Offline.',
            'edge': 'ok', 'cloud': 'unknown', 'last_seen': None}


_LABELS = {'connected': 'Agent connected', 'agent_disconnected': 'Agent disconnected',
           'offline': 'PC offline', 'unknown': 'No agent data'}


def annotate(pcs):
    """Attach .connectivity, .connection ('online' / 'offline') and .last_seen to
    each PC (one query for all agent states). On the lab server .status becomes
    the status pages show (labs.pc_monitor): an expired heartbeat reads Offline
    even before the background checker's next pass. Display copies only: these
    objects are never saved."""
    pcs = list(pcs)
    states = {s.pc_id: s for s in AgentState.objects.filter(pc_id__in=[p.pk for p in pcs])}
    now = timezone.now()
    edge = _edge_fresh(now) if role() == 'cloud' else None
    cutoff = now - datetime.timedelta(seconds=heartbeat_timeout())
    for pc in pcs:
        state = states.get(pc.pk)
        pc.connectivity = connectivity(pc, state=state, now=now, edge_fresh=edge) \
            if state is not None else connectivity_without_state(pc, now, edge)
        pc.last_seen = state.last_heartbeat if state is not None else None
        if role() != 'cloud' and state is not None and state.last_heartbeat and state.last_heartbeat < cutoff \
                and pc.status in ('online', 'in_use'):
            pc.status = 'offline'
        pc.connection = 'offline' if pc.status == 'offline' else 'online'
    return pcs


def connectivity_without_state(pc, now, edge):
    """connectivity() for a PC whose agent has never reported (avoids a second query)."""
    if role() == 'cloud':
        if edge:
            return {'code': 'unknown', 'label': 'No agent data', 'detail': 'As reported by the lab server.',
                    'edge': 'ok', 'cloud': 'ok'}
        return {'code': 'unknown', 'label': 'No agent data', 'detail': 'The edge server is unavailable.',
                'edge': 'unavailable', 'cloud': 'ok'}
    from labs.network import last_ping
    if last_ping(pc.pk):
        return {'code': 'agent_disconnected', 'label': 'No agent data',
                'detail': 'The PC answers ping but its agent has never reported, so it is shown Offline.',
                'edge': 'ok', 'cloud': 'unknown', 'last_seen': None}
    return {'code': 'unknown', 'label': 'No agent data', 'detail': 'This PC\'s agent has never reported, so it is shown Offline.',
            'edge': 'ok', 'cloud': 'unknown', 'last_seen': None}


def expire_stale_on_cloud():
    """Cloud only (it cannot ping): a PC whose direct heartbeats stopped, while the lab
    server is not reporting either, is shown offline instead of 'in use' forever."""
    if role() != 'cloud':
        return 0
    from labs.models import PC

    now = timezone.now()
    if _edge_fresh(now):
        return 0   # the lab server's snapshot is authoritative while it is reporting
    cutoff = now - datetime.timedelta(seconds=heartbeat_timeout())
    stale = AgentState.objects.filter(via='direct', last_heartbeat__lt=cutoff).values_list('pc_id', flat=True)
    return PC.objects.filter(pk__in=list(stale), status__in=('online', 'in_use')).update(
        status='offline', current_user=None, current_session=None, current_guest_name='')
