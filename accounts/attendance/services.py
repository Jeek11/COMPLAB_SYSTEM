"""Instructor attendance calculations and session-log pagination.

Only this module calculates attendance totals. Views handle HTTP and templates
handle presentation; no database schema or access authorization changes.
"""

from accounts.models import ActivityLog
from accounts.attendance.policy import attendance_status_for_time, session_window


def _norm_id(id_number):
    """Canonical form of an ID number for matching purposes only (never
    for display). Check-in accepts an ID case-insensitively (see
    verify_reservation_and_check_in's use of id_number__iexact), but the
    roster/present/absent comparisons below used to compare the raw,
    as-typed ID against the roster's stored ID with exact-case string
    equality — so a student who checked in with different
    casing/whitespace than how their ID was entered on the roster (e.g.
    a CSV import) was recorded as present under their typed ID AND
    still listed as absent under their roster ID. Normalizing both sides
    before comparing fixes that false "Absent"."""
    return (id_number or '').strip().casefold()



# Keep the same exclusions as the PC unlock audit signal: some legacy code
# records an attempted/failed command with action="pc_unlock".
_FAILED_UNLOCK_MARKERS = (
    'unlock command did not run', "unlock command didn't run",
    'but the unlock command', 'no check-in was recorded',
    'was verified for', 'warning sent, then access will switch',
    'could not be unlocked', "couldn't be unlocked",
)


def _is_successful_pc_unlock(log):
    details = (getattr(log, 'details', '') or '').lower()
    return not any(marker in details for marker in _FAILED_UNLOCK_MARKERS)


# Prefixes labs.views writes on pc_unlock entries created by an Admin/In-Charge
# override ("Override by <name>: ...") or a failed timed override
# ("Timed override to <name> failed: ...").
_OVERRIDE_UNLOCK_PREFIXES = ('override by ', 'timed override to ')


def _is_override_unlock(log):
    details = (getattr(log, 'details', '') or '').lstrip().lower()
    return details.startswith(_OVERRIDE_UNLOCK_PREFIXES)


def _audit_marker(session):
    return f'[NOT_IN_SESSION:session={session.pk}]'


def _session_window(session):
    """Local, half-open scheduled session window: [start, end)."""
    from datetime import datetime
    from django.utils import timezone
    start = datetime.combine(session.date, session.start_time)
    end = datetime.combine(session.date, session.end_time)
    if timezone.is_naive(start):
        start = timezone.make_aware(start)
    if timezone.is_naive(end):
        end = timezone.make_aware(end)
    return start, end


def _unlock_category(log, checkin, roster_session):
    """Classify evidence about access, never infer enrollment from the label.

    Guest: a named/manual guest. Reservation: authenticated through a
    different reservation (or an unidentified reservation code). Otherwise
    the person is simply Not enrolled in this class. This does not change
    PC access permissions or class attendance counts.
    """
    import re
    details = (getattr(log, 'details', '') or '') if log is not None else ''
    if (
        (checkin is not None and (
            getattr(checkin, 'checkin_type', '') == 'guest'
            or bool(getattr(checkin, 'guest_name', ''))
        ))
        or re.search(r'walk[- ]in guest\s*["“]', details, re.IGNORECASE)
    ):
        return 'Guest'

    if checkin is not None and getattr(checkin, 'session_id', None) not in (None, roster_session.pk):
        return 'Reservation'

    matched = re.search(r'checked in with reservation\s+([A-Za-z0-9-]+)', details, re.IGNORECASE)
    if matched:
        actual_code = matched.group(1)
        scheduled_code = getattr(roster_session, 'reservation_code', None)
        if not scheduled_code or actual_code.casefold() != scheduled_code.casefold():
            return 'Reservation'
    return 'Not enrolled'


def _pc_logout_events(session, start, end):
    """Fetch recorded PC lock events as potential logout/end timestamps.

    A lock is an observed end event, not an assumed session-end time. The
    search extends beyond class end because a user may log out later.
    """
    from datetime import timedelta
    events = ActivityLog.objects.filter(
        action__in=('pc_unlock', 'pc_lock'),
        pc__lab_id=session.lab_id,
        created_at__gte=start,
        created_at__lt=end + timedelta(days=1),
    ).order_by('pc_id', 'created_at', 'pk')
    by_pc = {}
    for event in events:
        by_pc.setdefault(event.pc_id, []).append(event)
    return by_pc


