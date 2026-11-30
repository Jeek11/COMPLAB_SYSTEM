"""
Live state of the lab PCs, edge -> cloud.

PC status (available / in use / offline, who is on it) changes every few seconds
and is edge-only knowledge (the lab server pings the PCs), so it is not logged as
individual changes. Instead the lab server sends one small snapshot each sync tick
and the cloud writes it into the same PC rows the normal PC pages read.

If a PC's agent is talking to the cloud DIRECTLY (the lab server is off), that
heartbeat is fresher than anything the lab server could say, so the snapshot
leaves that PC alone.
"""
import datetime

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import AgentState, SyncState

EDGE_LAST_SEEN_KEY = 'edge_last_seen'


def _iso(dt):
    return dt.isoformat() if dt else None


def pc_snapshot():
    """EDGE: the current runtime state of every PC, plus what its agent reports."""
    from labs.models import PC
    from . import agents, replica

    now = timezone.now()
    states = {s.pc_id: s for s in AgentState.objects.all()}
    rows = []
    for pc in PC.objects.select_related('lab', 'current_user').order_by('lab__name', 'pc_id'):
        st = states.get(pc.pk)
        link = agents.connectivity(pc, state=st, now=now) if st else agents.connectivity_without_state(pc, now, None)
        agent = None
        if st:
            age = (now - st.last_heartbeat).total_seconds() if st.last_heartbeat else None
            agent = {
                'hostname': st.hostname, 'agent_ip': st.agent_ip, 'agent_version': st.agent_version,
                'active_server': st.active_server, 'edge_reachable': st.edge_reachable,
                'cloud_reachable': st.cloud_reachable, 'locked': st.locked, 'ui_running': st.ui_running,
                'queue_depth': st.queue_depth, 'state': link['code'], 'heartbeat_age': age,
            }
        rows.append({
            'lab_name': pc.lab.name,
            'pc_id': pc.pc_id,
            'status': pc.status,
            'last_active': _iso(pc.last_active),
            'current_user_uuid': replica.uuid_of(pc.current_user, ensure=False) if pc.current_user_id else None,
            'current_guest_name': pc.current_guest_name,
            'current_login_via_override': pc.current_login_via_override,
            'agent': agent,
        })
    return rows


def apply_pc_snapshot(rows):
    """CLOUD: write the lab server's PC state into the real PC rows."""
    from labs.models import PC
    from . import agents, replica

    now = timezone.now()
    cutoff = now - datetime.timedelta(seconds=agents.heartbeat_timeout())
    for r in rows:
        pc = PC.objects.filter(lab__name=r.get('lab_name'), pc_id=r.get('pc_id')).first()
        if pc is None:  # its configuration has not been replicated yet; next snapshot
            continue
        if AgentState.objects.filter(pc=pc, via='direct', last_heartbeat__gte=cutoff).exists():
            continue  # the agent is reporting straight to the cloud: that is newer than this snapshot
        user = replica.resolve('accounts.User', r['current_user_uuid']) if r.get('current_user_uuid') else None
        last_active = r.get('last_active')
        PC.objects.filter(pk=pc.pk).update(
            status=(r.get('status') if r.get('status') in ('online', 'offline', 'in_use') else pc.status),
            last_active=parse_datetime(last_active) if last_active else None,
            current_user=user,
            current_guest_name=(r.get('current_guest_name') or '')[:150],
            current_login_via_override=bool(r.get('current_login_via_override')),
        )
        agent = r.get('agent')
        if agent:
            age = agent.get('heartbeat_age')
            AgentState.objects.update_or_create(pc=pc, defaults=dict(
                via='relay', relay_state=(agent.get('state') or '')[:20],
                hostname=(agent.get('hostname') or '')[:100], agent_ip=(agent.get('agent_ip') or '')[:45],
                agent_version=(agent.get('agent_version') or '')[:30],
                active_server=(agent.get('active_server') or '')[:10],
                edge_reachable=agent.get('edge_reachable'), cloud_reachable=agent.get('cloud_reachable'),
                locked=agent.get('locked'), ui_running=bool(agent.get('ui_running', True)),
                queue_depth=int(agent.get('queue_depth') or 0),
                last_heartbeat=(now - datetime.timedelta(seconds=age)) if age is not None else None,
            ))
    mark_edge_seen()


def mark_edge_seen():
    SyncState.objects.update_or_create(
        key=EDGE_LAST_SEEN_KEY, defaults={'value': timezone.now().isoformat()},
    )


def edge_last_seen():
    row = SyncState.objects.filter(key=EDGE_LAST_SEEN_KEY).first()
    return parse_datetime(row.value) if row and row.value else None
