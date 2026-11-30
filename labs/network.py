"""
Actually talks to the PCs on the network to find out if they're really on/off —
instead of just trusting whatever status was last typed in manually.

Uses the OS's own `ping` command (works on Windows and Linux without needing
admin/root rights), run in parallel across all PCs so checking a whole lab
takes about as long as pinging one machine, not all of them one by one.
"""
import platform
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from django.conf import settings
from django.utils import timezone


def _ping_once(ip_address, timeout_seconds=1):
    """Returns True if the host replies to a single ping, False otherwise."""
    if not ip_address:
        return None  # no IP on file — can't check, caller should leave status alone

    system = platform.system().lower()
    if system == 'windows':
        # -n 1 = one echo request, -w = timeout in milliseconds
        cmd = ['ping', '-n', '1', '-w', str(int(timeout_seconds * 1000)), ip_address]
    else:
        # -c 1 = one echo request, -W = timeout in seconds (Linux); macOS uses -t
        cmd = ['ping', '-c', '1', '-W', str(int(timeout_seconds)), ip_address]

    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_seconds + 2,
        )
        return result.returncode == 0
    except Exception:
        return False


NO_REMOTE_ON_CLOUD = 'Lab PCs can only be controlled from the lab server, not from the cloud.'


def _on_cloud():
    return getattr(settings, 'CLOUD_SYNC_ROLE', 'edge') == 'cloud'


def check_pc(pc):
    """Ping one PC and return (pc, is_reachable_or_None)."""
    return pc, _ping_once(pc.ip_address)


def supports_timed_unlock(pc):
    """Ask the Agent if it supports a bounded unlock BEFORE evicting anyone.

    Older Agents implement /override-warning but not /unlock-timed. Without
    this preflight, an override of an occupied PC could lock the current
    user's screen and only afterwards learn the replacement cannot unlock.
    """
    if _on_cloud() or not pc.ip_address:
        return False
    import json
    import urllib.request
    try:
        port = getattr(settings, 'PC_AGENT_PORT', 5555)
        url = f'http://{pc.ip_address}:{port}/ping'
        with urllib.request.urlopen(url, timeout=getattr(settings, 'PC_AGENT_TIMEOUT_SECONDS', 4)) as response:
            payload = json.loads(response.read().decode('utf-8'))
        return payload.get('ok') is True and payload.get('timed_unlock') is True
    except Exception:
        return False


