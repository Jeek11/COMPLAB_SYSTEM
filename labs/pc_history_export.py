"""PDF / Excel export of one PC's Session History (PC Activity Log detail page,
/labs/pc-activity/?detail_pc=<id>).

The sessions come from exactly the same code the page uses
(_pc_activity_filter_logs + _pc_activity_overview_groups), so the file has the
same filters, the same sessions and the same newest-first order as the
Session Timeline. Files are built with the shared report helpers in
labs/reports.py, so they look like every other CompuLab export.
"""
import re
from datetime import timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.dateformat import format as date_format
from django.utils.dateparse import parse_date

from labs.models import PC, PCActivityLog
from labs.scope import scope_to_incharge_lab

MISSING = '—'
SESSION_HEADERS = ['Login time', 'Logout time', 'User', 'User type', 'Duration', 'Status']
APP_HEADERS = ['Session login', 'User', 'Application', 'Window title', 'Start', 'End', 'Duration']
# Query parameters the page itself filters on (see _pc_activity_filter_logs).
FILTER_KEYS = ('lab', 'pc', 'student', 'day', 'time_range', 'q')


def _when(dt):
    """Same style as the page's session details ('Nov 30, 2026 9:05:12 AM')."""
    return date_format(timezone.localtime(dt), 'M d, Y g:i:s A') if dt else MISSING


def _user(session):
    if session['student']:
        return session['student'].display_name or MISSING
    return session['guest_name'] or MISSING


def _user_type(session):
    """What the page's User column shows next to the name: the account's role
    (Student, Instructor, ...) or Guest for a Manual Unlock walk-in."""
    if session['student']:
        return session['student'].get_role_display() or MISSING
    return 'Guest' if session['guest_name'] else MISSING


def _status(session):
    return 'Active' if session['status'] == 'active' else 'Completed'


def _safe_name(text, fallback):
    return re.sub(r'[^A-Za-z0-9_-]+', '', str(text or '')) or fallback


def _empty_message(pc, day, day_date, has_logs):
    """The Session Timeline's own empty-state text (pc_activity_log.html)."""
    if day:
        shown = date_format(day_date, 'M j, Y') if day_date else day
        return f'No sessions found for {pc.pc_id} on {shown}.'
    if has_logs:
        return 'No sessions match these filters.'
    return f'No sessions recorded for {pc.pc_id} yet.'


def _page_query(request, pc):
    params = {k: request.GET.get(k, '') for k in FILTER_KEYS}
    params = {k: v for k, v in params.items() if v}
    params['detail_pc'] = pc.pk
    return urlencode(params)


