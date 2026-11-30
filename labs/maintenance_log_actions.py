"""Filtered Maintenance Logs Excel/PDF export and protected scheduled-record removal.

Separate from the large views.py to keep patches small and predictable.
"""
import logging
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from labs.models import MaintenanceLog
from labs.scope import scope_maintenance

logger = logging.getLogger(__name__)


def _filtered_logs(request):
    # Single source of truth: exactly the list page's lab + search + state + outcome filters.
    from labs.views import MaintenanceLogListView
    view = MaintenanceLogListView()
    view.request = request
    return view.get_queryset()


EXPORT_HEADERS = [
    'ID', 'Equipment', 'Asset Tag', 'Laboratory', 'Workstation', 'Problem',
    'Assigned Technician', 'Planned Date', 'Started On', 'Status',
    'Outcome', 'Notes', 'Completion Notes', 'Completed At',
]


def _export_rows(request, queryset=None):
    """Use the current list filtering/access scope and optional page-row selection."""
    rows = []
    queryset = queryset if queryset is not None else _filtered_logs(request)
    for log in queryset.iterator(chunk_size=500):
        equipment = log.equipment
        pc = log.pc or (equipment.assigned_pc if equipment else None)
        lab = equipment.lab if equipment else (pc.lab if pc else None)
        rows.append([
            log.pk,
            equipment.name if equipment else (pc.pc_id if pc else ''),
            equipment.asset_tag if equipment else '',
            lab.name if lab else '',
            pc.pc_id if pc else '',
            log.problem or '',
            log.assigned_technician.display_name if log.assigned_technician else '',
            log.maintenance_date.isoformat() if log.maintenance_date else '',
            log.started_on.isoformat() if log.started_on else '',
            log.state_label,
            log.get_outcome_display() if log.outcome else '',
            log.notes or '',
            log.completion_notes or '',
            log.completed_at.isoformat() if log.completed_at else '',
        ])
    return rows


@login_required
def maintenance_logs_export(request):
    if request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied
    fmt = request.GET.get('format', 'excel').lower()
    # Do not silently return a PDF for a typo, or retain the old CSV endpoint.
    if fmt not in ('excel', 'pdf'):
        return HttpResponseBadRequest('Choose Excel or PDF export.')

    from labs.reports import _export_excel, _export_pdf, _with_lab
    from django.utils import timezone
    from reportlab.lib.pagesizes import A3, landscape

    title = 'Maintenance Logs'
    period = _with_lab(request, 'All matching maintenance records')
    filters = []
    for key, label in (('q', 'Search'), ('lab', 'Lab ID'), ('state', 'Status'), ('outcome', 'Outcome')):
        if request.GET.get(key):
            filters.append(f'{label}: {request.GET[key]}')
    meta = tuple(filters) or ('All visible records',)
    queryset = _filtered_logs(request)
    selected = request.GET.getlist('selected')
    if selected:
        # Explicit selection must contain valid IDs. Filter after scoping so
        # forged identifiers cannot expose maintenance from another laboratory.
        if len(selected) > 500 or any(not pk.isdecimal() or int(pk) < 1 for pk in selected):
            return HttpResponseBadRequest('Invalid selected maintenance IDs.')
        queryset = queryset.filter(pk__in=set(map(int, selected)))
        meta += (f'Selected maintenance records: {queryset.count()}',)
    rows = _export_rows(request, queryset=queryset)
    if fmt == 'excel':
        return _export_excel(
            title, period, EXPORT_HEADERS, rows, 'maintenance_logs.xlsx',
            sheet_title='Maintenance Logs', period_label='Scope', meta_lines=meta,
            wrap_cols=(2, 6, 12, 13), escape_formulas=True,
        )
    return _export_pdf(
        title, period, EXPORT_HEADERS, rows, 'maintenance_logs.pdf',
        pagesize=landscape(A3), period_label='Scope', meta_lines=meta,
        wrap=True, col_weights=[0.6, 1.4, 1, 1.1, 0.9, 2.2, 1.4, 1, 1, 1, 1, 1.5, 1.5, 1],
    )


@login_required
@require_POST
@transaction.atomic
def maintenance_log_delete(request, pk):
    if request.user.role != 'admin':
        raise PermissionDenied
    log = get_object_or_404(
        scope_maintenance(MaintenanceLog.objects.select_for_update().select_related('equipment', 'pc'), request.user),
        pk=pk,
    )
    if log.started_on or log.completed:
        messages.error(request, 'Only scheduled maintenance that has not started can be deleted. '
                                'Started and completed records are kept for equipment history.')
    else:
        label = log.subject_name
        logger.warning('Scheduled maintenance deleted: id=%s, equipment=%s, user_id=%s',
                       log.pk, label, request.user.pk)
        # Preserve an audit entry even after the maintenance row is removed.
        from accounts.models import ActivityLog
        ActivityLog.objects.create(
            actor=request.user, action='delete',
            target_identifier=f'maintenance:{log.pk}'[:150],
            details=f'Scheduled maintenance #{log.pk} for {label} deleted by {request.user.display_name}'[:2000],
        )
        log.delete()
        messages.success(request, 'Scheduled maintenance removed.')
    params = {key: request.POST.get(key, '') for key in ('q', 'state', 'outcome', 'lab', 'per_page')}
    params = {key: value for key, value in params.items() if value}
    url = reverse('maintenance_logs')
    return redirect(url + ('?' + urlencode(params) if params else ''))


