"""Lab In-Charge dashboard: the eight summary cards and the PC Status Map.

Read-only. Every number reuses the rule of the page its card opens, and the
card links there with the filter that lists exactly the counted records:

  PCs Available        PC.status online (not In Use / Offline) and not restricted
                       -> PC Power Status ?status=available
  PCs In Use           PC.status in_use               -> ?status=in_use
  PCs Offline          PC.status offline              -> ?status=offline
  Restricted PCs       restriction_reasons(): a blocker (labs.pc_restrictions.
                       blockers_for) or the PC's saved restriction, each PC once
                       (an offline PC can be Offline AND Restricted)
                                                      -> ?status=restricted
  Today's Reservations approved bookings (Session rows; pending and declined
                       requests never become one) in the lab today, incl.
                       finished ones; "N upcoming" = not started yet
                                                      -> Lab Schedule, today
  Attendance Rate      accounts.attendance.dashboard (the per-class rule of
                       Reporting & Analytics): started rostered classes today
                                                      -> Analytics, today
  Open Issues          Issue in the lab, not Resolved, not archived
                                                      -> Reported Issues ?status=unresolved
  Equipment Checks     scheduled maintenance (MaintenanceLog) planned for today
                       and not completed; overdue = planned before today
                                                      -> Maintenance Logs ?due=today

Scope: only User.assigned_lab of a Lab In-Charge; no lab -> nothing (never
every lab). PC.status is only read: rendering never writes a power status.
"""
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

POWER_FILTERS = ('available', 'in_use', 'offline', 'restricted')


# --------------------------------------------------------------------------- shared filters
def restriction_reasons(pcs):
    """{pc_id: [(kind, text), ...]} for the restricted PCs among `pcs` (PC objects).

    Restricted = what keeps a PC out of use under the existing rules:
      * a blocker from labs.pc_restrictions.blockers_for() (blocking issue,
        active maintenance, required equipment under maintenance / with an
        issue / missing / retired without replacement), or
      * the PC's saved restriction (PC.condition) as labs.pc_state.usable()
        reads it: Under maintenance, or Has issue not tied to an issue record.
        The automatic sync sets and clears it (refresh_pc / release_restriction),
        so the count follows the existing return-to-service workflow.
    Each PC appears once, however many reasons it has."""
    from labs.pc_restrictions import blockers_for
    pcs = list(pcs)
    found = {pc_id: list(reasons) for pc_id, reasons in blockers_for([pc.pk for pc in pcs]).items() if reasons}
    for pc in pcs:
        if pc.condition == 'maintenance' or (pc.condition == 'issue' and not pc.condition_issue_id):
            kind = 'maintenance' if pc.condition == 'maintenance' else 'issue'
            text = (f'Workstation restriction: {pc.get_condition_display()}'
                    + (f' ({pc.condition_reason})' if pc.condition_reason else '') + '.')
            if not any(k == kind for k, _ in found.get(pc.pk, [])):
                found.setdefault(pc.pk, []).append((kind, text))
    return found


def filter_power_list(qs, value):
    """PC Power Status list filter for the dashboard's PC cards."""
    from labs.pc_monitor import power_q
    if value in ('in_use', 'offline'):
        return qs.filter(power_q(value))
    restricted = set(restriction_reasons(qs.select_related(None).only('pk', 'condition', 'condition_issue', 'condition_reason')))
    if value == 'restricted':
        return qs.filter(pk__in=restricted)
    if value == 'available':
        # same as the card: neither In Use nor Offline (by the connection rule), not restricted
        return qs.exclude(power_q('in_use')).exclude(power_q('offline')).exclude(pk__in=restricted)
    return qs


def due_checks(qs, due, today=None):
    """Maintenance Logs ?due=today / overdue: not completed, planned for today /
    before today (local date)."""
    today = today or timezone.localdate()
    if due == 'today':
        return qs.filter(completed=False, maintenance_date=today)
    if due == 'overdue':
        return qs.filter(completed=False, maintenance_date__lt=today)
    return qs