def _recorded_logout(login_time, pc_id, events_by_pc, checkin=None):
    """Return a real check-out or PC lock; never fabricate from end_time.

    Stop at the next successful unlock on this PC to avoid assigning the
    NEXT person's logout to the previous user.
    """
    candidates = []
    for event in events_by_pc.get(pc_id, ()):
        if event.created_at <= login_time:
            continue
        if event.action == 'pc_unlock' and _is_successful_pc_unlock(event):
            break
        if event.action == 'pc_lock':
            candidates.append(event.created_at)
            break
    if checkin is not None:
        recorded = getattr(checkin, 'checked_out_at', None)
        if recorded is not None and recorded >= login_time:
            candidates.append(recorded)
    return min(candidates) if candidates else None


def _session_other_login_rows(session, official_present):
    """Every successful non-roster PC access in this roster session's window.

    Recorded login / logout are actual events (not synthetic attendance).
    A separate list is returned for the Walk-in / Others table; none of
    these rows are included in official Present or Absent calculations.
    """
    import re
    from django.contrib.auth import get_user_model
    from scheduling.models import SessionCheckIn

    start, end = _session_window(session)
    roster_ids = {
        _norm_id(member.id_number)
        for member in session.roster.students.all()
    } if session.roster_id else set()

    # Check-ins can belong to another reservation or to a guest manual
    # unlock with no reservation. Restrict them to the same lab/time.
    checkins = list(
        SessionCheckIn.objects.filter(
            pc__lab_id=session.lab_id,
            checked_in_at__gte=start,
            checked_in_at__lt=end,
        ).select_related('student', 'pc', 'session')
    )

    logs = list(
        ActivityLog.objects.filter(
            action='pc_unlock', pc__lab_id=session.lab_id,
            created_at__gte=start, created_at__lt=end,
        ).select_related('pc', 'actor').order_by('created_at', 'pk')
    )

    # A check-in is per identity / reservation, whereas an activity log is
    # per actual unlock. Keep multiple genuine logins of the same person.
    successful = [
        log for log in logs
        if _is_successful_pc_unlock(log)
        and (
            _norm_id(getattr(log, 'target_identifier', '')) not in roster_ids
            # Membership changes must not erase the status recorded at
            # the time of the original login.
            or _audit_marker(session) in (getattr(log, 'details', '') or '')
        )
    ]
    known_identifiers = {
        _norm_id(log.target_identifier) for log in successful
        if _norm_id(log.target_identifier)
    }
    known_identifiers.update(
        _norm_id(c.id_number) for c in checkins if _norm_id(c.id_number) not in roster_ids
    )

    # Prefer recorded guest/check-in name, then the authenticated account's
    # name. ActivityLog.actor can be an Admin acting on someone ELSE's
    # behalf (override), so never use actor without matching the ID.
    resolved_names = {}
    if known_identifiers:
        User = get_user_model()
        for user in User.objects.filter(id_number__in=[
            (log.target_identifier or '').strip() for log in successful
        ] + [c.id_number for c in checkins]):
            resolved_names[_norm_id(user.id_number)] = user.display_name

    by_identity_pc = {}
    for checkin in checkins:
        identity = _norm_id(checkin.id_number)
        if identity in roster_ids or not identity:
            continue
        by_identity_pc.setdefault((identity, checkin.pc_id), []).append(checkin)

    end_events = _pc_logout_events(session, start, end)
    rows = []
    represented = set()
    for log in successful:
        identifier = (log.target_identifier or '').strip()
        identity = _norm_id(identifier)
        if not log.pc_id:
            continue
        possible = by_identity_pc.get((identity, log.pc_id), ())
        # A checkin may have been recorded once and reused across logins;
        # use the nearest one for the identity and the same PC only.
        checkin = min(possible, key=lambda c: abs((c.checked_in_at - log.created_at).total_seconds())) if possible else None
        details = getattr(log, 'details', '') or ''
        matched_guest_name = re.search(r'walk[- ]in guest\s*["“]([^"”]+)', details, re.IGNORECASE)
        actor = getattr(log, 'actor', None)
        actor_matches = actor is not None and _norm_id(getattr(actor, 'id_number', '')) == identity
        name = (
            (getattr(checkin, 'guest_name', None) if checkin else None)
            or (checkin.student.display_name if checkin and checkin.student_id and checkin.student else None)
            or (matched_guest_name.group(1) if matched_guest_name else None)
            or resolved_names.get(identity)
            or (actor.display_name if actor_matches else None)
            or identifier or 'Unidentified PC user'
        )
        rows.append({
            'id_number': identifier,
            'name': name,
            'category': _unlock_category(log, checkin, session),
            'pc': _pc_label(log.pc),
            'time': log.created_at,
            'time_out': _recorded_logout(log.created_at, log.pc_id, end_events, checkin),
            'status': 'not_in_session',
        })
        represented.add((identity, log.pc_id))

    # A guest/manual unlock may only have a SessionCheckIn, without a
    # pc_unlock ActivityLog in older implementations. Include that access
    # once, but don't duplicate a user + PC already seen in activity logs.
    for checkin in checkins:
        identity = _norm_id(checkin.id_number)
        if not identity or identity in roster_ids:
            continue
        if (identity, checkin.pc_id) in represented:
            continue
        if checkin.checkin_type not in ('walk_in', 'override', 'guest', 'requester', 'group'):
            continue
        rows.append({
            'id_number': checkin.id_number,
            'name': (
                checkin.guest_name or
                (checkin.student.display_name if checkin.student_id and checkin.student else None)
                or resolved_names.get(identity) or checkin.id_number
            ),
            'category': _unlock_category(None, checkin, session),
            'pc': _pc_label(checkin.pc),
            'time': checkin.checked_in_at,
            'time_out': _recorded_logout(checkin.checked_in_at, checkin.pc_id, end_events, checkin),
            'status': 'not_in_session',
        })
        represented.add((identity, checkin.pc_id))
    rows.sort(key=lambda row: (row['time'], row['name'].casefold()))
    return _one_row_per_person(rows)


