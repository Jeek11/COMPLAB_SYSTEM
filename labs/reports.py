"""
Reporting & Analytics — Lab Utilization, Instructor Usage, Attendance, and
Maintenance reports. Each report is: a filter form (GET params) -> computed
data -> an on-screen table -> optional PDF/Excel export using the same
filtered queryset/computation.
"""
from datetime import datetime, timedelta, date as date_cls

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.utils import timezone
from django.views.generic import TemplateView

from accounts.mixins import RoleRequiredMixin
from accounts.models import ActivityLog
from labs.models import Lab, PC, InventoryItem, MaintenanceLog, EquipmentIssue

User = get_user_model()


def _scoped_lab_id(request, lab_id):
    """Lab In-Charge accounts are always scoped to their own assigned lab,
    no matter what the 'lab' filter says — an incharge can't page through
    other labs' reports just by editing the querystring. (No lab assigned:
    an id that matches no lab, so their reports are empty.)"""
    from labs.scope import incharge_lab_id
    own = incharge_lab_id(request.user)
    if own:
        return str(own)
    return _clean_id(lab_id)


def _clean_id(value):
    """A filter id from the querystring, or '' when it isn't a number (a
    hand-edited ?lab=abc used to crash the page with a 500)."""
    value = str(value or '').strip()
    return value if value.isdigit() else ''


# How a PC's display state (labs.pc_state: the manual PC Condition if any,
# else the automatic status) maps onto the health groups on Reports &
# Analytics. 'offline' only means powered off / unreachable on the network
# (see labs/network.py), so it is its own group. "Has issue" is the manual
# condition (Phase 4: was labelled "Damaged"). The 'damaged' key is kept for
# the existing templates and charts.
PC_HEALTH_GROUPS = (
    ('working', 'Working', ('online', 'in_use')),
    ('offline', 'Offline', ('offline',)),
    ('maintenance', 'Maintenance', ('maintenance',)),
    ('damaged', 'Has issue', ('issue',)),
)
_PC_HEALTH_LABEL = {status: label for _, label, statuses in PC_HEALTH_GROUPS for status in statuses}


def pc_health_label(state):
    """state: a display state (pc.display_state), not the raw status."""
    return _PC_HEALTH_LABEL.get(state, 'Unknown')


def pc_health_summary(pcs):
    """Counts and % of total for each health group. Any other/blank status is
    'unknown', so the groups always add up to the number of PCs."""
    from labs.pc_state import state_counts
    counts = state_counts(pcs)
    total = counts['total']
    summary = {key: sum(counts[s] for s in states) for key, _, states in PC_HEALTH_GROUPS}
    summary['unknown'] = total - sum(summary.values())
    for key in list(summary):
        summary[f'{key}_pct'] = round(summary[key] / total * 100) if total else 0
    summary['total'] = total
    return summary


def _visible_labs(request):
    """Labs an incharge is allowed to pick from in a filter dropdown —
    just their own; admins see everything."""
    from labs.scope import scope_to_incharge_lab
    return scope_to_incharge_lab(Lab.objects.order_by('name'), request.user, 'pk')


def _with_lab(request, period):
    """Export header for a Lab In-Charge always names their lab (Admin's
    exports are unchanged)."""
    if getattr(request.user, 'role', None) != 'incharge':
        return period
    lab = request.user.assigned_lab
    return f"{period} \u00b7 Laboratory: {lab.name if lab else 'none assigned'}"


def _require_report_access(request):
    if not request.user.is_authenticated:
        raise PermissionDenied
    if request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied


def _log_report(request, report_type, fmt):
    """Record that this report was generated, so 'Recent Generated Reports'
    on the analytics page has real history to show."""
    from labs.models import ReportLog
    lab = None
    if request.user.role == 'incharge':
        lab = request.user.assigned_lab
    elif _clean_id(request.GET.get('lab')):  # ?lab=abc no longer crashes the export
        lab = Lab.objects.filter(pk=_clean_id(request.GET.get('lab'))).first()
    try:
        ReportLog.objects.create(
            report_type=report_type,
            format=fmt,
            generated_by=request.user,
            lab=lab,
            params=request.GET.urlencode()[:255],
        )
    except Exception:
        # Logging history should never break the actual export.
        pass


# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------

def _parse_date(value, fallback):
    if not value:
        return fallback
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except ValueError:
        return fallback


def _default_range():
    today = timezone.now().date()
    return today - timedelta(days=30), today


def _session_hours(session):
    """Duration of a Session in hours (float), guarding against bad data."""
    start = datetime.combine(session.date, session.start_time)
    end = datetime.combine(session.date, session.end_time)
    seconds = (end - start).total_seconds()
    return max(seconds, 0) / 3600


def _peak_hours(sessions):
    """Returns a list of (hour, session_count) sorted by count desc, for the
    hour-of-day buckets that at least one session overlaps."""
    buckets = {}
    for s in sessions:
        start_hour = s.start_time.hour
        end_hour = s.end_time.hour if s.end_time.minute or s.end_time.second else s.end_time.hour - 1
        end_hour = max(end_hour, start_hour)
        for h in range(start_hour, end_hour + 1):
            buckets[h] = buckets.get(h, 0) + 1
    return sorted(buckets.items(), key=lambda pair: (-pair[1], pair[0]))