def _post_to_agent(url, fields, timeout):
    """POST `fields` plus the shared secret to a lab PC agent and return the
    HTTP status. Signs with the current secret; only if the agent answers 403
    (it still has an older secret during a rotation) is the request retried
    with each value in PC_AGENT_PREVIOUS_SECRETS. Other errors propagate to
    the caller's existing handling unchanged."""
    import json
    import urllib.error
    import urllib.request
    from labs.agent_auth import outbound_secrets

    rejected = None
    for secret in outbound_secrets():
        request = urllib.request.Request(
            url, data=json.dumps({'secret': secret, **fields}).encode('utf-8'),
            headers={'Content-Type': 'application/json'}, method='POST',
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status
        except urllib.error.HTTPError as e:
            if e.code != 403:
                raise
            rejected = e
    raise rejected


def unlock_pc(pc, duration_minutes=None):
    if _on_cloud():
        return False, NO_REMOTE_ON_CLOUD
    return _unlock_pc(pc, duration_minutes=duration_minutes)


def _unlock_pc(pc, duration_minutes=None):
    """
    Tells this specific lab PC to release its own lock/kiosk screen, once a
    student's Student ID and password have been verified.

    Internet-cafe style: the server doesn't log into the PC or run anything
    on it directly. Instead it sends a small signed HTTP request to the
    agent running locally on that PC (see lab_pc_agent/agent.py), addressed
    with the PC's own ip_address. The agent is the one that actually knows
    how to unlock that machine (Windows lock screen, kiosk browser, etc.)
    and runs the real command itself, locally.

    Falls back to settings.PC_UNLOCK_COMMAND (run on the server itself) only
    if the agent can't be reached — useful for local testing, or a lab where
    the server IS one of the PCs.

    Timed manual actions use /unlock-timed (not /unlock), so an old agent
    cannot silently accept the request while ignoring the time limit.

    Returns (success: bool, message: str). A False success still means the
    student was verified; it only means the unlock signal didn't get through
    (e.g. agent not running yet, PC offline, wrong IP on file).
    """
    from django.conf import settings
    import json
    import urllib.request
    import urllib.error

    if pc.ip_address:
        port = getattr(settings, 'PC_AGENT_PORT', 5555)
        timeout = getattr(settings, 'PC_AGENT_TIMEOUT_SECONDS', 4)
        route = 'unlock-timed' if duration_minutes is not None else 'unlock'
        url = f'http://{pc.ip_address}:{port}/{route}'
        command = {}
        if duration_minutes is not None:
            from labs.access_expiry import get_duration_minutes
            command['duration_minutes'] = get_duration_minutes(duration_minutes)
        try:
            status = _post_to_agent(url, command, timeout)
            if 200 <= status < 300:
                return True, f'Unlock signal sent to agent at {pc.ip_address}.'
            return False, f'Agent at {pc.ip_address} responded with status {status}.'
        except urllib.error.HTTPError as e:
            if e.code == 403:
                return False, f'Agent at {pc.ip_address} rejected the request — check PC_AGENT_SHARED_SECRET matches on both sides.'
            if e.code == 404 and duration_minutes is not None:
                return False, 'PC Agent needs an update to support timed unlocks (/unlock-timed not available).'
            return False, f'Agent at {pc.ip_address} returned an error: {e.code} {e.reason}'
        except urllib.error.URLError as e:
            return False, f'Could not reach agent at {pc.ip_address}:{port} — is the agent running on that PC? ({e.reason})'
        except Exception as e:
            return False, f'Unlock request to {pc.ip_address} failed: {e}'

    # No IP on file for this PC — fall back to a server-local command, if any.
    if duration_minutes is not None:
        return False, 'Timed access requires a reachable CompuLab Agent; server-local fallback cannot enforce an expiry.'
    command = getattr(settings, 'PC_UNLOCK_COMMAND', None)
    if not command:
        return False, 'This PC has no IP address on file and no PC_UNLOCK_COMMAND fallback is configured — the student was verified but nothing was unlocked.'

    system = platform.system().lower()
    try:
        subprocess.run(
            command,
            shell=(system == 'windows'),
            timeout=10,
            check=True,
        )
        return True, 'Unlock command executed on the server (fallback — no IP on file for this PC).'
    except Exception as e:
        return False, f'Fallback unlock command failed: {e}'


def send_override_warning(pc, admin_name, seconds):
    if _on_cloud():
        return False, NO_REMOTE_ON_CLOUD
    return _send_override_warning(pc, admin_name, seconds)


def _send_override_warning(pc, admin_name, seconds):
    """
    Tells the agent on this PC to show an on-screen countdown warning
    before an Admin/In-Charge Override forcibly ends the current user's
    session — gives them `seconds` to notice and save their work before
    the agent auto-locks the PC on its own (see agent.py's WarningBanner
    and LockScreen.start_override_countdown()).

    Fire-and-forget in spirit: if this fails (agent offline, wrong IP,
    etc.) the override still proceeds on schedule from the server's side
    — the PC just won't have shown a warning first. Returns
    (success: bool, message: str).
    """
    from django.conf import settings
    import json
    import urllib.request
    import urllib.error

    if not pc.ip_address:
        return False, 'This PC has no IP address on file — cannot send a warning.'

    port = getattr(settings, 'PC_AGENT_PORT', 5555)
    timeout = getattr(settings, 'PC_AGENT_TIMEOUT_SECONDS', 4)
    url = f'http://{pc.ip_address}:{port}/override-warning'
    try:
        status = _post_to_agent(url, {'seconds': seconds, 'admin_name': admin_name}, timeout)
        if 200 <= status < 300:
            return True, f'Warning sent to agent at {pc.ip_address}.'
        return False, f'Agent at {pc.ip_address} responded with status {status}.'
    except urllib.error.HTTPError as e:
        if e.code == 403:
            return False, f'Agent at {pc.ip_address} rejected the request — check PC_AGENT_SHARED_SECRET matches on both sides.'
        return False, f'Agent at {pc.ip_address} returned an error: {e.code} {e.reason}'
    except urllib.error.URLError as e:
        return False, f'Could not reach agent at {pc.ip_address}:{port} — is the agent running on that PC? ({e.reason})'
    except Exception as e:
        return False, f'Warning request to {pc.ip_address} failed: {e}'


def _send_power_signal(pc, path, action_label):
    if _on_cloud():
        return False, NO_REMOTE_ON_CLOUD
    return _do_send_power_signal(pc, path, action_label)


def _do_send_power_signal(pc, path, action_label):
    """
    Shared sender for shutdown_pc()/restart_pc() — same internet-cafe-style
    approach as unlock_pc()/send_override_warning(): the server never
    touches the PC directly, it just sends a small signed HTTP request to
    the agent running locally on that PC, which is the one that actually
    knows how to power itself off/restart (see lab_pc_agent/agent.py's
    execute_power_command()).

    Returns (success: bool, message: str). success only means the signal
    reached the agent — the PC still takes ~30s to actually shut down/
    restart after that (see the agent's grace period).
    """
    from django.conf import settings
    import json
    import urllib.request
    import urllib.error

    if not pc.ip_address:
        return False, 'This PC has no IP address on file — cannot send a remote power command.'

    port = getattr(settings, 'PC_AGENT_PORT', 5555)
    timeout = getattr(settings, 'PC_AGENT_TIMEOUT_SECONDS', 4)
    url = f'http://{pc.ip_address}:{port}/{path}'
    try:
        status = _post_to_agent(url, {}, timeout)
        if 200 <= status < 300:
            return True, f'{action_label} signal sent to agent at {pc.ip_address}.'
        return False, f'Agent at {pc.ip_address} responded with status {status}.'
    except urllib.error.HTTPError as e:
        if e.code == 403:
            return False, f'Agent at {pc.ip_address} rejected the request — check PC_AGENT_SHARED_SECRET matches on both sides.'
        return False, f'Agent at {pc.ip_address} returned an error: {e.code} {e.reason}'
    except urllib.error.URLError as e:
        return False, f'Could not reach agent at {pc.ip_address}:{port} — is the agent running on that PC? ({e.reason})'
    except Exception as e:
        return False, f'{action_label} request to {pc.ip_address} failed: {e}'


def shutdown_pc(pc):
    """Tells the agent on this PC to power it off (30s grace period)."""
    return _send_power_signal(pc, 'shutdown', 'Shutdown')


def restart_pc(pc):
    """Tells the agent on this PC to restart it (30s grace period)."""
    return _send_power_signal(pc, 'restart', 'Restart')


def lock_pc(pc):
    """
    Tells the agent on this PC to immediately re-show its lock screen —
    the same '/lock' signal the offline Manual PC Control tool
    (lab_pc_agent/manual_unlock.html) already sends, just triggered here
    from the web dashboard instead. The agent notifies the server itself
    once it locks (reason='remote_lock' — see agent.py's poll_queue),
    which clears pc.current_user/current_session, so nothing needs to be
    updated on this end beyond sending the signal.
    """
    return _send_power_signal(pc, 'lock', 'Lock')


PING_CACHE_SECONDS = 120


def ping_cache_key(pc_pk):
    return f'pc_ping:{pc_pk}'


def last_ping(pc_pk):
    """The last ping answer for a PC (True / False), or None if not pinged lately.
    Detail only: it explains WHY a PC is Offline (on but its agent stopped)."""
    from django.core.cache import cache
    return cache.get(ping_cache_key(pc_pk))


def refresh_pc_statuses(pcs, *, startup_grace=False):
    """
    Applies the connection rule (labs.pc_monitor) to every PC in `pcs` and
    updates its automatic status:

      * agent heartbeat current        -> Online  (an Offline PC comes back)
      * heartbeat expired / never sent -> Offline (an In Use PC's session is
                                          closed at its last activity)

    PCs with an IP address on file are also pinged (in parallel); the answer
    is kept only as detail for the status line ("answers ping but its agent
    is not reporting"). A ping reply never makes a PC Online / Available, and
    a lost ping never makes a PC with a live agent Offline - so the two can no
    longer fight over the status.

    Maintenance / Has issue (manual statuses of old records) are left alone.
    startup_grace: used by the background checker; right after a server
    restart nobody is expired until agents had a full timeout to reconnect.

    Returns {'checked': n, 'online': n, 'offline': n, 'skipped': n}.
    """
    from django.core.cache import cache
    from django.db import transaction
    from labs.models import PC
    from labs.pc_monitor import fresh_pc_ids, in_startup_grace

    pcs = list(pcs)
    summary = {'checked': 0, 'online': 0, 'offline': 0, 'skipped': 0}
    if not pcs or _on_cloud():  # the cloud cannot see the lab; it shows what the lab reports
        return summary

    pingable = [pc for pc in pcs if pc.ip_address]
    if pingable:
        with ThreadPoolExecutor(max_workers=min(32, max(4, len(pingable)))) as pool:
            for pc, reachable in pool.map(lambda pc: check_pc(pc), pingable):
                if reachable is not None:
                    cache.set(ping_cache_key(pc.pk), bool(reachable), PING_CACHE_SECONDS)

    now = timezone.now()
    fresh = fresh_pc_ids([pc.pk for pc in pcs], now)
    hold_expiry = startup_grace and in_startup_grace()
    for pc in pcs:
        summary['checked'] += 1
        connected = pc.pk in fresh
        summary['online' if connected else 'offline'] += 1
        previous_status = pc.status
        update_fields = ['status']
        cut_off = None   # (who, when) if an in-use PC just lost its connection

        if connected:
            if pc.status not in ('offline', None):
                continue          # online / in_use / maintenance / issue: nothing to restore
            pc.status = 'online'
            pc.last_active = now
            update_fields.append('last_active')
        else:
            if hold_expiry or pc.status not in ('online', 'in_use'):
                continue
            if pc.status == 'in_use':
                # The agent of a signed-in PC went silent (shut down, crashed,
                # cable pulled): the session is over. Clear everything tying
                # the PC to that user / guest / reservation.
                from labs.occupancy import describe_occupant, last_activity_or_now
                cut_off = (describe_occupant(pc), last_activity_or_now(pc, now))
                pc.current_user = None
                pc.current_session = None
                pc.current_guest_name = ''
                pc.manual_access_expires_at = None
                pc.current_login_via_override = False
                update_fields += ['current_user', 'current_session', 'current_guest_name',
                                  'manual_access_expires_at', 'current_login_via_override']
            pc.status = 'offline'

        # The background checker, a "Check now" click, a second server process
        # or a heartbeat may have changed this PC meanwhile. Lock the row and
        # apply the transition only if it still has the status we read and the
        # heartbeat still says the same; exactly one caller wins, so exactly
        # one offline / online notification is sent.
        transitioned = False
        with transaction.atomic():
            current = PC.objects.select_for_update().filter(pk=pc.pk).values_list('status', flat=True).first()
            still = (pc.pk in fresh_pc_ids([pc.pk])) == connected
            if current == previous_status and still:
                pc.save(update_fields=update_fields)
                transitioned = True
                if cut_off is not None:
                    _close_unreachable_session(pc, *cut_off)

        if transitioned:
            from notifications import services as notify_service
            if pc.status == 'offline' and previous_status in ('online', 'in_use'):
                notify_service.notify_pc_offline(pc)
            elif pc.status == 'online' and previous_status == 'offline':
                notify_service.notify_pc_online(pc)

    return summary


def _close_unreachable_session(pc, who, ended_at):
    """An in-use PC stopped answering (power cut, crash, cable pulled): its
    session ends at the last activity the agent reported, so attendance and
    the activity log show a logout time instead of an open session."""
    from accounts.models import ActivityLog
    from labs.occupancy import close_open_checkins
    close_open_checkins(pc, at=ended_at)
    ActivityLog.objects.create(
        actor=None, action='pc_lock', pc=pc, target_identifier=who[:150],
        details=(
            f"Session on {pc.pc_id} closed automatically (PC unreachable): {pc.pc_id} ({pc.lab.name}) stopped "
            f"answering while {who} was logged in (power loss, crash or network cut). Logout recorded at "
            f"{timezone.localtime(ended_at):%H:%M:%S}, the last activity its agent reported."
        ),
    )


def release_expired_pc_sessions():
    """
    Safety net for PCs stuck showing "in use" long after they should have
    auto-relocked. Normally a PC's current_user/current_session get cleared
    by the agent calling pc-agent-end-session/pc-agent-logout when its own
    local Tkinter timer fires (see lab_pc_agent/agent.py's _auto_relock).
    That's a client-side, best-effort call with no retry (see
    notify_end_session_sync) — so if the agent crashes, the PC loses power,
    or the network hiccups at exactly the wrong moment, the server never
    hears about it and the stale "in use by <name>" sticks around forever.
    refresh_pc_statuses() only catches the case where the PC stops
    responding to ping entirely; a PC that's still up and reachable but
    whose agent silently failed to report back is NOT caught by that check,
    which is what this function is for.

    Three cases, checked in order, each with its own grace period — the
    first one that applies wins:
      1. The agent's activity heartbeat has gone quiet for
         STALE_HEARTBEAT_MINUTES. While a PC is genuinely unlocked and in
         use, its agent reports real activity roughly every 8 seconds (see
         agent.py's start_activity_reporting / pc_agent_activity_api),
         which bumps PC.last_active every time. If that heartbeat stops
         while the PC is still marked in_use, the machine itself is most
         likely fine (still powered on, still on the network — see
         refresh_pc_statuses() above for the separate "PC itself went
         unreachable" case) but its *agent process* crashed, was killed,
         or otherwise stopped running. This is the fast, general-purpose
         check — it doesn't need a reservation on file and doesn't need to
         wait for a scheduled end time, so it catches an agent dying
         partway through an otherwise-long reservation instead of leaving
         the PC stuck for the rest of it. Depends on
         activity_report_interval_seconds staying enabled (non-zero) in
         each PC's agent_config.json — a lab that deliberately disables
         activity reporting for privacy loses this fast check and falls
         back to cases 2/3 below.
      2. PC has a current_session on file — release once
         session.end datetime + STALE_PC_GRACE_MINUTES has passed. This is
         the common case (a real reservation that should have ended).
      3. PC is in_use/current_user or current_guest_name set but has NO
         current_session (e.g. Manual Unlock, or an Override where no
         active_session existed) — there's no defined end time to check
         against, so fall back to last_active + STALE_PC_FALLBACK_HOURS
         instead, a much longer grace period since we're guessing.

    Each release is logged to ActivityLog (actor=None, since this is the
    system doing it, not a person) so it's visible in the same audit trail
    as a normal lock/unlock, distinguishable by its details text.

    Returns the number of PCs released.
    """
    from labs.models import PC
    from accounts.models import ActivityLog

    # Thresholds and rules: stuck_session_reason() below (shared with the
    # manual Force Release action).
    now = timezone.localtime()
    released = 0

    stuck_pcs = PC.objects.filter(status='in_use').select_related(
        'lab', 'current_user', 'current_session'
    )

    for pc in stuck_pcs:
        expiry_reason = stuck_session_reason(pc, now)
        if not expiry_reason:
            continue

        outgoing_name = pc.current_user.display_name if pc.current_user else (pc.current_guest_name or 'someone')
        # The session ends at the last activity the agent reported (not at
        # this sweep), so attendance shows when the person really stopped.
        from labs.occupancy import last_activity_or_now
        ended_at = last_activity_or_now(pc)

        ActivityLog.objects.create(
            actor=None,
            action='pc_lock',
            target_identifier=pc.current_user.id_number if pc.current_user else '',
            pc=pc,
            details=(
                f"Session on {pc.pc_id} closed automatically (agent stopped reporting); logout recorded at "
                f"{timezone.localtime(ended_at):%H:%M:%S}. "
                f"{pc.pc_id} ({pc.lab.name}) auto-released by the system — still showed "
                f"\"in use by {outgoing_name}\", {expiry_reason}, and the agent never reported "
                f"the session as over (likely a crash, power loss, or dropped connection on the "
                f"lab PC). No warning was shown on that PC's screen since this runs entirely on "
                f"the server."
            ),
        )
        release_session_references(pc, ended_at)
        released += 1

    return released


def has_session_references(pc):
    """The server still records someone on this PC (whatever its status)."""
    return bool(pc.status == 'in_use' or pc.current_user_id or pc.current_session_id or pc.current_guest_name)


def stuck_session_reason(pc, now=None):
    """Why `pc` holds a CONFIRMED stuck session, or '' if it does not.

    The one definition shared by the automatic safety net above
    (release_expired_pc_sessions) and the manual Force Release action, using
    the configured thresholds only:
      1. its agent's activity heartbeat has been silent for
         STALE_HEARTBEAT_MINUTES (a shorter gap is a normal delay), or
      2. its reservation ended more than STALE_PC_GRACE_MINUTES ago, or
      3. with no reservation on file, it has been inactive for
         STALE_PC_FALLBACK_HOURS.
    A PC with no session references is never stuck, and neither is timed
    Override / guest access (manual_access_expires_at): it has its own
    deadline and retrying lock signal (labs.access_expiry). A normal,
    recently active session never qualifies.
    """
    if not has_session_references(pc) or pc.manual_access_expires_at is not None:
        return ''
    heartbeat_minutes = getattr(settings, 'STALE_HEARTBEAT_MINUTES', 5)
    grace_minutes = getattr(settings, 'STALE_PC_GRACE_MINUTES', 15)
    fallback_hours = getattr(settings, 'STALE_PC_FALLBACK_HOURS', 4)
    now = now or timezone.localtime()
    session = pc.current_session

    if pc.last_active and now >= pc.last_active + timedelta(minutes=heartbeat_minutes):
        return (
            f"no activity heartbeat from its agent in over {heartbeat_minutes} minutes "
            f"(last heard from at {timezone.localtime(pc.last_active).strftime('%H:%M:%S')}), "
            f"even though the PC itself is still reachable — the agent almost certainly "
            f"crashed or was closed"
        )
    if session is not None:
        # session.date/end_time are plain date/time fields (no timezone info
        # of their own): combine, then attach the configured timezone.
        naive_end = timezone.datetime.combine(session.date, session.end_time)
        session_end = timezone.make_aware(naive_end, timezone.get_current_timezone())
        if now >= session_end + timedelta(minutes=grace_minutes):
            return "well past when the reservation should have ended"
        return ''
    if pc.current_user_id or pc.current_guest_name:
        # No session on file to check an end time against (Manual Unlock /
        # an Override with no active session): a longer, conservative grace.
        if pc.last_active and now >= pc.last_active + timedelta(hours=fallback_hours):
            return f"inactive for over {fallback_hours} hours with no reservation on file to check against"
    return ''


def stuck_session_token(pc):
    """Fingerprint of the session a Force Release confirmation was shown for
    (who / which reservation / which open check-ins). If anyone logs in, the
    reservation changes, or the session is released in the meantime, the
    token changes and an outdated confirmation is refused."""
    import hashlib
    from scheduling.models import SessionCheckIn
    open_rows = list(SessionCheckIn.objects.filter(pc_id=pc.pk, checked_out_at__isnull=True)
                     .order_by('pk').values_list('pk', flat=True))
    raw = f'{pc.pk}|{pc.current_user_id}|{pc.current_session_id}|{pc.current_guest_name}|{open_rows}'
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def release_session_references(pc, ended_at, ended_by=None):
    """Clear a stuck session's SERVER-SIDE references on `pc` (row should be
    locked by the caller when a person triggers it). Open check-ins end at
    `ended_at` (the last reported activity), so attendance stays accurate;
    check-in, reservation and activity history are kept. Nothing is sent to
    the PC. Its automatic status is only moved off "In Use" (there is no
    session any more), exactly as the automatic release always did; pings
    and agent heartbeats keep deciding Available / Offline from here. PC
    Condition (issue / maintenance restrictions) is never touched."""
    from labs.occupancy import close_open_checkins
    close_open_checkins(pc, at=ended_at, ended_by=ended_by)
    if pc.status == 'in_use':
        pc.status = 'online'
    pc.current_user = None
    pc.current_session = None
    pc.current_guest_name = ''
    pc.manual_access_expires_at = None
    pc.current_login_via_override = False
    pc.save(update_fields=['status', 'current_user', 'current_session', 'current_guest_name',
                           'manual_access_expires_at', 'current_login_via_override'])


def auto_lock_after_hours():
    """
    Locks every PC still logged in past its lab's closing time (see Lab,
    set on Manage Labs) — called on the same background loop as
    refresh_pc_statuses()/release_expired_pc_sessions(), so no separate
    cron/Task Scheduler entry is needed.

    Deliberately narrow about WHICH sessions it touches: only a normal,
    reservation-based login (current_user set, current_login_via_override
    False, no current_guest_name) gets auto-locked. A PC whose current
    session started via Override Check-In (current_login_via_override
    True) or a Guest walk-in / Manual Unlock (current_guest_name set) is
    left alone — those two flows exist specifically to work outside the
    normal schedule, so a lab being "closed" on paper shouldn't cut them
    off. See scheduling._slot_error for the matching exemption on the
    reservation-creation side.

    Operating days (labs.operating_schedule): the trigger stays the closing
    time on EVERY day, closed days included. Normal check-in is already
    refused on a closed day, so the only normal login that can be active on
    one is a session that began before an Admin closed that day; it is not
    cut off mid-session the moment the schedule is saved, but it is locked
    at closing time like any other day (and the agent re-locks at the
    reservation's own end time anyway).

    Sends the same '/lock' signal the admin dashboard's Lock button does
    (see lock_pc() above) — a real signal to the agent, not just a status
    flip on the server, so the PC's screen actually re-locks. A PC with no
    IP address on file is skipped (nothing to send the signal to) and
    logged as such.
    """
    from labs.models import Lab, PC
    from accounts.models import ActivityLog

    now_time = timezone.localtime().time()
    locked = 0

    for lab in Lab.objects.all():
        if now_time < lab.closing_time:
            continue  # still within this lab's operating hours

        pcs = (
            PC.objects.filter(lab=lab, status='in_use', current_login_via_override=False)
            .exclude(current_guest_name__gt='')
            .select_related('lab', 'current_user')
        )
        for pc in pcs:
            if not pc.ip_address:
                continue  # nothing to send the lock signal to

            success, detail = lock_pc(pc)
            who = pc.current_user.display_name if pc.current_user else 'someone'
            ActivityLog.objects.create(
                actor=None,
                action='pc_lock',
                target_identifier=pc.current_user.id_number if pc.current_user else '',
                pc=pc,
                details=(
                    f"{pc.pc_id} ({lab.name}) auto-locked — {lab.name} closes at "
                    f"{lab.closing_time.strftime('%I:%M %p').lstrip('0')} and {who}'s session "
                    f"was still active."
                    + ('' if success else f' Signal did not go through: {detail}')
                ),
            )
            if success:
                locked += 1

    return locked


_checker_started = False  # guards against starting the loop twice in one process


def start_background_status_checker():
    """
    Starts a daemon thread that keeps pinging every PC with an IP address on
    file, on a loop, for as long as the server is running — so PC statuses
    stay accurate automatically and nobody has to click "Check status now".
    Also runs release_expired_pc_sessions() on the same loop, so PCs stuck
    showing a stale "in use by <name>" (see that function's docstring) get
    cleared automatically too, without needing a ping/reachability signal.
    Also runs auto_lock_after_hours() on the same loop, so a PC still
    logged in past its lab's closing time gets locked automatically —
    see that function's docstring for the Override/Guest exemption.

    Safe to call more than once: only the first call actually starts a
    thread. Meant to be called once from labs.apps.LabsConfig.ready().
    """
    global _checker_started
    if _checker_started:
        return
    _checker_started = True

    from django.conf import settings
    interval = getattr(settings, 'PC_STATUS_CHECK_INTERVAL_SECONDS', 60)

    def _loop():
        # Import here (not at module load time) so this only touches the DB
        # once Django is fully set up.
        from django.db import connections
        from labs.models import PC

        # Do an initial check shortly after startup, then settle into the
        # regular interval, so the dashboard isn't stale for the first
        # minute after the server (re)starts.
        time.sleep(5)
        while True:
            try:
                # every registered PC: the connection comes from the agent
                # heartbeat, so a PC without an IP on file is monitored too
                refresh_pc_statuses(PC.objects.select_related('lab'), startup_grace=True)
                from labs.access_expiry import expire_timed_pc_access
                expire_timed_pc_access()
                release_expired_pc_sessions()
                auto_lock_after_hours()
            except Exception:
                # A transient DB hiccup or ping failure shouldn't kill the
                # background loop — just try again next interval.
                pass
            finally:
                # Each Django DB connection is only meant to be used by the
                # thread/request that opened it; close it out here so this
                # long-lived thread doesn't hold a stale/broken connection
                # between checks.
                connections.close_all()
            time.sleep(interval)

    thread = threading.Thread(target=_loop, name='pc-status-auto-checker', daemon=True)
    thread.start()