def _pc_label(pc):
    """'PC 01', or 'PC 01 (Retired)' / '(Inactive)' (PC.label); '—' for none."""
    if pc is None:
        return '—'
    return getattr(pc, 'label', None) or pc.pc_id


def _one_row_per_person(rows):
    """Merge several logins of the same person (by ID, else by name) into one
    row: first login, the LAST login's logout, and every PC used in order
    ("PC 01, PC 07"). `rows` must be sorted by login time."""
    merged = {}
    for row in rows:
        key = _norm_id(row['id_number']) or ('name', (row['name'] or '').casefold())
        pc = row['pc'] if row['pc'] and row['pc'] != '—' else None
        if key not in merged:
            merged[key] = dict(row, pcs=[pc] if pc else [], logins=1)
            continue
        entry = merged[key]
        if pc and pc not in entry['pcs']:
            entry['pcs'].append(pc)
        entry['time_out'] = row['time_out']
        entry['logins'] += 1
    for entry in merged.values():
        entry['pc'] = ', '.join(entry['pcs']) or '—'
    return list(merged.values())


def _pc_detected_attendance(session):
    """Present/absent breakdown for one session, based ONLY on PC-unlock
    activity logs in that session's lab/time window (and the attached
    roster, if any). Mirrors the logic used by the admin/incharge
    Attendance Report. Does not include manual overrides — see
    _instructor_session_attendance for the merged version."""
    from django.utils import timezone as tz

    start_dt, end_dt = session_window(session)
    # A session that hasn't started yet can never have PC-unlock logs, so
    # every roster student would otherwise fall straight into `absent` —
    # indistinguishable from a student who skipped class. Track this
    # separately so callers can show "not started yet" instead of a false
    # absence.
    not_started = tz.now() < start_dt

    logs = ActivityLog.objects.filter(
        action='pc_unlock', pc__lab_id=session.lab_id,
        created_at__gte=start_dt, created_at__lt=end_dt,
    ).select_related('pc').order_by('created_at')

    roster_by_id = {}
    if session.roster_id:
        # Keyed by normalized ID so a roster ID and a differently-cased/
        # spaced typed ID from the same student are treated as one person.
        roster_by_id = {_norm_id(rs.id_number): (rs.id_number, rs.full_name) for rs in session.roster.students.all()}

    from scheduling.models import SessionCheckIn
    walk_in_ids = set(
        _norm_id(i) for i in
        SessionCheckIn.objects.filter(session=session, checkin_type__in=('walk_in', 'override', 'guest'))
        .values_list('id_number', flat=True)
    )

    # Attendance is by student ID, not by PC: ONE record per student per
    # session. Present / Late comes from the FIRST login and never changes;
    # later logins (another PC, or the same PC again) only add the PC to
    # "PCs used" and move the last logout. Every login/logout stays in the
    # PC activity log with the PC it happened on.
    end_events = _pc_logout_events(session, start_dt, end_dt)
    checkins_by_id = {
        _norm_id(c.id_number): c for c in SessionCheckIn.objects.filter(session=session).select_related('student')
    }
    by_id = {}
    present, late, seen_ids = [], [], set()
    for log in logs:
        if not _is_successful_pc_unlock(log):
            continue
        # An Admin/In-Charge override (or a failed timed override) is staff-
        # granted PC access, not a student's own verified class login, so it
        # never counts as class attendance. The instructor can still record
        # the student with a manual mark.
        if _is_override_unlock(log):
            continue
        # A Not-in-session tag captures roster membership at login time.
        # Later edits to the roster must not retroactively mark it present.
        if session.roster_id and _audit_marker(session) in (getattr(log, 'details', '') or ''):
            continue
        norm = _norm_id(log.target_identifier)
        if not session.roster_id and norm in walk_in_ids:
            continue
        # PC access is official class attendance ONLY for enrolled roster
        # members. A subject without a roster has no official attendees:
        # all successful access goes to that session's Walk-in / Others.
        if not session.roster_id or norm not in roster_by_id:
            continue
        checkin = checkins_by_id.get(norm)
        pc_label = _pc_label(log.pc)
        log_pc_id = getattr(log, 'pc_id', None)
        time_out = _recorded_logout(log.created_at, log_pc_id, end_events,
                                    checkin if checkin is not None and getattr(checkin, 'pc_id', None) == log_pc_id else None)
        if norm in seen_ids:
            item = by_id[norm]
            if log.pc and pc_label not in item['pcs']:
                item['pcs'].append(pc_label)
                item['pc'] = ', '.join(item['pcs'])
            item['time_out'] = time_out          # the LAST login's logout
            item['logins'] += 1
            continue
        seen_ids.add(norm)
        roster_entry = roster_by_id.get(norm)
        name = (
            (roster_entry[1] if roster_entry else None)
            or (checkin.student.display_name if checkin and checkin.student else None)
            or session.requester_name or '—'
        )
        item = {
            'id_number': roster_entry[0] if roster_entry else log.target_identifier,
            'name': name,
            'pc': pc_label, 'pcs': [pc_label] if log.pc else [],
            'time': log.created_at, 'time_out': time_out, 'logins': 1,
        }
        by_id[norm] = item
        status = attendance_status_for_time(session, log.created_at)
        (late if status == 'late' else present).append(item)

    if session.roster_id:
        # Roster students not yet detected as present. Before the session
        # starts this is really "not yet determined" rather than a true
        # absence — see `not_started` below, which callers use to avoid
        # rendering these as confirmed absences.
        absent = [{'id_number': i, 'full_name': n} for norm, (i, n) in roster_by_id.items() if norm not in seen_ids]
        expected = len(roster_by_id)
    else:
        absent = None
        expected = 0  # no enrolled roster -> no official attendance totals

    # A roster student with no login YET is not absent while the class is
    # still running: they can still log in (Present within the grace period,
    # Late afterwards). Absent is final only once the session has ended with
    # no login, so until then they are "pending" (not yet logged in).
    in_progress = (not not_started) and tz.now() < end_dt
    pending = []
    if in_progress and absent:
        pending, absent = absent, []

    walk_ins = [
        {
            'id_number': c.id_number,
            'name': (
                (c.student.display_name) if c.student
                else c.guest_name if c.checkin_type == 'guest' and c.guest_name
                else c.id_number
            ),
            'checkin_type': c.get_checkin_type_display(),
            'pc': _pc_label(c.pc),
            'time': c.checked_in_at,
        }
        for c in SessionCheckIn.objects.filter(session=session, checkin_type__in=('walk_in', 'override', 'guest')).select_related('student', 'pc')
    ]

    return {
        'session': session, 'has_roster': bool(session.roster_id),
        'present': present, 'late': late, 'absent': absent, 'walk_ins': walk_ins,
        'pending': pending, 'pending_count': len(pending), 'in_progress': in_progress,
        'present_count': len(present), 'late_count': len(late),
        'absent_count': (
            0 if not_started else
            (len(absent) if absent is not None else max(expected - len(present), 0))
        ),
        'expected_count': expected,
        'not_started': not_started,
    }


