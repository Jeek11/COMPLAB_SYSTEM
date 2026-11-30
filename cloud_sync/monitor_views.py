"""
Cloud-only, READ-ONLY dashboard of what the lab server reported:
PC status, PC activity (what was on screen), PC actions / account log, and issues.
"""
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from django.utils.dateparse import parse_date

from django.shortcuts import render

from . import mirror
from .models import MirrorAccountLog, MirrorIssue, MirrorPC, MirrorPCActivity

TABS = [
    ('pcs', 'PC status'),
    ('activity', 'PC activity'),
    ('actions', 'PC actions & accounts'),
    ('issues', 'Issues'),
]
PAGE_SIZE = 50


def _day_range(qs, field, day):
    d = parse_date(day or '')
    if not d:
        return qs
    return qs.filter(**{f'{field}__date': d})


@login_required
def monitor(request):
    if getattr(settings, 'CLOUD_SYNC_ROLE', 'edge') != 'cloud':
        raise Http404  # on the lab server the normal pages already show this live
    if request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied

    tab = request.GET.get('tab', 'pcs')
    if tab not in dict(TABS):
        tab = 'pcs'
    q = (request.GET.get('q') or '').strip()
    lab = (request.GET.get('lab') or '').strip()
    day = (request.GET.get('date') or '').strip()

    if tab == 'pcs':
        qs = MirrorPC.objects.all()
        if lab:
            qs = qs.filter(lab_name=lab)
    elif tab == 'activity':
        qs = MirrorPCActivity.objects.all()
        if lab:
            qs = qs.filter(lab_name=lab)
        if q:
            qs = qs.filter(
                Q(student_name__icontains=q) | Q(student_id_number__icontains=q)
                | Q(guest_name__icontains=q) | Q(window_title__icontains=q)
                | Q(page_url__icontains=q) | Q(pc_id__icontains=q)
            )
        qs = _day_range(qs, 'captured_at', day)
    elif tab == 'actions':
        qs = MirrorAccountLog.objects.all()
        if lab:
            qs = qs.filter(lab_name=lab)
        if q:
            qs = qs.filter(
                Q(actor__icontains=q) | Q(target_identifier__icontains=q)
                | Q(details__icontains=q) | Q(action__icontains=q) | Q(pc_id__icontains=q)
            )
        qs = _day_range(qs, 'created_at', day)
    else:
        qs = MirrorIssue.objects.all()
        if lab:
            qs = qs.filter(lab_name=lab)
        if q:
            qs = qs.filter(
                Q(title__icontains=q) | Q(description__icontains=q)
                | Q(reported_by__icontains=q) | Q(pc_id__icontains=q)
            )
        status = (request.GET.get('status') or '').strip()
        if status:
            qs = qs.filter(status=status)

    page = Paginator(qs, PAGE_SIZE).get_page(request.GET.get('page'))

    # Group the PC grid by lab for display.
    pc_groups = []
    if tab == 'pcs':
        groups = {}
        for pc in page.object_list:
            groups.setdefault(pc.lab_name, []).append(pc)
        pc_groups = list(groups.items())

    labs = sorted(set(MirrorPC.objects.values_list('lab_name', flat=True)))
    last_seen = mirror.edge_last_seen()
    interval = getattr(settings, 'CLOUD_SYNC_INTERVAL_SECONDS', 60)
    fresh = bool(last_seen) and (timezone.now() - last_seen).total_seconds() <= interval * 3

    qs_keep = request.GET.copy()
    qs_keep.pop('page', None)
    return render(request, 'cloud_sync/monitor.html', {
        'tabs': TABS, 'tab': tab, 'page': page, 'pc_groups': pc_groups,
        'labs': labs, 'lab': lab, 'q': q, 'day': day,
        'status': (request.GET.get('status') or '').strip(),
        'last_seen': last_seen, 'edge_fresh': fresh,
        'keep_query': qs_keep.urlencode(),
        'issue_statuses': MirrorIssue._meta.get_field('status').choices or [
            ('open', 'Open'), ('assigned', 'Assigned'),
            ('in_progress', 'In progress'), ('resolved', 'Resolved'),
        ],
    })