def _fmt_hour(h):
    suffix = 'AM' if h < 12 else 'PM'
    display = h % 12
    if display == 0:
        display = 12
    return f'{display}:00 {suffix}'


def _hour_range(h):
    """'8:00 – 9:00 AM', '11:00 AM – 12:00 PM': the clock hour a bucket covers."""
    start, end = _fmt_hour(h % 24), _fmt_hour((h + 1) % 24)
    if start[-2:] == end[-2:]:
        return f'{start[:-3]} – {end}'
    return f'{start} – {end}'


def _busiest_hours(peak, top=3):
    """The busiest clock hours from _peak_hours(): the top `top` counts, keeping
    every hour tied with the last one shown (a tie is never cut off)."""
    if not peak:
        return []
    cutoff = peak[min(top, len(peak)) - 1][1]
    return [{'hour': h, 'label': _hour_range(h), 'count': c} for h, c in peak if c >= cutoff]


def _fmt_hours(value):
    """23.0 -> '23', 22.5 -> '22.5' (one decimal at most)."""
    value = round(value, 1)
    return f'{value:g}' if value == int(value) else f'{value:.1f}'


def _pct_display(pct, booked_hours, capacity):
    """What the report prints for the share of lab hours booked."""
    if capacity <= 0:
        return 'N/A'
    if booked_hours <= 0:
        return '0%'
    if pct < 0.05:
        return '<0.1%'
    return f'{pct:.1f}%'


UTILIZATION_NOTE = ('Operating hours booked = booked hours ÷ operating hours. Operating hours = the lab\'s open '
                    'hours per day × its operating days in the selected dates. Booked hours = each booking\'s full '
                    'length, including any time outside opening hours. Busiest time slots: counts cover the selected '
                    'dates; a booking spanning two time slots counts in both.')
SLOT_NOTE = 'Counts cover the selected dates. A booking spanning two time slots counts in both.'


def _outside_hours(session, lab):
    """Hours of a booking that fall before the lab opens or after it closes."""
    start = datetime.combine(session.date, session.start_time)
    end = datetime.combine(session.date, session.end_time)
    opens = datetime.combine(session.date, lab.opening_time)
    closes = datetime.combine(session.date, lab.closing_time)
    if end <= start:
        return 0.0
    inside = max((min(end, closes) - max(start, opens)).total_seconds(), 0)
    return max((end - start).total_seconds() - inside, 0) / 3600


# ---------------------------------------------------------------------------
# Report 1 — Lab Utilization
# ---------------------------------------------------------------------------

def _lab_utilization_data(request):
    """Bookings = approved reservations (scheduling.Session rows) in the lab
    whose date is within From..To; booked hours = each booking's end - start.
    Operating hours = open hours per day x the lab's operating days in the
    period (labs.operating_schedule, shared with Analytics and the
    dashboards). Busiest hours count the bookings ACTIVE during each clock
    hour (a 8:00-10:00 booking counts in 8-9 and 9-10), not start times."""
    from scheduling.models import Session

    default_from, default_to = _default_range()
    date_from = _parse_date(request.GET.get('date_from'), default_from)
    date_to = _parse_date(request.GET.get('date_to'), default_to)
    lab_id = _scoped_lab_id(request, request.GET.get('lab', ''))
    base = {
        'date_from': date_from, 'date_to': date_to, 'selected_lab': lab_id,
        'all_labs': _visible_labs(request), 'rows': [], 'error': '',
        'period_label': f"{date_from:%b} {date_from.day}, {date_from.year} – {date_to:%b} {date_to.day}, {date_to.year}",
        'note': UTILIZATION_NOTE, 'slot_note': SLOT_NOTE,
    }
    if date_to < date_from:
        base['error'] = 'The "To" date can\'t be earlier than the "From" date. Choose an end date on or after the start date.'
        return base

    sessions = Session.objects.filter(date__gte=date_from, date__lte=date_to)
    if lab_id:
        sessions = sessions.filter(lab_id=lab_id)
    sessions = sessions.select_related('lab').order_by('lab__name', 'date', 'start_time')

    labs = Lab.objects.filter(pk=lab_id) if lab_id else Lab.objects.all()

    from labs.operating_schedule import capacity_hours as lab_capacity_hours, operating_day_count, utilization_pct
    rows = []
    for lab in labs.order_by('name'):
        lab_sessions = [s for s in sessions if s.lab_id == lab.id]
        total_hours = sum(_session_hours(s) for s in lab_sessions)
        # Capacity = open hours per day × the lab's OPERATING days in the
        # selected range only (closed days are not available capacity).
        # Shared with the dashboard/analytics (labs.operating_schedule).
        capacity_hours = lab_capacity_hours(lab, date_from, date_to)
        pct = utilization_pct(total_hours, capacity_hours)
        busiest = _busiest_hours(_peak_hours(lab_sessions))
        outside = [_outside_hours(s, lab) for s in lab_sessions]
        rows.append({
            'lab': lab,
            'total_sessions': len(lab_sessions),
            'total_hours': round(total_hours, 1),
            'capacity_hours': round(capacity_hours, 1),
            'operating_days': operating_day_count(lab, date_from, date_to),
            'utilization_pct': round(pct, 1),
            'has_capacity': capacity_hours > 0,
            'pct_display': _pct_display(pct, total_hours, capacity_hours),
            'bar_pct': min(round(pct, 1), 100),
            'booked_display': _fmt_hours(total_hours),
            'capacity_display': _fmt_hours(capacity_hours),
            'busiest_hours': busiest,
            # shown under "How is this calculated?": booked time outside opening hours
            'outside_hours': round(sum(outside), 1),
            'outside_display': _fmt_hours(sum(outside)),
            'outside_bookings': sum(1 for h in outside if h > 0),
            'opening_time': lab.opening_time, 'closing_time': lab.closing_time,
        })
    base['rows'] = rows
    return base