# --------------------------------------------------------------------------- the cards
def _attendance(sessions, now):
    """Today's attendance for the lab, exactly as Reporting & Analytics adds it up
    (accounts.attendance.dashboard.session_class_attendance per class, summed
    by class_attendance_rate). A class = a session with a roster."""
    from accounts.attendance.dashboard import class_attendance_rate, session_class_attendance
    from accounts.attendance.policy import session_phase

    classes = [s for s in sessions if s.roster_id]
    started = [s for s in classes if session_phase(s, now) != 'upcoming']
    out = {'classes': len(classes), 'eligible': len(started), 'attended': 0, 'expected': 0,
           'pct': None, 'state': 'ok', 'message': ''}
    if not classes:
        out.update(state='na', message='N/A — No classes today')
        return out
    if not started:
        out.update(state='na', message='N/A — Classes not yet started')
        return out
    pairs = [session_class_attendance(s) for s in started]
    out['attended'] = sum(a for a, _ in pairs)
    out['expected'] = sum(e for _, e in pairs)
    # The shared rate; with nothing expected it is 0 there (no division by zero),
    # so the report and this card show the same figure.
    out['pct'] = class_attendance_rate(pairs)
    if not out['expected']:
        out.update(state='no_expected', message='No expected students')
    return out


NL = chr(10)   # tooltip line break


def _short_reason(kind, text, gap_labels):
    """The tile badge wording for one blocker of labs.pc_restrictions.blockers_for().

    A missing / unavailable required component uses the exact label PC Power
    Status shows for it (labs.pc_restrictions.component_gaps: "Missing required
    keyboard", "Required monitor missing"); the other blockers get a few words."""
    if text in gap_labels:
        return gap_labels[text]
    if kind == 'maintenance':
        return 'Under maintenance'
    if text.startswith('Unresolved issue'):
        return 'Blocking issue'
    if text.startswith('Workstation restriction'):
        return 'Has issue'
    if 'marked Has issue' in text:
        return 'Required equipment has issue'
    return 'Required equipment unavailable'


def _map(pcs, blocked, running_now, gap_labels=None):
    """One tile per registered PC, in plain text: its PC Power Status state
    (Available / In Use / Offline; Reserved while a booking is running; Online
    when a restriction keeps it from use) and a badge only when something
    affects it: "Restricted · <reasons>" for a blocked PC, else "Has issue"
    (an issue that does not block use) or "Under maintenance" (maintenance of
    optional equipment, which does not restrict the PC)."""
    from labs.pc_state import workstation_indicators
    indicators = workstation_indicators([pc.pk for pc in pcs])
    tiles = []
    for pc in pcs:
        found = blocked.get(pc.pk) or []
        if pc.status == 'offline':
            state, label = 'offline', 'Offline'
        elif pc.status == 'in_use':
            state, label = 'in_use', 'In Use'
        elif found:
            state, label = 'online', 'Online'
        elif running_now:
            state, label = 'reserved', 'Reserved'
        else:
            state, label = 'available', 'Available'
        ind = indicators.get(pc.pk) or {}
        badges = []
        if found:
            short = list(dict.fromkeys(_short_reason(kind, text, gap_labels or {}) for kind, text in found))
            badges.append({'key': 'restricted', 'label': ' · '.join(['Restricted'] + short),
                           'title': NL.join(text for _, text in found)})
        elif ind.get('issue_reasons'):
            badges.append({'key': 'issue', 'label': 'Has issue', 'title': NL.join(ind['issue_reasons'])})
        elif ind.get('maintenance_reasons'):
            badges.append({'key': 'maintenance', 'label': 'Under maintenance',
                           'title': NL.join(ind['maintenance_reasons'])})
        tiles.append({'pc': pc, 'state': state, 'label': label, 'badges': badges, 'restricted': bool(found),
                      'detail_url': reverse('pc_linked_equipment', args=[pc.pk])})
    return tiles


def blocked_pcs(pcs, blocked):
    return [pc for pc in pcs if pc.pk in blocked]


