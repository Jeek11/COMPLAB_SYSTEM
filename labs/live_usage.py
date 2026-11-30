"""Live Lab Usage card on PC Power Status: per-lab counts and a "what is
happening now" line, for the page AND its refresh API (one function, so
they can never disagree).

Counts use the same rules as the summary cards and the donut
(labs.pc_state.connectivity_counts): active PCs only (pass a queryset that
is already .active() and scoped), an expired heartbeat reads Offline, and
an online PC kept out of use is Blocked, not Available, so
in_use + available + blocked + offline == total.

The session line only explains who the logged-in users are; every one of
them is already counted as In Use in the bar. It never names a student or
shows an ID, only counts. A fixed number of queries for all labs together
(none per lab)."""
from django.db.models import Count
from django.utils import timezone
from django.utils.dateformat import time_format

SEGMENTS = (('in_use', 'in use'), ('available', 'available'), ('blocked', 'blocked'), ('offline', 'offline'))
# How someone got onto the PC (scheduling.SessionCheckIn.checkin_type).
ON_ROSTER = ('requester', 'roster')         # the class itself: its instructor or a roster student
STAFF_UNLOCK = ('override', 'guest')        # Override Check-In / Manual Unlock by an Admin or In-Charge


def _clock(t):
    return time_format(t, 'g:i A')


def _users(n):
    return f'{n} user{"" if n == 1 else "s"}'


def _person(user, fallback=''):
    """An instructor's name (never an email or ID)."""
    return (user.get_full_name().strip() if user else '') or fallback


def _class_label(roster):
    return roster.section or roster.course_code or roster.name


def _line(kind, icon, *parts):
    """parts: (text, muted) pairs, shown joined with " · "."""
    parts = [{'text': text, 'muted': muted} for text, muted in parts if text]
    return {'kind': kind, 'icon': icon, 'parts': parts, 'text': ' · '.join(p['text'] for p in parts)}


def session_line(sessions, occupants, now_time):
    """sessions: today's Sessions in one lab (start_time order);
    occupants: one (checkin_type or None, session_id or None, staff) per
    logged-in PC of the lab."""
    in_use = len(occupants)
    running = [s for s in sessions if s.start_time <= now_time <= s.end_time]
    running.sort(key=lambda s: (s.roster_id is None, s.start_time))       # a class with a roster first
    if running:
        s = running[0]
        until = (f'until {_clock(s.end_time)}', True)
        if s.roster_id:
            not_on_roster = sum(1 for kind, sid, _ in occupants if not (sid == s.pk and kind in ON_ROSTER))
            return _line('class', 'play', (_class_label(s.roster), False),
                         (s.subject or s.roster.subject, False),
                         (_person(s.instructor, s.requester_name), False), until,
                         (f'+{not_on_roster} not on roster' if not_on_roster else '', False))
        return _line('reservation', 'play', (s.get_requester_type_display(), False),
                     (s.requester_name or _person(s.instructor), False), until, (_users(in_use), False))
    if in_use:
        staff = sum(1 for _, _, is_staff in occupants if is_staff)
        if staff == in_use:
            return _line('staff', 'users', ('Staff unlock', False), (_users(in_use), False))
        if staff:
            return _line('walk_in', 'users', ('Walk-in', False), (f'{_users(in_use)} ({staff} via staff unlock)', False))
        return _line('walk_in', 'users', ('Walk-in', False), (_users(in_use), False))
    later = [s for s in sessions if s.start_time > now_time]
    nxt = later[0] if later else None
    return _line('idle', 'clock', ('No class right now', False),
                 (f'Next: {_clock(nxt.start_time)} {nxt.subject or nxt.get_requester_type_display()}' if nxt else '',
                  False))


def live_lab_usage(labs, pcs, now=None):
    """[{lab, lab_id, name, total, in_use, available, blocked, offline, pct,
    segments, session}] for every lab in `labs`, in that order. `pcs` must
    already be active (PC.objects.active()) and scoped like the page."""
    from labs.pc_monitor import power_q
    from labs.pc_state import blocked_pc_ids
    from scheduling.models import Session, SessionCheckIn

    now = timezone.localtime(now)
    labs = list(labs)
    lab_ids = [lab.pk for lab in labs]
    pcs = pcs.filter(lab_id__in=lab_ids).order_by()

    # Counts per lab: connectivity_counts()' rules, grouped by lab.
    counts = {row['lab_id']: row for row in pcs.values('lab_id').annotate(
        total=Count('pk'), in_use=Count('pk', filter=power_q('in_use')),
        offline=Count('pk', filter=power_q('offline')))}
    blocked = {}
    blocked_ids = blocked_pc_ids(pcs)
    if blocked_ids:
        for lab_id in pcs.filter(pk__in=blocked_ids).values_list('lab_id', flat=True):
            blocked[lab_id] = blocked.get(lab_id, 0) + 1

    # Who is on each logged-in PC: its open check-in (one per PC,
    # labs.occupancy.close_open_checkins), else what the PC itself records.
    in_use_pcs = list(pcs.filter(power_q('in_use')).values_list(
        'pk', 'lab_id', 'current_guest_name', 'current_login_via_override'))
    checkins = {}
    for ci in (SessionCheckIn.objects.filter(pc_id__in=[p[0] for p in in_use_pcs], checked_out_at__isnull=True)
               .order_by('pc_id', '-checked_in_at').values('pc_id', 'session_id', 'checkin_type')):
        checkins.setdefault(ci['pc_id'], ci)
    occupants = {}
    for pk, lab_id, guest_name, via_override in in_use_pcs:
        ci = checkins.get(pk)
        if ci:
            occ = (ci['checkin_type'], ci['session_id'], ci['checkin_type'] in STAFF_UNLOCK)
        else:
            occ = (None, None, bool(guest_name or via_override))
        occupants.setdefault(lab_id, []).append(occ)

    sessions = {}
    for s in (Session.objects.filter(lab_id__in=lab_ids, date=now.date())
              .select_related('roster', 'instructor').order_by('start_time', 'pk')):
        sessions.setdefault(s.lab_id, []).append(s)

    rows = []
    for lab in labs:
        c = counts.get(lab.pk, {'total': 0, 'in_use': 0, 'offline': 0})
        total, in_use, offline, n_blocked = c['total'], c['in_use'], c['offline'], blocked.get(lab.pk, 0)
        values = {'in_use': in_use, 'available': total - in_use - offline - n_blocked,
                  'blocked': n_blocked, 'offline': offline}
        rows.append({
            'lab': lab, 'lab_id': lab.pk, 'name': lab.name, 'total': total, **values,
            'pct': round(in_use / total * 100) if total else 0,
            'segments': [{'key': key, 'label': label, 'count': values[key],
                          'width': round(values[key] / total * 100, 3) if total else 0}
                         for key, label in SEGMENTS],
            'session': session_line(sessions.get(lab.pk, []), occupants.get(lab.pk, []), now.time()),
        })
    return rows


def as_json(rows):
    """The same rows for the refresh API (no model objects)."""
    return [{k: v for k, v in row.items() if k != 'lab'} for row in rows]