class LabUtilizationReportView(RoleRequiredMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/reports/lab_utilization.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(_lab_utilization_data(self.request))
        ctx['page_title'] = 'Lab Reports'
        return ctx


def _busiest_text(row):
    return '; '.join(f"{b['label']}: {b['count']} booking{'s' if b['count'] != 1 else ''}"
                     for b in row['busiest_hours']) or '—'


def export_lab_utilization(request):
    """PDF / Excel of exactly what the page shows: same dates, same lab scope,
    same figures and labels."""
    _require_report_access(request)
    data = _lab_utilization_data(request)
    if data['error']:
        from django.http import HttpResponseBadRequest
        return HttpResponseBadRequest(data['error'], content_type='text/plain; charset=utf-8')
    fmt = request.GET.get('format', 'pdf')
    title = 'Lab Utilization Report'
    period = data['period_label']
    headers = ['Laboratory', 'Bookings', 'Booked hours', 'Operating hours', 'Operating days',
               'Operating hours booked', 'Busiest time slots (bookings in this slot)']
    body = [[
        r['lab'].name, r['total_sessions'], r['total_hours'], r['capacity_hours'], r['operating_days'],
        r['pct_display'], _busiest_text(r),
    ] for r in data['rows']]
    meta = [f"How this is calculated: {data['note']}"]
    if fmt == 'excel':
        _log_report(request, 'lab_utilization', 'excel')
        return _export_excel(title, _with_lab(request, period), headers, body, 'lab_utilization_report.xlsx',
                             meta_lines=meta, wrap_cols=(7,))
    _log_report(request, 'lab_utilization', 'pdf')
    return _export_pdf(title, _with_lab(request, period), headers, body, 'lab_utilization_report.pdf',
                       meta_lines=meta, wrap=True, col_weights=[1.3, 0.8, 0.9, 1, 0.9, 1.1, 2.8])


# ---------------------------------------------------------------------------
# Report 1b — Equipment Status
# ---------------------------------------------------------------------------

def _equipment_status_data(request):
    """Every item in scope (Admin: all labs; In-Charge: their lab). The dates
    are an OPTIONAL "last checked between" filter: by default nothing is left
    out, including items that were never checked."""
    from django.db.models import Count, Q
    date_from = _parse_date(request.GET.get('date_from'), None)
    date_to = _parse_date(request.GET.get('date_to'), None)
    lab_id = _scoped_lab_id(request, request.GET.get('lab', ''))

    # open issues counted in the same query (no extra query per item)
    items = InventoryItem.objects.select_related('lab').annotate(
        open_issue_count=Count('issues', filter=Q(issues__status='open')),
    )
    if lab_id:
        items = items.filter(lab_id=lab_id)
    if date_from:
        items = items.filter(last_checked__gte=date_from)
    if date_to:
        items = items.filter(last_checked__lte=date_to)
    items = items.order_by('lab__name', 'name')

    rows = [{'item': item, 'open_issues': item.open_issue_count} for item in items]

    if date_from and date_to:
        period = f'Last checked between {date_from} and {date_to}'
    elif date_from:
        period = f'Last checked on or after {date_from}'
    elif date_to:
        period = f'Last checked on or before {date_to}'
    else:
        period = 'All items (any last-checked date, including never checked)'

    summary = {
        'total': len(rows),
        # (keys kept for the template/exports: "operational" = In service,
        # "under_repair" = Under maintenance since the Phase 1 inventory update)
        'operational': sum(1 for r in rows if r['item'].status == 'in_service'),
        'under_repair': sum(1 for r in rows if r['item'].status == 'under_maintenance'),
        'retired': sum(1 for r in rows if r['item'].status == 'retired'),
    }

    return {
        'date_from': date_from, 'date_to': date_to, 'selected_lab': lab_id, 'period': period,
        'all_labs': _visible_labs(request), 'rows': rows, 'summary': summary,
    }


class EquipmentStatusReportView(RoleRequiredMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/reports/equipment_status.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(_equipment_status_data(self.request))
        return ctx


def export_equipment_status(request):
    _require_report_access(request)
    data = _equipment_status_data(request)
    fmt = request.GET.get('format', 'pdf')
    title = 'Equipment Status Report'
    period = data['period']
    headers = ['Equipment', 'Category', 'Lab', 'Condition', 'Status', 'Quantity', 'Last Checked', 'Open Issues']
    body = [[
        r['item'].name, r['item'].category, r['item'].lab.name,
        r['item'].get_condition_display(), r['item'].get_status_display(),
        r['item'].quantity, r['item'].last_checked or 'Never checked', r['open_issues'],
    ] for r in data['rows']]
    if fmt == 'excel':
        _log_report(request, 'equipment_status', 'excel')
        return _export_excel(title, _with_lab(request, period), headers, body, 'equipment_status_report.xlsx')
    _log_report(request, 'equipment_status', 'pdf')
    return _export_pdf(title, _with_lab(request, period), headers, body, 'equipment_status_report.pdf')


# ---------------------------------------------------------------------------
# Report 2 — Instructor Usage
# ---------------------------------------------------------------------------

def _instructor_usage_data(request):
    from scheduling.models import Session

    default_from, default_to = _default_range()
    date_from = _parse_date(request.GET.get('date_from'), default_from)
    date_to = _parse_date(request.GET.get('date_to'), default_to)
    instructor_id = request.GET.get('instructor', '')

    sessions = Session.objects.filter(
        date__gte=date_from, date__lte=date_to, instructor__isnull=False
    ).select_related('lab', 'instructor')
    if request.user.role == 'incharge':
        sessions = sessions.filter(lab_id=_scoped_lab_id(request, ''))
    if instructor_id:
        sessions = sessions.filter(instructor_id=instructor_id)

    by_instructor = {}
    for s in sessions:
        entry = by_instructor.setdefault(s.instructor, {'labs': set(), 'hours': 0.0, 'sessions': 0})
        entry['labs'].add(s.lab.name)
        entry['hours'] += _session_hours(s)
        entry['sessions'] += 1

    rows = [{
        'instructor': instr,
        'labs_used': sorted(v['labs']),
        'total_hours': round(v['hours'], 1),
        'num_sessions': v['sessions'],
    } for instr, v in by_instructor.items()]
    rows.sort(key=lambda r: r['instructor'].display_name)

    return {
        'date_from': date_from, 'date_to': date_to, 'selected_instructor': instructor_id,
        'instructors': User.objects.filter(role='instructor').order_by('first_name', 'last_name'),
        'rows': rows,
    }


class InstructorUsageReportView(RoleRequiredMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/reports/instructor_usage.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(_instructor_usage_data(self.request))
        return ctx


def export_instructor_usage(request):
    _require_report_access(request)
    data = _instructor_usage_data(request)
    fmt = request.GET.get('format', 'pdf')
    title = 'Instructor Usage Report'
    period = f"{data['date_from']} to {data['date_to']}"
    headers = ['Instructor', 'Laboratories Used', 'Total Hours', 'Number of Sessions']
    body = [[
        r['instructor'].display_name,
        ', '.join(r['labs_used']) or '—',
        r['total_hours'], r['num_sessions'],
    ] for r in data['rows']]
    if fmt == 'excel':
        _log_report(request, 'instructor_usage', 'excel')
        return _export_excel(title, _with_lab(request, period), headers, body, 'instructor_usage_report.xlsx')
    _log_report(request, 'instructor_usage', 'pdf')
    return _export_pdf(title, _with_lab(request, period), headers, body, 'instructor_usage_report.pdf')


# ---------------------------------------------------------------------------
# Report 3 — Attendance
# ---------------------------------------------------------------------------

def _norm_id(id_number):
    """Canonical form of an ID number for matching only (never display).
    Check-in matches an ID case-insensitively, but the roster/present/
    absent comparison below used to compare the raw, as-typed ID against
    the roster's stored ID with exact-case string equality — so a student
    who checked in with different casing/whitespace than how their ID was
    entered on the roster (e.g. a CSV import) was recorded as present
    under their typed ID AND still listed as absent under their roster
    ID. Normalizing both sides before comparing fixes that false
    "Absent"."""
    return (id_number or '').strip().casefold()


def _attendance_data(request):
    from scheduling.models import Session

    lab_id = _scoped_lab_id(request, request.GET.get('lab', ''))
    day = _parse_date(request.GET.get('day'), timezone.now().date())

    sessions = Session.objects.filter(date=day).select_related('lab', 'roster')
    if lab_id:
        sessions = sessions.filter(lab_id=lab_id)
    sessions = sessions.order_by('lab__name', 'start_time')

    rows = []
    for s in sessions:
        # Share one classification and manual-override precedence with the
        # instructor's attendance page. This prevents contradictory reports.
        # (accounts.attendance.services is the current implementation; the
        # older copy in accounts.views is no longer used by this report.)
        from accounts.attendance.services import _instructor_session_attendance
        merged = _instructor_session_attendance(s)
        present = merged['present']
        late = merged['late']
        absent = merged['absent']
        not_started = merged['not_started']
        # Same rule as the instructor's attendance page: while the class is
        # still running, a roster student who has not logged in YET is not
        # absent. Absent is final only after the session ends. An explicit
        # manual Absent mark by the instructor always stays Absent.
        from accounts.attendance.policy import session_phase
        pending = list(merged.get('pending') or [])
        if session_phase(s) == 'running' and s.roster_id and absent:
            from scheduling.models import ManualAttendanceRecord
            explicit_absent = {
                _norm_id(i) for i in ManualAttendanceRecord.objects.filter(
                    session=s, status='absent').values_list('id_number', flat=True)
            }
            pending += [a for a in absent if _norm_id(a['id_number']) not in explicit_absent]
            absent = [a for a in absent if _norm_id(a['id_number']) in explicit_absent]
        expected = merged['expected_count']
        if not s.roster_id and s.requester_type in ('walk_in', 'override'):
            expected = max(expected, s.pcs_requested)
        # The report keeps its original Walk-in / Override section separate.
        walk_in_checkins = {
            c.id_number: c for c in
            s.check_ins.filter(checkin_type__in=('walk_in', 'override', 'guest')).select_related('student', 'pc')
        }

        # Walk-in / Override transactions: people who used a PC during this
        # session's slot without being the requester, a roster member, or a
        # counted group member. Shown as their own section (with their real
        # resolved name/account) instead of being folded into "present"
        # under the requester's name.
        walk_ins = [
            {
                'id_number': c.id_number,
                'name': (c.student.display_name) if c.student else c.id_number,
                'role': c.student.get_role_display() if c.student else '—',
                'checkin_type': c.get_checkin_type_display(),
                'pc': c.pc.label if c.pc else '—',
                'time': c.checked_in_at,
            }
            for c in walk_in_checkins.values()
        ]

        present_count = len(present)
        late_count = len(late)
        if not_started:
            absent_count = 0
        else:
            absent_count = len(absent) if absent is not None else max(expected - present_count - late_count, 0)
        rows.append({
            'session': s,
            'has_roster': bool(s.roster_id),
            'not_started': not_started,
            'present': present,
            'late': late,
            'absent': absent,
            'pending': pending,
            'pending_count': len(pending),
            'walk_ins': walk_ins,
            'present_count': present_count,
            'late_count': late_count,
            'absent_count': absent_count,
            'expected_count': expected,
        })

    return {
        'day': day, 'selected_lab': lab_id,
        'all_labs': _visible_labs(request), 'rows': rows,
    }


class AttendanceReportView(RoleRequiredMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/reports/attendance.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(_attendance_data(self.request))
        return ctx


def export_attendance(request):
    _require_report_access(request)
    data = _attendance_data(request)
    fmt = request.GET.get('format', 'pdf')
    title = 'Attendance Report'
    period = f"{data['day']}"
    headers = ['Lab', 'Subject', 'Time', 'Present', 'Late', 'Absent', 'Time Logs', 'Absent Names (if roster attached)', 'Walk-in / Override']
    body = []
    for r in data['rows']:
        s = r['session']
        # One entry per student: status from the first login, first login,
        # last logout and every PC used ("PC 01, PC 07").
        time_logs = '; '.join(
            f"{person['name']} ({person['id_number']}) [{status.title()}] @ "
            + (timezone.localtime(person['time']).strftime('%H:%M') if person['time'] else 'Manual')
            + (f"–{timezone.localtime(person['time_out']).strftime('%H:%M')}" if person.get('time_out') else '')
            + (f" on {person['pc']}" if person.get('pc') and person['pc'] not in ('—', 'Manual') else '')
            for status in ('present', 'late') for person in r[status]
        ) or '—'
        if r.get('not_started'):
            absent_names = 'Session has not started yet'
        elif r['has_roster']:
            absent_names = '; '.join(f"{a['full_name']} ({a['id_number']})" for a in r['absent']) or 'None'
            if r.get('pending'):
                waiting = '; '.join(f"{a['full_name']} ({a['id_number']})" for a in r['pending'])
                absent_names += f" | Not yet logged in (class ongoing, final Absent only after it ends): {waiting}"
        else:
            absent_names = 'No roster attached — estimate only'
        walk_in_text = '; '.join(
            f"{w['name']} ({w['id_number']}, {w['role']}) — {w['checkin_type']} @ {timezone.localtime(w['time']).strftime('%H:%M')}"
            for w in r['walk_ins']
        ) or '—'
        body.append([
            s.lab.name, s.subject, f'{s.start_time.strftime("%H:%M")}-{s.end_time.strftime("%H:%M")}',
            r['present_count'], r['late_count'], r['absent_count'], time_logs, absent_names, walk_in_text,
        ])
    if fmt == 'excel':
        _log_report(request, 'attendance', 'excel')
        return _export_excel(title, _with_lab(request, period), headers, body, 'attendance_report.xlsx')
    _log_report(request, 'attendance', 'pdf')
    return _export_pdf(title, _with_lab(request, period), headers, body, 'attendance_report.pdf')


# ---------------------------------------------------------------------------
# Report 4 — Maintenance
# ---------------------------------------------------------------------------

def _maintenance_data(request):
    default_from, default_to = _default_range()
    date_from = _parse_date(request.GET.get('date_from'), default_from)
    date_to = _parse_date(request.GET.get('date_to'), default_to)
    equipment_id = _clean_id(request.GET.get('equipment', ''))  # ?equipment=abc is ignored

    logs = MaintenanceLog.objects.filter(
        maintenance_date__gte=date_from, maintenance_date__lte=date_to
    ).select_related('equipment', 'assigned_technician')
    from compulab.timeutils import filter_local_date_range
    issues = filter_local_date_range(
        EquipmentIssue.objects.all(), 'date_reported', date_from, date_to,
    ).select_related('equipment')
    # damaged, still to be inspected (former "Needs check"), or out of use
    damaged = InventoryItem.objects.filter(condition='damaged') | \
        InventoryItem.objects.filter(needs_inspection=True) | \
        InventoryItem.objects.filter(status__in=('retired', 'disposed'))
    damaged = damaged.distinct().select_related('lab')

    all_equipment = InventoryItem.objects.order_by('name')
    if request.user.role == 'incharge':
        own = _scoped_lab_id(request, '')
        from labs.scope import maintenance_lab_q
        logs = logs.filter(maintenance_lab_q(own))
        issues = issues.filter(equipment__lab_id=own)
        damaged = damaged.filter(lab_id=own)
        all_equipment = all_equipment.filter(lab_id=own)

    if equipment_id:
        logs = logs.filter(equipment_id=equipment_id)
        issues = issues.filter(equipment_id=equipment_id)
        damaged = damaged.filter(pk=equipment_id)

    scheduled = logs.filter(completed=False).order_by('maintenance_date')
    performed = logs.filter(completed=True).order_by('-maintenance_date')

    return {
        'date_from': date_from, 'date_to': date_to, 'selected_equipment': equipment_id,
        'all_equipment': all_equipment,
        'scheduled': scheduled, 'performed': performed, 'issues': issues, 'damaged': damaged,
    }


class MaintenanceReportView(RoleRequiredMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/reports/maintenance.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(_maintenance_data(self.request))
        return ctx


def export_maintenance(request):
    _require_report_access(request)
    data = _maintenance_data(request)
    fmt = request.GET.get('format', 'pdf')
    title = 'Maintenance Report'
    period = f"{data['date_from']} to {data['date_to']}"

    headers = ['Section', 'Equipment', 'Date', 'Technician / Notes', 'Status']
    body = []
    for log in data['scheduled']:
        body.append(['Scheduled', log.subject_name, str(log.maintenance_date),
                      log.assigned_technician.get_full_name() if log.assigned_technician else '—', 'Pending'])
    for log in data['performed']:
        body.append(['Repair performed', log.subject_name, str(log.maintenance_date),
                      (log.completion_notes or log.notes)[:80], 'Completed'])
    for item in data['damaged']:
        # Name the actual reason: "Needs Check" isn't damage and nothing here
        # tracks lost items, so the old blanket "Lost/Damaged" was inaccurate.
        reason = ('Retired' if item.status in ('retired', 'disposed') else
                  'Needs inspection' if item.needs_inspection and item.condition != 'damaged' else
                  item.get_condition_display())
        body.append([reason, item.name, str(item.last_checked or '—'),
                      f'{item.get_condition_display()} — {item.lab.name}', item.get_status_display()])

    if fmt == 'excel':
        _log_report(request, 'maintenance', 'excel')
        return _export_excel(title, _with_lab(request, period), headers, body, 'maintenance_report.xlsx')
    _log_report(request, 'maintenance', 'pdf')
    return _export_pdf(title, _with_lab(request, period), headers, body, 'maintenance_report.pdf')


# ---------------------------------------------------------------------------
# Reporting & Analytics overview — quick summary export (the header's
# Export PDF / Export Excel buttons). Uses the same lab-utilization
# computation as the main report, just condensed to one summary table.
# ---------------------------------------------------------------------------

def export_analytics_overview(request):
    _require_report_access(request)
    data = _lab_utilization_data(request)
    fmt = request.GET.get('format', 'pdf')
    title = 'Reporting & Analytics — Overview'
    period = f"{data['date_from']} to {data['date_to']}"
    headers = ['Lab', 'Sessions', 'Total Hours', 'Utilization %']
    body = [[r['lab'].name, r['total_sessions'], r['total_hours'], f"{r['utilization_pct']}%"] for r in data['rows']]
    if fmt == 'excel':
        return _export_excel(title, _with_lab(request, period), headers, body, 'analytics_overview.xlsx')
    return _export_pdf(title, _with_lab(request, period), headers, body, 'analytics_overview.pdf')


# ---------------------------------------------------------------------------
# generic PDF / Excel export helpers
# ---------------------------------------------------------------------------

def export_pc_status_report(request):
    """Exports the currently filtered PC Power Status list (same lab/status/
    search filters as the on-screen page) as a PDF or Excel snapshot."""
    _require_report_access(request)

    lab_id = _scoped_lab_id(request, request.GET.get('lab', ''))
    status_filter = request.GET.get('status', '')
    q = request.GET.get('q', '').strip()

    pcs = PC.objects.select_related('lab', 'current_user')
    if request.GET.get('inactive') != '1':
        pcs = pcs.active()          # same as the page: inactive / retired only with "Show inactive"
    if lab_id:
        pcs = pcs.filter(lab_id=lab_id)
    if status_filter:
        from labs.pc_state import filter_state
        pcs = filter_state(pcs, status_filter)
    if q:
        from django.db.models import Q
        pcs = pcs.filter(
            Q(pc_id__icontains=q) |
            Q(current_user__first_name__icontains=q) |
            Q(current_user__last_name__icontains=q) |
            Q(current_user__id_number__icontains=q) |
            Q(current_user__email__icontains=q)
        )
    pcs = pcs.order_by('lab__name', 'pc_id')

    title = 'PC Power Status Report'
    period = f'As of {timezone.localtime(timezone.now()).strftime("%B %d, %Y %H:%M")}'
    # Health uses the same grouping as the Reports & Analytics donut
    # (pc_health_label): Offline is never reported as Damaged.
    # Status = automatic (ping / agent / session); PC Condition = manual.
    headers = ['PC ID', 'Lab', 'IP Address', 'Status', 'PC Condition', 'Health', 'Current User', 'Last Active']
    body = []
    for pc in pcs:
        user_name = pc.current_user.display_name if pc.current_user else '—'
        last_active = timezone.localtime(pc.last_active).strftime('%b %d, %Y %H:%M') if pc.last_active else '—'
        body.append([pc.pc_id, pc.lab.name, pc.ip_address or '—', pc.get_status_display(),
                     pc.get_condition_display() if pc.condition else '—',
                     pc_health_label(pc.display_state), user_name, last_active])

    fmt = request.GET.get('format', 'pdf')
    if fmt == 'excel':
        return _export_excel(title, _with_lab(request, period), headers, body, 'pc_power_status_report.xlsx')
    return _export_pdf(title, _with_lab(request, period), headers, body, 'pc_power_status_report.pdf')


# ---------------------------------------------------------------------------
# generic PDF / Excel export helpers
# ---------------------------------------------------------------------------

def _export_pdf(title, period, headers, rows, filename, *, pagesize=None, period_label='Period',
                meta_lines=(), empty_text='No data for this filter.', col_weights=None, wrap=False):
    """Optional keywords (defaults = the original behaviour): pagesize, the
    'Period' label, extra header lines, the empty-table text, relative column
    widths and wrapping of long cell text."""
    from io import BytesIO
    from django.conf import settings
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import (
        SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image, HRFlowable,
    )

    INK = colors.HexColor('#12171d')
    TEAL = colors.HexColor('#3ed6c4')
    TEXT_DIM = colors.HexColor('#4d5761')
    BORDER = colors.HexColor('#d8dde1')
    ROW_ALT = colors.HexColor('#f2f7f6')

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=pagesize or landscape(letter), title=title,
        topMargin=0.45 * inch, bottomMargin=0.45 * inch,
        leftMargin=0.5 * inch, rightMargin=0.5 * inch,
    )
    styles = getSampleStyleSheet()
    school_style = ParagraphStyle('school', parent=styles['Normal'], fontSize=9,
                                   textColor=TEXT_DIM, spaceAfter=1, leading=11)
    title_style = ParagraphStyle('titleStyle', parent=styles['Title'], textColor=INK,
                                  fontSize=17, leading=20, spaceAfter=2, spaceBefore=0)
    meta_style = ParagraphStyle('meta', parent=styles['Normal'], fontSize=8.5,
                                 textColor=TEXT_DIM, leading=11)

    header_text = [
        Paragraph('DANAO TECHNOLOGICAL COLLEGE', school_style),
        Paragraph(f'CompuLab — {title}', title_style),
        Paragraph(
            f'{period_label}: {period} &nbsp;&nbsp;&middot;&nbsp;&nbsp; '
            f'Generated {timezone.localtime(timezone.now()).strftime("%B %d, %Y %H:%M")}',
            meta_style,
        ),
    ]
    from xml.sax.saxutils import escape as _xml_escape
    header_text += [Paragraph(_xml_escape(str(line)), meta_style) for line in meta_lines]

    logo_path = settings.BASE_DIR / 'static' / 'img' / 'logo.jpg'
    if logo_path.exists():
        logo_cell = Image(str(logo_path), width=0.72 * inch, height=0.72 * inch)
    else:
        logo_cell = ''

    header_table = Table([[logo_cell, header_text]], colWidths=[0.95 * inch, None])
    header_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (0, 0), 0),
        ('LEFTPADDING', (1, 0), (1, 0), 12),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))

    elements = [
        header_table,
        Spacer(1, 8),
        HRFlowable(width='100%', thickness=1.6, color=TEAL, spaceAfter=14),
    ]

    if wrap:
        cell_style = ParagraphStyle('cell', parent=styles['Normal'], fontSize=7, leading=8.6)
        body = [[Paragraph(_xml_escape(str(cell)).replace(chr(10), '<br/>'), cell_style) for cell in row] for row in rows]
    else:
        body = [[str(cell) for cell in row] for row in rows]
    head = headers
    if wrap:  # header labels wrap too, so narrow columns don't overlap
        head_style = ParagraphStyle('head', parent=styles['Normal'], fontSize=7.5, leading=9,
                                    fontName='Helvetica-Bold', textColor=TEAL)
        head = [Paragraph(_xml_escape(str(h)), head_style) for h in headers]
    data = [head] + body if rows else [head, [empty_text] + [''] * (len(headers) - 1)]
    col_widths = None
    if col_weights:
        total_weight = float(sum(col_weights))
        col_widths = [doc.width * w / total_weight for w in col_weights]
    table = Table(data, repeatRows=1, colWidths=col_widths)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), INK),
        ('TEXTCOLOR', (0, 0), (-1, 0), TEAL),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('GRID', (0, 0), (-1, -1), 0.5, BORDER),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, ROW_ALT]),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
    ]))
    elements.append(table)

    def _footer(canvas, doc_):
        canvas.saveState()
        canvas.setStrokeColor(BORDER)
        canvas.line(0.5 * inch, 0.35 * inch, doc_.pagesize[0] - 0.5 * inch, 0.35 * inch)
        canvas.setFont('Helvetica', 7.5)
        canvas.setFillColor(TEXT_DIM)
        canvas.drawString(0.5 * inch, 0.22 * inch, 'CompuLab — Danao Technological College')
        canvas.drawRightString(doc_.pagesize[0] - 0.5 * inch, 0.22 * inch, f'Page {doc_.page}')
        canvas.restoreState()

    doc.build(elements, onFirstPage=_footer, onLaterPages=_footer)

    buffer.seek(0)
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def _export_excel(title, period, headers, rows, filename, *, sheet_title=None, period_label='Period',
                  meta_lines=(), empty_text='No data for this filter.', wrap_cols=(), escape_formulas=False,
                  extra_sheets=()):
    """Optional keywords (defaults = the original behaviour): sheet name, the
    'Period' label, extra info lines above the table, the empty-table text,
    1-based columns to wrap, and escaping of text that Excel would run as a
    formula (= + - @). datetime values are written as real Excel dates.

    extra_sheets: further worksheets in the same workbook and the same design,
    each a dict with 'sheet_title', 'headers' and 'rows' (and optionally
    'title', 'meta_lines', 'empty_text', 'wrap_cols')."""
    from io import BytesIO
    from openpyxl import Workbook

    wb = Workbook()
    _fill_excel_sheet(
        wb.active, title, period, headers, rows, sheet_title=sheet_title, period_label=period_label,
        meta_lines=meta_lines, empty_text=empty_text, wrap_cols=wrap_cols, escape_formulas=escape_formulas,
    )
    for extra in extra_sheets:
        _fill_excel_sheet(
            wb.create_sheet(), extra.get('title', title), period, extra['headers'], extra['rows'],
            sheet_title=extra['sheet_title'], period_label=period_label,
            meta_lines=extra.get('meta_lines', meta_lines), empty_text=extra.get('empty_text', empty_text),
            wrap_cols=extra.get('wrap_cols', ()), escape_formulas=escape_formulas,
        )

    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def _fill_excel_sheet(ws, title, period, headers, rows, *, sheet_title=None, period_label='Period',
                      meta_lines=(), empty_text='No data for this filter.', wrap_cols=(), escape_formulas=False):
    """Writes one report worksheet: logo + college/title/period header, a
    styled table with frozen header row, filter and fitted column widths."""
    from django.conf import settings
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    INK = '12171D'
    TEAL = '3ED6C4'
    TEXT_DIM = '8B98A3'
    ROW_ALT = 'F2F7F6'
    BORDER_COLOR = 'D8DDE1'
    thin = Side(style='thin', color=BORDER_COLOR)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.title = (sheet_title or title)[:31]

    n_cols = max(len(headers), 1)
    last_col_letter = get_column_letter(n_cols)
    text_col = 1

    logo_path = settings.BASE_DIR / 'static' / 'img' / 'logo.jpg'
    if logo_path.exists():
        img = XLImage(str(logo_path))
        img.width = 58
        img.height = 58
        ws.add_image(img, 'A1')
        text_col = 2  # leave column A clear for the logo

    ws.row_dimensions[1].height = 15
    ws.row_dimensions[2].height = 24
    ws.row_dimensions[3].height = 15
    ws.column_dimensions['A'].width = 9

    ws.cell(row=1, column=text_col, value='DANAO TECHNOLOGICAL COLLEGE').font = Font(size=9, color=TEXT_DIM)
    ws.cell(row=2, column=text_col, value=f'CompuLab — {title}').font = Font(size=15, bold=True, color=INK)
    ws.cell(row=3, column=text_col,
            value=(f'{period_label}: {period}   ·   Generated '
                   f'{timezone.localtime(timezone.now()).strftime("%B %d, %Y %H:%M")}')
            ).font = Font(size=9, color=TEXT_DIM)

    for i, line in enumerate(meta_lines):
        ws.cell(row=4 + i, column=text_col, value=str(line)).font = Font(size=9, color=TEXT_DIM)
    header_row = 5 + len(meta_lines)
    for i, h in enumerate(headers, start=1):
        c = ws.cell(row=header_row, column=i, value=h)
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor=INK)
        c.border = border
        c.alignment = Alignment(vertical='center')

    ws.freeze_panes = ws.cell(row=header_row + 1, column=1)

    if rows:
        for r_i, row in enumerate(rows):
            excel_row = header_row + 1 + r_i
            row_fill = PatternFill('solid', fgColor=ROW_ALT) if r_i % 2 == 1 else None
            for c_i, val in enumerate(row, start=1):
                if escape_formulas and isinstance(val, str) and val[:1] in ('=', '+', '-', '@'):
                    val = "'" + val  # stored as text, never run as a formula
                cell = ws.cell(row=excel_row, column=c_i, value=val)
                cell.border = border
                if isinstance(val, datetime):
                    cell.number_format = 'yyyy-mm-dd hh:mm'
                if c_i in wrap_cols:
                    cell.alignment = Alignment(wrap_text=True, vertical='top')
                if row_fill:
                    cell.fill = row_fill
        last_row = header_row + len(rows)
    else:
        ws.cell(row=header_row + 1, column=1, value=empty_text)
        last_row = header_row + 1

    ws.auto_filter.ref = f'A{header_row}:{last_col_letter}{last_row}'

    for col_idx in range(1, n_cols + 1):
        col_letter = get_column_letter(col_idx)
        length = max(
            (16 if isinstance(ws.cell(row=r, column=col_idx).value, datetime)
             else len(str(ws.cell(row=r, column=col_idx).value))
             for r in range(header_row, last_row + 1)
             if ws.cell(row=r, column=col_idx).value is not None),
            default=10,
        )
        ws.column_dimensions[col_letter].width = min(max(length + 2, 10), 50)
    return ws
