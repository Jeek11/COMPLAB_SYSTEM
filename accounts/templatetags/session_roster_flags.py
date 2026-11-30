"""Reviewable Not-in-session access records on PC Activity and Attendance."""
from django import template
from django.template.loader import render_to_string
from django.utils.dateparse import parse_date
from django.utils.safestring import mark_safe
from accounts.models import ActivityLog

register = template.Library()
MARKER = '[NOT_IN_SESSION:session='


PARTIAL = 'accounts/partials/not_in_session_audit.html'


@register.simple_tag(takes_context=True)
def not_in_session_audit(context, session=None):
    """Render the partial directly instead of using @inclusion_tag.

    inclusion_tag calls Context.new() -> copy(context), which crashes on
    Python 3.14 + Django < 5.2.8 ("'super' object has no attribute 'dicts'").
    Rendering with a plain dict avoids copying the Context entirely.
    """
    return mark_safe(render_to_string(PARTIAL, _audit_context(context, session)))


def _audit_context(context, session=None):
    request = context.get('request')
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return {'entries': []}

    qs = ActivityLog.objects.filter(
        action='pc_unlock', pc__isnull=False, details__contains=MARKER,
    ).select_related('pc', 'pc__lab')

    role = getattr(user, 'role', '')
    if session is not None:
        # The Instructor can see the alert on their own scheduled class,
        # but cannot use the template tag to enumerate another instructor's.
        if role == 'instructor' and not (
            session.instructor_id == user.pk or
            (session.roster_id and session.roster.instructor_id == user.pk)
        ):
            return {'entries': []}
        if role not in ('instructor', 'admin', 'incharge'):
            return {'entries': []}
        if role == 'incharge' and getattr(user, 'assigned_lab_id', None) != session.lab_id:
            return {'entries': []}
        qs = qs.filter(details__contains=f'{MARKER}{session.pk}]')
    else:
        if role not in ('admin', 'incharge'):
            return {'entries': []}
        if role == 'incharge':
            lab_id = getattr(user, 'assigned_lab_id', None)
            if not lab_id:
                return {'entries': []}
            qs = qs.filter(pc__lab_id=lab_id)
        params = request.GET
        if (params.get('lab') or '').isdigit():
            qs = qs.filter(pc__lab_id=int(params['lab']))
        pc_value = params.get('detail_pc') or params.get('pc') or ''
        if pc_value.isdigit():
            qs = qs.filter(pc_id=int(pc_value))
        from compulab.timeutils import local_day_bounds
        day_start, day_end = local_day_bounds(params.get('day') or '')
        if day_start:
            qs = qs.filter(created_at__gte=day_start, created_at__lt=day_end)

    entries = []
    needle = (request.GET.get('log_student') or '').strip().casefold() if session is not None else ''
    for log in qs.order_by('-created_at')[:200]:
        for line in (log.details or '').splitlines():
            if not line.startswith(MARKER):
                continue
            if session is not None and not line.startswith(f'{MARKER}{session.pk}]'):
                continue
            # Snapshot metadata recorded at LOGIN time. Do not recalculate
            # membership from today's roster: it may have changed later.
            info = line.partition('] ')[2]
            person = info.partition('User: ')[2].split(' | ', 1)[0]
            if needle and needle not in (log.target_identifier or '').casefold() and needle not in person.casefold():
                continue
            entries.append({
                'identifier': log.target_identifier,
                'pc': log.pc,
                'created_at': log.created_at,
                'details': info,
                'session_id': line[len(MARKER):].split(']', 1)[0],
            })
            if len(entries) >= 50:
                break
        if len(entries) >= 50:
            break
    return {'entries': entries, 'embedded': session is not None}