def map_summary(tiles):
    """'3 PCs · 3 offline': the PC count and each state that actually occurs."""
    from collections import Counter
    if not tiles:
        return ''
    states = Counter(t['state'] for t in tiles)
    parts = [f"{len(tiles)} PC{'s' if len(tiles) != 1 else ''}"]
    for key, word in (('available', 'available'), ('in_use', 'in use'), ('reserved', 'reserved'),
                      ('online', 'online'), ('offline', 'offline')):
        if states[key]:
            parts.append(f'{states[key]} {word}')
    restricted = sum(t['restricted'] for t in tiles)
    if restricted:
        parts.append(f'{restricted} restricted')
    return ' · '.join(parts)


def dashboard_data(user, now=None):
    from issues.models import Issue
    from labs.models import PC, MaintenanceLog
    from labs.scope import maintenance_lab_q
    from scheduling.models import Session
    from accounts.attendance.policy import session_phase

    now = now or timezone.now()
    today = timezone.localtime(now).date()
    lab = user.assigned_lab if user.role == 'incharge' and user.assigned_lab_id else None
    data = {'lab': lab, 'today': today}
    if lab is None:
        return data

    from labs.pc_monitor import effective_status
    pcs = list(PC.objects.active().filter(lab=lab).select_related('agent_state').order_by('pc_id', 'pk'))
    for pc in pcs:            # display copy: an expired heartbeat reads Offline (never saved)
        pc.status = effective_status(pc, now)
    blocked = restriction_reasons(pcs)
    restricted = set(blocked)
    in_use = sum(pc.status == 'in_use' for pc in pcs)
    offline = sum(pc.status == 'offline' for pc in pcs)
    available = sum(pc.status not in ('in_use', 'offline') and pc.pk not in restricted for pc in pcs)

    sessions = list(Session.objects.filter(lab=lab, date=today).select_related('roster').order_by('start_time', 'pk'))
    phases = {s.pk: session_phase(s, now) for s in sessions}
    upcoming = sum(phase == 'upcoming' for phase in phases.values())
    running_now = any(phase == 'running' for phase in phases.values())

    open_issues = (Issue.objects.filter(lab=lab, archived_at__isnull=True).active()
                   .values('pk').distinct().count())
    checks = MaintenanceLog.objects.filter(maintenance_lab_q(lab.pk), maintenance_list_hidden=False)
    checks_today = due_checks(checks, 'today', today).count()
    checks_overdue = due_checks(checks, 'overdue', today).count()

    day = today.isoformat()
    total = len(pcs)
    from labs.pc_restrictions import component_gaps_for
    gap_labels = {gap['text']: gap['label']
                  for gaps in component_gaps_for([pc.pk for pc in blocked_pcs(pcs, blocked)]).values() for gap in gaps}
    tiles = _map(pcs, blocked, running_now, gap_labels)
    data.update({
        'total_pcs': total,
        'available': available, 'in_use': in_use, 'offline': offline, 'restricted': len(restricted),
        'reservations_today': len(sessions), 'reservations_upcoming': upcoming,
        'attendance': _attendance(sessions, now),
        'open_issues': open_issues,
        'checks_today': checks_today, 'checks_overdue': checks_overdue,
        'tiles': tiles, 'map_summary': map_summary(tiles),
        'running_now': running_now,
        'urls': {
            'available': f"{reverse('pc_status')}?status=available",
            'in_use': f"{reverse('pc_status')}?status=in_use",
            'offline': f"{reverse('pc_status')}?status=offline",
            'restricted': f"{reverse('pc_status')}?status=restricted",
            'reservations': f"{reverse('lab_schedule')}?date_from={day}&date_to={day}",
            'attendance': f"{reverse('analytics')}?range=custom&date_from={day}&date_to={day}&lab={lab.pk}",
            'issues': f"{reverse('issues')}?status=unresolved&lab={lab.pk}",
            'checks': f"{reverse('maintenance_logs')}?due=today",
            'checks_overdue': f"{reverse('maintenance_logs')}?due=overdue",
        },
    })
    return data