def _mark_candidates(session):
    """Rows to show on the manual attendance-marking page: every roster
    student (if a roster is attached), or otherwise just the PC-detected
    present students — anyone else is added ad hoc from that page.
    Before the session starts, a roster student who hasn't logged into a
    PC yet gets no default status (neither radio pre-selected) instead of
    defaulting to 'absent' — the class hasn't happened yet, so there's
    nothing to mark absent."""
    base = _pc_detected_attendance(session)
    candidates = []
    if base['has_roster']:
        for p in base['present']:
            candidates.append({'id_number': p['id_number'], 'name': p['name'], 'default_status': 'present'})
        for p in base['late']:
            candidates.append({'id_number': p['id_number'], 'name': p['name'], 'default_status': 'late'})
        for a in base['absent']:
            default = None if base['not_started'] else 'absent'
            candidates.append({'id_number': a['id_number'], 'name': a['full_name'], 'default_status': default})
        # Still running and not logged in yet: leave unmarked. Pre-selecting
        # Absent would save a manual Absent for everyone when the instructor
        # presses Save, and an explicit Absent beats a later PC login.
        for a in base.get('pending', ()):
            candidates.append({'id_number': a['id_number'], 'name': a['full_name'], 'default_status': None})
    return candidates


def _instructor_session_attendance(session):
    """PC-detected attendance, with any manual present/absent marks (for
    students who attended without logging into a lab PC) layered on top —
    a manual mark always wins over the PC-unlock estimate."""
    from scheduling.models import ManualAttendanceRecord

    base = _pc_detected_attendance(session)
    if base['not_started']:
        # Before the scheduled start nobody can be Present, Late or Absent,
        # whatever stray manual records exist for the session.
        base['manually_marked'] = False
        return base
    manual_records = list(ManualAttendanceRecord.objects.filter(session=session))
    # Historical/manual entries without a roster, or for nonmembers of a
    # roster, must never inflate official Present/Late/Absent figures.
    if session.roster_id:
        enrolled = {_norm_id(rs.id_number) for rs in session.roster.students.all()}
        manual_records = [m for m in manual_records if _norm_id(m.id_number) in enrolled]
    else:
        manual_records = []
    if not manual_records:
        base['manually_marked'] = False
        return base
    # Once the instructor has actually marked someone, that's a deliberate
    # action taken — the "hasn't started yet" caveat no longer applies.
    base['not_started'] = False

    # Keyed by normalized ID (see _norm_id) so a manual mark for the same
    # person doesn't get treated as a different student just because it
    # was typed with different casing/whitespace than the PC-detected or
    # roster ID — that mismatch was another source of real attendees
    # ending up duplicated onto the Absent list.
    combined = {}
    for status in ('present', 'late'):
        for p in base.get(status, ()):
            combined[_norm_id(p['id_number'])] = {
                'id_number': p['id_number'], 'name': p['name'], 'status': status,
                'pc': p['pc'], 'time': p['time'], 'time_out': p.get('time_out'),
            }
    if base['absent'] is not None:
        for a in base['absent']:
            combined[_norm_id(a['id_number'])] = {'id_number': a['id_number'], 'name': a['full_name'], 'status': 'absent', 'pc': '—', 'time': None}
    for a in base.get('pending', ()):
        combined[_norm_id(a['id_number'])] = {'id_number': a['id_number'], 'name': a['full_name'], 'status': 'pending', 'pc': '—', 'time': None}

    for m in manual_records:
        norm = _norm_id(m.id_number)
        existing = combined.get(norm, {})
        # A manually recorded Late cannot turn an earlier on-time PC login
        # into Late. Conversely, an on-time manual mark can correct a later
        # PC login. An explicit Absent mark remains an override.
        effective_status = m.status
        if effective_status == 'late' and existing.get('status') == 'present':
            effective_status = 'present'
        combined[norm] = {
            'id_number': existing.get('id_number') or m.id_number,
            'name': m.full_name or existing.get('name') or m.id_number,
            'status': effective_status,
            'pc': existing.get('pc') if effective_status in ('present', 'late') and existing.get('pc') else ('Manual' if effective_status in ('present', 'late') else '—'),
            'time': existing.get('time') if effective_status in ('present', 'late') else None,
        }

    present = [{'id_number': v['id_number'], 'name': v['name'], 'pc': v['pc'], 'time': v['time'], 'time_out': v.get('time_out')} for v in combined.values() if v['status'] == 'present']
    late = [{'id_number': v['id_number'], 'name': v['name'], 'pc': v['pc'], 'time': v['time'], 'time_out': v.get('time_out')} for v in combined.values() if v['status'] == 'late']
    absent = [{'id_number': v['id_number'], 'full_name': v['name']} for v in combined.values() if v['status'] == 'absent']
    pending = [{'id_number': v['id_number'], 'full_name': v['name']} for v in combined.values() if v['status'] == 'pending']

    return {
        'session': session, 'has_roster': base['has_roster'],
        'present': present, 'late': late, 'absent': absent,
        'pending': pending, 'pending_count': len(pending), 'in_progress': base.get('in_progress', False),
        'present_count': len(present), 'late_count': len(late), 'absent_count': len(absent),
        'expected_count': max(len(combined), base['expected_count']),
        'manually_marked': True,
        'not_started': False,
    }


