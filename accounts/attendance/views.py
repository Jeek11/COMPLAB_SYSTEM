"""Instructor attendance pages, manual marking and summary exports."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseForbidden
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.generic import TemplateView

from accounts.mixins import RoleRequiredMixin
from accounts.attendance.policy import (
    attendance_status_for_time, session_phase, grace_minutes,
)
from accounts.attendance.services import _norm_id, _pc_detected_attendance
from accounts.attendance.services import (
    LOG_DEFAULT_WINDOW_DAYS,
    LOG_GROUPS_PER_PAGE,
    _instructor_log_groups,
    _instructor_summary_rows,
    _mark_candidates,
)


def session_attendance_mark(request, pk):
    """Manual roster attendance is writable ONLY during this class session.

    Do not trust disabled radios, posted IDs/statuses, or browser clocks.
    Reject the entire POST before any writes if any ID is not enrolled.
    """
    if not request.user.is_authenticated or request.user.role != 'instructor':
        raise PermissionDenied
    from django.db.models import Q
    from django.utils import timezone
    from django.contrib.auth import get_user_model
    from scheduling.models import Session, ManualAttendanceRecord

    session = get_object_or_404(
        Session.objects.filter(Q(instructor=request.user) | Q(roster__instructor=request.user))
        .select_related('roster', 'lab'), pk=pk,
    )
    phase = session_phase(session)
    roster_by_id = {
        _norm_id(member.id_number): member
        for member in session.roster.students.all()
    } if session.roster_id else {}

    if request.method == 'POST':
        if phase == 'upcoming':
            return HttpResponseForbidden("Session hasn't started yet.")
        if phase == 'ended':
            return HttpResponseForbidden('Session ended.')
        if not session.roster_id:
            return HttpResponseForbidden('Manual attendance requires a class roster.')

        action = request.POST.get('action', 'save')
        if action not in ('save', 'add_student', 'remove_student'):
            return HttpResponseForbidden('Invalid attendance action.')

        now = timezone.now()  # only server time is trusted
        if action == 'add_student':
            requested = [(request.POST.get('new_id_number', ''), request.POST.get('new_status', 'present'))]
        elif action == 'remove_student':
            requested = [(request.POST.get('remove_id_number', ''), None)]
        else:
            requested = [(k[7:], v) for k, v in request.POST.items() if k.startswith('status_')]

        # Validate the COMPLETE request before issuing any DB write.
        validated = []
        for identifier, submitted_status in requested:
            member = roster_by_id.get(_norm_id(identifier))
            if member is None or not _norm_id(identifier):
                return HttpResponseForbidden('Student is not enrolled in this class roster.')
            if action != 'remove_student' and submitted_status not in ('present', 'late', 'absent'):
                return HttpResponseForbidden('Invalid attendance status.')
            validated.append((member, submitted_status))

        if action == 'add_student' and validated:
            # Preserve the existing restriction that the Add form selects a
            # registered student account linked to this roster.
            student = getattr(validated[0][0], 'student', None)
            if student is None or getattr(student, 'role', None) != 'student':
                return HttpResponseForbidden('Select a registered roster student.')

        # An on-time PC login is stronger evidence than a later manual
        # confirmation: do not turn a true 08:05 attendance into Late if
        # the instructor saves the form at 08:30.
        on_time_logins = set()
        if any(status in ('present', 'late') for _, status in validated):
            automatic = _pc_detected_attendance(session)
            on_time_logins = {
                _norm_id(row['id_number']) for row in automatic['present']
            }

        with transaction.atomic():
            for member, submitted_status in validated:
                identifier = member.id_number  # canonical stored roster ID
                if action == 'remove_student':
                    ManualAttendanceRecord.objects.filter(
                        session=session, id_number=identifier,
                    ).delete()
                    continue

                old = ManualAttendanceRecord.objects.filter(
                    session=session, id_number=identifier,
                ).first()
                # A previously recorded mark must not change from Present to
                # Late merely because the instructor later saved another row.
                if old is not None and old.status == submitted_status:
                    continue
                new_status = submitted_status
                if submitted_status == 'present':
                    # Existing server-side policy: a fresh manual Present
                    # after the grace period is Late, except where an earlier
                    # on-time PC event proves the student was present.
                    new_status = (
                        'present' if _norm_id(identifier) in on_time_logins
                        else attendance_status_for_time(session, now)
                    )
                elif submitted_status == 'late' and _norm_id(identifier) in on_time_logins:
                    # A later manual mark must not downgrade a verified
                    # on-time PC login into a Late.
                    new_status = 'present'
                ManualAttendanceRecord.objects.update_or_create(
                    session=session, id_number=identifier,
                    defaults={
                        'full_name': member.full_name,
                        'status': new_status,
                        'marked_by': request.user,
                    },
                )
        messages.success(request, 'Attendance saved.')
        return redirect('session_attendance_mark', pk=session.pk)

    records = {
        _norm_id(mark.id_number): mark
        for mark in ManualAttendanceRecord.objects.filter(session=session)
    }
    candidates = _mark_candidates(session) if session.roster_id else []
    for candidate in candidates:
        previous = records.get(_norm_id(candidate['id_number']))
        candidate['current_status'] = previous.status if previous else candidate['default_status']
    roster_students = [
        {'id_number': member.id_number, 'full_name': member.full_name}
        for member in session.roster.students.filter(student__isnull=False).order_by('full_name')
    ] if session.roster_id else []

    return render(request, 'accounts/session_attendance_mark.html', {
        'session': session,
        'candidates': candidates,
        'roster_students': roster_students,
        'not_started': phase == 'upcoming',
        'session_ended': phase == 'ended',
        'attendance_editable': phase == 'running' and bool(session.roster_id),
        'late_grace_minutes': grace_minutes(),
    })


def _subject_card_key(subject):
    """Stable URL-safe key for a subject without a linked class roster."""
    from hashlib import sha256

    canonical = (subject or '').strip().casefold()
    return 'subject-' + sha256(canonical.encode('utf-8')).hexdigest()[:20]


class AttendanceView(RoleRequiredMixin, TemplateView):
    allowed_roles = ['instructor']
    template_name = 'accounts/attendance.html'

    def get_context_data(self, **kwargs):
        from django.http import Http404
        from django.utils import timezone as tz
        from labs.reports import _parse_date
        from scheduling.models import Session

        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        today = tz.localdate()

        # One card per instructor-owned class roster ONLY. Anyone not on the
        # roster who used a PC during a roster session is shown in that
        # session's own Walk-in / Others section (see services).
        sessions = list(
            Session.objects.filter(instructor=user, roster__isnull=False)
            .select_related('roster', 'lab')
            .order_by('date', 'start_time', 'pk')
        )
        groups = {}
        for session in sessions:
            key = str(session.roster_id)
            name = session.roster.name or session.subject
            group = groups.setdefault(key, {'name': name, 'sessions': []})
            group['sessions'].append(session)

        ctx['class_cards'] = sorted((
            {
                'roster_key': key,
                'name': group['name'],
                'session_count': len(group['sessions']),
                'latest_session': group['sessions'][-1],
            }
            for key, group in groups.items()
        ), key=lambda card: (card['name'].casefold(), card['roster_key']))

        summary_date = _parse_date(self.request.GET.get('summary_date'), today)
        ctx['summary_date'] = summary_date

        selected_key = self.kwargs.get('roster_key')
        ctx['selected_roster_key'] = selected_key
        if selected_key is None:
            # Overview cards above the class list.
            from scheduling.models import RosterStudent
            roster_ids = [int(k) for k in groups]
            ctx['overview_stats'] = {
                'subjects': len(groups),
                'students': (
                    RosterStudent.objects.filter(roster_id__in=roster_ids)
                    .values('id_number').distinct().count()
                ) if roster_ids else 0,
                'sessions': len(sessions),
                'today': sum(1 for sess in sessions if sess.date == today),
            }
            return ctx

        selected = groups.get(selected_key)
        if selected is None:
            raise Http404('Class or subject not found for this instructor.')

        # The attendance summary now lives inside the class page: only this
        # class's sessions on the chosen date.
        ctx['summary_rows'] = [
            row for row in _instructor_summary_rows(user, summary_date)
            if str(row['session'].roster_id) == str(selected_key)
        ]

        ctx['selected_roster_label'] = selected['name']
        ctx['selected_session_choices'] = list(reversed(selected['sessions']))
        log_date = self.request.GET.get('log_date') or ''
        ctx['log_date'] = log_date
        ctx['log_student'] = self.request.GET.get('log_student', '')
        ctx['log_session'] = self.request.GET.get('log_session', '')
        try:
            per_page = int(self.request.GET.get('per_page', LOG_GROUPS_PER_PAGE))
        except (TypeError, ValueError):
            per_page = LOG_GROUPS_PER_PAGE
        if per_page not in (10, 25, 50):
            per_page = LOG_GROUPS_PER_PAGE
        ctx['attendance_per_page'] = per_page
        try:
            page = int(self.request.GET.get('page') or 1)
        except (TypeError, ValueError):
            page = 1

        # Validate any requested session ID against instructor-owned sessions.
        # The service also scopes the queryset by user + roster/subject.
        opts = {'roster_id': int(selected_key)}
        log_groups, log_filtered = _instructor_log_groups(
            user,
            day=_parse_date(log_date, None) if log_date else None,
            session_id=ctx['log_session'] or None,
            student=ctx['log_student'] or None,
            page=page,
            per_page=per_page,
            **opts,
        )
        ctx['log_groups'] = log_groups
        ctx['log_filtered'] = log_filtered
        ctx['log_window_days'] = LOG_DEFAULT_WINDOW_DAYS
        return ctx


def attendance_summary_export(request):
    if not request.user.is_authenticated or request.user.role != 'instructor':
        raise PermissionDenied
    from labs.reports import _parse_date
    from accounts.attendance.summary_report import export_summary
    from django.utils import timezone as tz

    day = _parse_date(request.GET.get('summary_date'), tz.localdate())
    rows = _instructor_summary_rows(request.user, day)
    roster_id = request.GET.get('roster_id')
    if roster_id:
        rows = [r for r in rows if str(r['session'].roster_id) == str(roster_id)]
    fmt = request.GET.get('format', 'pdf')
    return export_summary(rows, day, fmt)