def export_pc_session_history(request):
    from labs.reports import _require_report_access, _export_pdf, _export_excel
    from labs.views import (
        PCActivityLogView, _pc_activity_filter_logs, _pc_activity_overview_groups,
        _pc_activity_fmt_duration,
    )
    from accounts.models import ActivityLog

    _require_report_access(request)  # Admin / Lab In-Charge only, others 403

    raw_pc = request.GET.get('detail_pc', '')
    if not str(raw_pc).isdigit():
        raise Http404('No PC selected.')
    # Retired / inactive PCs included on purpose: their history stays exportable.
    pc = PC.objects.select_related('lab').filter(pk=int(raw_pc)).first()
    if pc is None:
        raise Http404('PC not found.')
    if not scope_to_incharge_lab(PC.objects.filter(pk=pc.pk), request.user, 'lab_id').exists():
        raise PermissionDenied  # a Lab In-Charge asking for another lab's PC

    fmt = 'excel' if request.GET.get('format') in ('excel', 'xlsx') else 'pdf'
    now = timezone.localtime()

    # Exactly what the page does for ?detail_pc=<id>.
    logs, filters = _pc_activity_filter_logs(
        request, PCActivityLog.objects.select_related('pc', 'pc__lab', 'student', 'session'),
    )
    logs = logs.filter(pc_id=pc.pk)
    _sessions, grouped, _groups = _pc_activity_overview_groups(logs, now, PCActivityLogView.SESSION_GAP)
    group = grouped.get(pc.pk)
    sessions = group['sessions'] if group else []

    day = filters['day']
    try:
        day_date = parse_date(day) if day else None
    except ValueError:
        day_date = None

    if not sessions:
        has_logs = scope_to_incharge_lab(
            PCActivityLog.objects.filter(pc_id=pc.pk), request.user, 'pc__lab_id').exists()
        messages.info(request, _empty_message(pc, day, day_date, has_logs))
        return redirect(f"{reverse('pc_activity_log')}?{_page_query(request, pc)}")

    # Header lines, matching the page header ("15 sessions · 2h 10m 38s total").
    count = len(sessions)
    summary = f"{count} session{'' if count == 1 else 's'}"
    if day:
        summary += f' · {day}'
    summary += f" · {_pc_activity_fmt_duration(group['total_duration'])} total"
    filter_text = day_date.isoformat() if day_date else 'All dates'
    badge = getattr(pc, 'lifecycle_badge', '')
    lab_name = pc.lab.name if pc.lab_id else MISSING
    generated_by = getattr(request.user, 'display_name', '') or request.user.get_username()
    meta_lines = [
        f"PC: {pc.pc_id}{f' ({badge})' if badge else ''}   ·   Laboratory: {lab_name}",
        f'Generated by: {generated_by}',
        f'Summary: {summary}',
    ]

    rows = [[
        _when(s['login_time']),
        _when(s['logout_time']),
        _user(s),
        _user_type(s),
        _pc_activity_fmt_duration(s['duration']) if s['duration'] else MISSING,
        _status(s),
    ] for s in sessions]

    filename = (f"{_safe_name(pc.pc_id, 'PC')}_{_safe_name(lab_name, 'Lab')}_Session_History_"
                f"{day_date.isoformat() if day_date else 'All'}.{'xlsx' if fmt == 'excel' else 'pdf'}")
    title = 'PC Activity Log'

    if fmt == 'excel':
        # Application activity the page records for these sessions (the
        # Session Details "Window / Application Activity" list), oldest
        # first inside each session. Blank-title samples carry no activity.
        app_rows = []
        for s in sessions:
            for b in s['blocks']:
                if not ((b['title'] or '').strip() or (b.get('url') or '').strip()):
                    continue
                dur = b['end'] - b['start']
                app_rows.append([
                    _when(s['login_time']),
                    _user(s),
                    b['site_label'] or MISSING,
                    b['title'] or MISSING,
                    _when(b['start']),
                    _when(b['end']),
                    _pc_activity_fmt_duration(dur) if dur > timedelta(0) else MISSING,
                ])
        extra = []
        if app_rows:
            extra.append({
                'sheet_title': 'Application activity', 'headers': APP_HEADERS, 'rows': app_rows,
                'wrap_cols': (4,),
            })
        response = _export_excel(
            title, filter_text, SESSION_HEADERS, rows, filename,
            sheet_title='Session history', period_label='Filter', meta_lines=meta_lines,
            escape_formulas=True, extra_sheets=extra,
        )
    else:
        response = _export_pdf(
            title, filter_text, SESSION_HEADERS, rows, filename,
            period_label='Filter', meta_lines=meta_lines,
            col_weights=[2.2, 2.2, 2.6, 1.3, 1.3, 1.1], wrap=True,
        )

    ActivityLog.objects.create(
        actor=request.user, action=ActivityLog.PC_ACTIVITY_EXPORT, pc=pc,
        target_identifier=f'{pc.pc_id} — {lab_name}',
        details=(f"PC activity log of {pc.pc_id} ({lab_name}) exported as "
                 f"{'Excel' if fmt == 'excel' else 'PDF'} by {generated_by} — "
                 f"filter: {filter_text}; {summary}")[:2000],
    )
    return response