def _instructor_summary_rows(user, day):
    from scheduling.models import Session
    sessions = Session.objects.filter(instructor=user, date=day).select_related('lab', 'roster').order_by('start_time')
    from accounts.attendance.summary_report import enrolled_summary_students
    rows = [_instructor_session_attendance(s) for s in sessions]
    for row in rows:
        row['students'] = enrolled_summary_students(row)
    return rows


LOG_GROUPS_PER_PAGE = 10
LOG_DEFAULT_WINDOW_DAYS = 30


def _instructor_log_groups(user, day=None, session_id=None, student=None, roster_id=None,
                           page=1, per_page=LOG_GROUPS_PER_PAGE, session_ids=None):
    """Attendance log records for 'View attendance logs', grouped one
    group per schedule/session (instead of a single flat table mixing
    every session's students together) so the log stays readable as the
    semester's session count grows. Each group carries its own
    present/absent rows plus a status-pill-friendly count summary.

    `roster_id` selects one enrolled class, or `session_ids` selects
    instructor-owned sessions grouped by subject when no roster is linked.
    `session_id` narrows to a single dated session. Walk-in/non-roster
    logins are shown within that session, not as a global separate list.

    With many rosters generating many recurring sessions, an unfiltered
    "show everything" view gets unusably long fast, and — since sessions
    that haven't started yet have no attendance to show — mostly clutter
    rather than help. So when the instructor hasn't narrowed things down
    with a date/class/session/student filter, this defaults to the most
    recent LOG_DEFAULT_WINDOW_DAYS of *already-started* sessions, and
    always paginates the result at LOG_GROUPS_PER_PAGE groups/page. A
    class filter is treated as a deliberate narrowing (like the others)
    so picking a class shows its full history, not just the last window."""
    from datetime import timedelta
    from django.utils import timezone as tz
    from django.core.paginator import Paginator
    from scheduling.models import Session

    today = tz.now().date()
    filtered = bool(day or session_id or student or roster_id or session_ids is not None)

    sessions = Session.objects.filter(instructor=user).select_related('lab', 'roster')
    if session_ids is not None:
        sessions = sessions.filter(pk__in=session_ids, roster_id__isnull=True)
    elif roster_id:
        sessions = sessions.filter(roster_id=roster_id)
    if day:
        sessions = sessions.filter(date=day)
    if session_id:
        sessions = sessions.filter(pk=session_id)
    if not filtered:
        # No explicit filter: recent window, and never sessions still in
        # the future (they can't have attendance yet — see `not_started`).
        sessions = sessions.filter(date__lte=today, date__gte=today - timedelta(days=LOG_DEFAULT_WINDOW_DAYS))
    sessions = sessions.order_by('date', 'start_time')

    needle = student.strip().lower() if student else None
    groups = []
    for s in sessions:
        data = _instructor_session_attendance(s)
        rows = []
        for p in data['present']:
            rows.append({
                'id_number': p['id_number'], 'name': p['name'],
                'status': 'present', 'pc': p['pc'], 'time': p['time'], 'time_out': p.get('time_out'),
            })
        for p in data.get('late', ()):
            rows.append({
                'id_number': p['id_number'], 'name': p['name'],
                'status': 'late', 'pc': p['pc'], 'time': p['time'], 'time_out': p.get('time_out'),
            })
        # A session that hasn't started yet has no real attendance to
        # log — skip its (not-yet-meaningful) absent rows entirely.
        if data['absent'] is not None and not data.get('not_started'):
            for a in data['absent']:
                rows.append({
                    'id_number': a['id_number'], 'full_name': a['full_name'], 'name': a['full_name'],
                    'status': 'absent', 'pc': '—', 'time': None,
                })
        # Class still running: not logged in YET, so not absent.
        if not data.get('not_started'):
            for a in data.get('pending') or ():
                rows.append({
                    'id_number': a['id_number'], 'full_name': a['full_name'], 'name': a['full_name'],
                    'status': 'pending', 'pc': '—', 'time': None,
                })

        # Each actual PC login by a non-roster user belongs to the dated
        # subject session. It is reviewable, not official class attendance.
        other_rows = _session_other_login_rows(s, data['present'])

        if needle:
            rows = [r for r in rows if needle in r['id_number'].lower() or needle in r['name'].lower()]
            other_rows = [r for r in other_rows if needle in r['id_number'].lower() or needle in r['name'].lower()]
            if not rows and not other_rows:
                # A student filter that matches no one in this session
                # hides the whole group instead of leaving an empty card.
                continue

        rows.sort(key=lambda r: (
            {'present': 0, 'late': 1, 'pending': 2, 'absent': 3}.get(r['status'], 4),
            r['time'] is None, r['time'] or s.date,
            r['name'].lower(),
        ))
        present_count = sum(1 for r in rows if r['status'] == 'present')
        absent_count = sum(1 for r in rows if r['status'] == 'absent')
        pending_count = sum(1 for r in rows if r['status'] == 'pending')
        late_count = sum(1 for r in rows if r['status'] == 'late')
        other_count = len(other_rows)
        groups.append({
            'session': s, 'rows': rows, 'other_rows': other_rows,
            'present_count': present_count, 'late_count': late_count,
            'absent_count': absent_count, 'pending_count': pending_count, 'other_count': other_count,
            'has_roster': data['has_roster'], 'manually_marked': data.get('manually_marked', False),
            'not_started': data.get('not_started', False), 'in_progress': data.get('in_progress', False),
        })

    paginator = Paginator(groups, per_page)
    page_obj = paginator.get_page(page)
    return page_obj, filtered