@login_required
@require_POST
@transaction.atomic
def maintenance_logs_bulk_delete(request):
    """Delete selected *unstarted scheduled* logs, or none at all.

    A forged or mixed selection must not partially delete records. The
    database lock prevents a concurrent Start/Complete action racing deletion.
    """
    if request.user.role != 'admin':
        raise PermissionDenied

    raw_ids = request.POST.getlist('selected')
    if not raw_ids or len(raw_ids) > 500 or any(
        not value.isdecimal() or int(value) <= 0 for value in raw_ids
    ):
        return HttpResponseBadRequest('Select between 1 and 500 valid maintenance records.')
    ids = set(map(int, raw_ids))
    if len(ids) != len(raw_ids):
        return HttpResponseBadRequest('Duplicate maintenance IDs are not allowed.')

    logs = list(scope_maintenance(
        MaintenanceLog.objects.select_for_update().select_related('equipment', 'pc'),
        request.user,
    ).filter(pk__in=ids).order_by('pk'))
    if len(logs) != len(ids):
        # Avoid deleting a partial selection if a record was removed or is
        # inaccessible in the meantime.
        return HttpResponseBadRequest('Selection is outdated. Refresh and select records again.')

    params = {key: request.POST.get(key, '') for key in ('q', 'state', 'outcome', 'lab', 'per_page')}
    params = {key: value for key, value in params.items() if value}
    return_url = reverse('maintenance_logs')
    if params:
        return_url += '?' + urlencode(params)

    if any(log.started_on or log.completed or log.state != 'scheduled' for log in logs):
        messages.error(
            request,
            'Nothing deleted. Bulk Delete is allowed only for scheduled maintenance '
            'that has not started. Deselect in-progress and completed records.',
        )
        return redirect(return_url)

    from accounts.models import ActivityLog
    for log in logs:
        label = log.subject_name
        ActivityLog.objects.create(
            actor=request.user, action='delete',
            target_identifier=f'maintenance:{log.pk}'[:150],
            details=(
                f'Scheduled maintenance #{log.pk} for {label} bulk-deleted '
                f'by {request.user.display_name}'
            )[:2000],
        )
        logger.warning('Scheduled maintenance bulk-deleted: id=%s, equipment=%s, user_id=%s',
                       log.pk, label, request.user.pk)
        log.delete()

    messages.success(request, f'{len(logs)} scheduled maintenance record(s) deleted.')
    return redirect(return_url)


@login_required
@require_POST
@transaction.atomic
def maintenance_logs_bulk_remove(request):
    """Admin-only removal from the list for ALL states incl. fixed/completed.

    NEVER hard-delete started/completed maintenance: other records and
    synchronization rules may still reference it. Active maintenance stays
    operational until completed using the existing workflow.
    """
    if request.user.role != 'admin':
        raise PermissionDenied
    raw = request.POST.getlist('selected')
    if (not raw or len(raw) > 500 or len(raw) != len(set(raw)) or
            any(not x.isdecimal() or int(x) < 1 for x in raw)):
        return HttpResponseBadRequest('Select 1 to 500 unique maintenance logs.')
    ids = set(map(int, raw))
    logs = list(scope_maintenance(
        MaintenanceLog.objects.select_for_update().select_related('equipment', 'pc'),
        request.user,
    ).filter(pk__in=ids, maintenance_list_hidden=False).order_by('pk'))
    if len(logs) != len(ids):
        return HttpResponseBadRequest('Invalid or outdated selection. Refresh the list.')
    from accounts.models import ActivityLog
    for log in logs:
        ActivityLog.objects.create(
            actor=request.user, action='delete',
            target_identifier=f'maintenance:{log.pk}'[:150],
            details=(f'Maintenance #{log.pk} removed from visible list by '
                     f'{request.user.display_name}; original record preserved. '
                     f'Previous state: {log.state_label}, outcome: {log.outcome or "none"}')[:2000],
        )
    MaintenanceLog.objects.filter(pk__in=ids).update(maintenance_list_hidden=True)
    messages.success(request, f'{len(logs)} maintenance record(s) removed from this list. Repair history preserved.')
    params = {key: request.POST.get(key, '') for key in ('q', 'state', 'outcome', 'lab', 'per_page')}
    params = {key: value for key,value in params.items() if value}
    url = reverse('maintenance_logs')
    return redirect(url + ('?' + urlencode(params) if params else ''))
