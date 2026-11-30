from django.contrib.auth import get_user_model
from django.db.models import Q
from django.db import transaction
from django.http import Http404, JsonResponse
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404
from django.views.generic import ListView, CreateView, UpdateView, DetailView
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_POST
from accounts.mixins import RoleRequiredMixin, ModalFormMixin, ModalDetailMixin, is_modal_request, modal_redirect
from issues.models import Issue
from notifications import services as notify_service


# ---------------------------------------------------------------- #
# Role scoping: Admin sees every lab; Lab In-Charge only their own lab.
# ---------------------------------------------------------------- #
UNRESOLVED = 'unresolved'
# Manage Issues "Report type" filter (values handled in IssuesView.get_queryset).
REPORT_TYPE_CHOICES = (('pc', 'PC Issue'), ('equipment', 'Equipment'), ('general', 'General'))


def _general_report_q():
    """"General": the General issue kind (Part 1), plus older records that name
    neither a PC nor equipment."""
    return Q(issue_kind='general') | Q(asset__isnull=True, pc__isnull=True, reported_equipment_name='')


def scope_issues(qs, user):
    """Limit an Issue queryset to what this staff user may manage."""
    if user.role == 'admin':
        return qs
    if user.role == 'incharge':
        # Their own lab, plus any issue assigned to them (even from another lab).
        lab_id = getattr(user, 'assigned_lab_id', None)
        cond = Q(assigned_technician=user)
        if lab_id:
            cond |= Q(lab_id=lab_id)
        return qs.filter(cond)
    return qs.none()


def get_managed_issue_or_404(request, pk):
    """Issue the staff user is allowed to manage, else 403/404."""
    if not request.user.is_authenticated or request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied
    return get_object_or_404(scope_issues(Issue.objects.select_related('lab', 'pc', 'reported_by', 'assigned_technician'), request.user), pk=pk)


def default_technician_for(lab):
    """Lab In-Charge of the lab (first by id), used to auto-assign new reports."""
    User = get_user_model()
    return User.objects.filter(is_active=True, role='incharge', assigned_lab_id=lab.pk).order_by('pk').first()


def _submitted_payload(issue):
    """Data for the 'Issue report submitted' SweetAlert (instructor)."""
    where = issue.lab.name + (' \u00b7 ' + issue.pc.pc_id if issue.pc else '')
    tech = issue.assigned_technician
    if issue.is_pending:
        sent_to = 'Pending confirmation. The Admin and the Lab In-Charge will review it'
    else:
        sent_to = ('Assigned to %s. The Admin and the Lab In-Charge are notified' % tech.display_name
                   if tech else 'Report sent. The lab staff will review and assign it')
    from django.urls import reverse
    return {
        'id': issue.pk, 'title': issue.title, 'where': where, 'sent_to': sent_to,
        # My issue reports with this report open in the same modal "View" uses
        # (?open=<pk>, see accounts/templatetags/modal_extras.py), not the full page.
        'view_url': f"{reverse('my_issues')}?open={issue.pk}",
    }



def _mark_linked_asset_has_issue(issue):
    """Synchronize a newly reported/reopened asset issue without clobbering
    inspection, maintenance, disposal, or retirement state."""
    if issue.asset_id and issue.is_active:
        from labs.models import InventoryItem
        InventoryItem.objects.filter(pk=issue.asset_id, status='in_service').update(status='has_issue')


def _refresh_linked_asset_after_resolution(issue):
    """Restore an asset after its final issue is resolved, only if safe.

    Never override a physical/maintenance lifecycle state or an inspection
    requirement. The Inventory list and detail page both read this status.
    """
    if not issue.asset_id or issue.status != 'resolved':
        return
    _restore_asset_if_clear(issue.asset_id)


def _restore_asset_if_clear(asset_id):
    """Has issue -> In service for one item, only once nothing applies any
    more: no unresolved linked issue, no open maintenance, condition not
    Damaged and no inspection pending. Anything else is left as it is."""
    from labs.models import InventoryItem
    from django.db import transaction
    with transaction.atomic():
        item = InventoryItem.objects.select_for_update().filter(pk=asset_id).first()
        if item is None or item.status != 'has_issue':
            return
        if item.condition == 'damaged' or item.needs_inspection:
            return
        if item.linked_issues.active().exists():
            return
        if item.maintenance_logs.filter(completed=False).exists():
            return
        InventoryItem.objects.filter(pk=item.pk, status='has_issue').update(status='in_service')


# Manage issues page: the five toolbar filters in display order, and the
# allowed page sizes. Any other querystring parameter (e.g. an old ?q=,
# ?reporter_role= or date link) is ignored, so nothing invisible filters
# the table.
ISSUE_FILTERS = ('reporter', 'status', 'priority', 'issue_type', 'lab', 'report_type', 'equipment_type')
ISSUE_PAGE_SIZES = (10, 25, 50)
ISSUE_DEFAULT_PAGE_SIZE = 10

# Summary cards: (status filter value, label, icon symbol, colour tone).
ISSUE_STATUS_CARDS = (
    ('open', 'Open', 'icon-bell', 'open'),
    ('assigned', 'Assigned', 'icon-users', 'assigned'),
    ('in_progress', 'In Progress', 'icon-clock', 'progress'),
    ('resolved', 'Resolved', 'icon-check', 'resolved'),
)


class IssuesView(RoleRequiredMixin, ListView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'issues/issues.html'
    context_object_name = 'issues'

    def _scoped(self):
        """Every issue this user may see (Admin: all; In-Charge: own lab +
        issues assigned to them). Cards, dropdowns and the table all start here."""
        return scope_issues(Issue.objects.all(), self.request.user)

    def _authorized_labs(self):
        from labs.models import Lab
        user = self.request.user
        if user.role == 'admin':
            return Lab.objects.order_by('name')
        # In-Charge: their own lab, plus the lab of any issue assigned to them.
        return Lab.objects.filter(
            Q(pk=user.assigned_lab_id) | Q(pk__in=self._scoped().values('lab'))
        ).distinct().order_by('name')

    def _reporters(self):
        return get_user_model().objects.filter(
            pk__in=self._scoped().exclude(reported_by=None).values('reported_by')
        ).order_by('first_name', 'last_name', 'email')

    @staticmethod
    def _equipment_choices():
        from labs.models import InventoryItem
        return InventoryItem._meta.get_field('asset_type').choices

    def _filters(self):
        """The five filters, each checked against what this user may see.
        Unknown or out-of-scope values are dropped instead of erroring."""
        if not hasattr(self, '_filter_cache'):
            get = self.request.GET

            def pick(name, allowed):
                value = (get.get(name) or '').strip()
                return value if value in allowed else ''

            self._filter_cache = {
                'reporter': pick('reporter', {str(pk) for pk in self._reporters().values_list('pk', flat=True)}),
                # 'unresolved' = not Resolved (Open, Assigned, In Progress): the
                # In-Charge dashboard's Open Issues card links here with it.
                'status': pick('status', {**dict(Issue.STATUS), UNRESOLVED: ''}),
                'priority': pick('priority', dict(Issue.PRIORITY)),
                'issue_type': pick('issue_type', dict(Issue.TYPE)),
                'report_type': pick('report_type', {'pc', 'equipment', 'general'}),
                'equipment_type': pick('equipment_type', dict(self._equipment_choices())),
                'lab': pick('lab', {str(pk) for pk in self._authorized_labs().values_list('pk', flat=True)}),
                # Active (default) or Archived: a view switch, not one of the five filters.
                'view': pick('view', {'archived'}),
            }
        return self._filter_cache

    def _in_view(self, qs):
        """Active list hides archived issues; ?view=archived shows only those."""
        return qs.filter(archived_at__isnull=self._filters()['view'] != 'archived')

    def get_paginate_by(self, queryset):
        try:
            per_page = int(self.request.GET.get('per_page', ISSUE_DEFAULT_PAGE_SIZE))
        except (TypeError, ValueError):
            per_page = ISSUE_DEFAULT_PAGE_SIZE
        return per_page if per_page in ISSUE_PAGE_SIZES else ISSUE_DEFAULT_PAGE_SIZE

    def get_queryset(self):
        f = self._filters()
        qs = self._in_view(scope_issues(
            Issue.objects.select_related('pc', 'lab', 'reported_by', 'assigned_technician', 'archived_by'),
            self.request.user))
        if f['reporter']:
            qs = qs.filter(reported_by_id=f['reporter'])
        if f['lab']:
            qs = qs.filter(lab_id=f['lab'])
        if f['status'] not in Issue.REVIEW_STATUSES:
            # Pending confirmation / Rejected reports are not official issues:
            # only the Status filter (or the Pending tab) lists them.
            qs = qs.official()
        if f['status'] == UNRESOLVED:
            qs = qs.filter(status__in=Issue.ACTIVE_STATUSES)
        for field in ('status', 'priority', 'issue_type'):
            if f[field] and f[field] != UNRESOLVED:
                qs = qs.filter(**{field: f[field]})
        general = _general_report_q()
        if f['report_type'] == 'equipment':
            qs = qs.exclude(general).filter(Q(asset__isnull=False) | ~Q(reported_equipment_name=''))
        elif f['report_type'] == 'pc':
            qs = qs.exclude(general).filter(asset__isnull=True, reported_equipment_name='', pc__isnull=False)
        elif f['report_type'] == 'general':
            qs = qs.filter(general)
        if f['equipment_type']:
            qs = qs.filter(asset__asset_type=f['equipment_type'])
        return qs.order_by('-created_at', '-pk')  # newest first; pk breaks ties

    def paginate_queryset(self, queryset, page_size):
        # get_page(): a bad or out-of-range ?page= shows the nearest page instead of a 404.
        paginator = self.get_paginator(queryset, page_size)
        page = paginator.get_page(self.request.GET.get('page'))
        return paginator, page, page.object_list, page.has_other_pages()

    @staticmethod
    def _url(params):
        from urllib.parse import urlencode
        from django.urls import reverse
        query = urlencode([(k, v) for k, v in params.items() if v])
        return reverse('issues') + (f'?{query}' if query else '')

    def get_context_data(self, **kwargs):
        from django.db.models import Count
        from compulab.timeutils import local_day_bounds
        ctx = super().get_context_data(**kwargs)
        f = self._filters()
        per_page = self.get_paginate_by(None)
        keep_size = {'per_page': per_page if per_page != ISSUE_DEFAULT_PAGE_SIZE else ''}

        # --- summary cards: whole authorized scope in the current view
        # (Active or Archived), never the table filters ---
        counts = self._in_view(self._scoped().official()).aggregate(
            total=Count('pk'),
            **{key: Count('pk', filter=Q(status=key)) for key, *_ in ISSUE_STATUS_CARDS},
        )
        others = {k: v for k, v in f.items() if k != 'status'}
        cards = [{
            'label': 'Total Issues', 'count': counts['total'], 'icon': 'icon-wrench', 'tone': 'total',
            'url': self._url({**others, **keep_size}), 'active': not f['status'],
        }]
        for key, label, icon, tone in ISSUE_STATUS_CARDS:
            cards.append({
                'label': label, 'count': counts[key], 'icon': icon, 'tone': tone,
                # share of all authorized issues, whole number; 0 when there are none
                'pct': round(counts[key] / counts['total'] * 100) if counts['total'] else 0,
                'url': self._url({**others, 'status': key, **keep_size}), 'active': f['status'] == key,
            })
        ctx['summary_cards'] = cards
        ctx['summary'] = counts

        # --- toolbar ---
        ctx['filters'] = f
        ctx['has_filters'] = any(v for k, v in f.items() if k != 'view')
        ctx['is_archived_view'] = f['view'] == 'archived'
        official = ~Q(status__in=Issue.REVIEW_STATUSES)
        view_counts = self._scoped().aggregate(
            active=Count('pk', filter=Q(archived_at__isnull=True) & official),
            archived=Count('pk', filter=Q(archived_at__isnull=False) & official),
            pending=Count('pk', filter=Q(status='pending')),
        )
        five = {k: v for k, v in f.items() if k != 'view'}  # switching view keeps the filters
        reviewing = f['status'] == 'pending'
        ctx['view_tabs'] = [
            {'label': 'Active', 'count': view_counts['active'], 'active': f['view'] != 'archived' and not reviewing,
             'url': self._url({**{k: v for k, v in five.items() if k != 'status' or v != 'pending'}, **keep_size})},
            {'label': 'Pending confirmation', 'count': view_counts['pending'], 'active': reviewing,
             'url': self._url({**five, 'status': 'pending', **keep_size}), 'badge': True},
            {'label': 'Archived', 'count': view_counts['archived'], 'active': f['view'] == 'archived',
             'url': self._url({**five, 'view': 'archived', **keep_size})},
        ]
        ctx['pending_reports_count'] = view_counts['pending']
        ctx['can_delete'] = self.request.user.role == 'admin'
        from urllib.parse import urlencode
        ctx['export_query'] = urlencode([(k, v) for k, v in f.items() if v])
        ctx['reporters'] = self._reporters()
        ctx['status_choices'] = [(UNRESOLVED, 'Unresolved')] + list(Issue.STATUS)
        ctx['priority_choices'] = Issue.PRIORITY
        ctx['type_choices'] = Issue.TYPE
        ctx['report_type_choices'] = REPORT_TYPE_CHOICES
        from labs.models import InventoryItem, EquipmentIssue
        from labs.inventory import scope_to_incharge_lab
        ctx['equipment_type_choices'] = InventoryItem._meta.get_field('asset_type').choices
        # Older legacy equipment-only records still exist. Keep them accessible
        # as read-only history on THIS page, never as a second management tab.
        legacy = scope_to_incharge_lab(
            EquipmentIssue.objects.select_related('equipment', 'equipment__lab', 'reporter'),
            self.request.user, 'equipment__lab_id',
        )
        if f['lab']:
            legacy = legacy.filter(equipment__lab_id=f['lab'])
        if f['equipment_type']:
            legacy = legacy.filter(equipment__asset_type=f['equipment_type'])
        if f['report_type'] in ('pc', 'general'):
            legacy = legacy.none()
        ctx['legacy_equipment_reports'] = legacy.order_by('-date_reported')
        ctx['labs'] = self._authorized_labs()
        ctx['clear_url'] = self._url({'view': f['view'], **keep_size})  # resets the five filters; keeps view + page size

        # --- pagination ---
        page = ctx['page_obj']
        ctx['per_page'] = per_page
        ctx['page_sizes'] = ISSUE_PAGE_SIZES
        ctx['page_range'] = list(page.paginator.get_elided_page_range(page.number, on_each_side=1, on_ends=1))
        ctx['ellipsis'] = page.paginator.ELLIPSIS
        base = self._url({**f, **keep_size})
        ctx['page_url_prefix'] = base + ('&' if '?' in base else '?') + 'page='

        # kept for existing callers/tests
        ctx['open_count'] = counts['open']
        ctx['in_progress_count'] = counts['in_progress']
        day_start, day_end = local_day_bounds(timezone.localdate())
        ctx['resolved_today'] = self._scoped().filter(
            status='resolved', resolved_at__gte=day_start, resolved_at__lt=day_end,
        ).count()
        return ctx


# view one issue in detail
class IssueDetailView(RoleRequiredMixin, ModalDetailMixin, DetailView):
    allowed_roles = ['admin', 'incharge']
    model = Issue
    template_name = 'issues/issue_detail.html'
    context_object_name = 'issue'

    def get_queryset(self):
        return scope_issues(Issue.objects.all(), self.request.user)

    def get_context_data(self, **kwargs):
        from issues.assignment import assignee_label, eligible_assignees, is_eligible_assignee
        ctx = super().get_context_data(**kwargs)
        issue = self.object
        # Assign dropdown: this lab's In-Charge(s) + active Instructors (never Admins).
        ctx['assignee_choices'] = [(u.pk, assignee_label(u, self.request.user))
                                   for u in eligible_assignees(issue.lab)]
        ctx['assignee_ineligible'] = bool(
            issue.assigned_technician_id and not is_eligible_assignee(issue.assigned_technician, issue.lab))
        ctx['can_delete'] = self.request.user.role == 'admin'  # permanent delete: Admin only
        # Inventory: the linked item and its maintenance for this report
        ctx['maintenance_logs'] = issue.maintenance_logs.select_related('assigned_technician').order_by('-pk')[:5]
        ctx['can_start_maintenance'] = bool(
            issue.asset_id and issue.is_active and issue.asset.is_active
            and issue.asset.status not in ('missing', 'for_disposal')
            and not issue.maintenance_logs.filter(completed=False).exists())
        from .review import can_register_equipment, can_review, similar_equipment
        ctx['can_review'] = can_review(self.request.user, issue)
        if issue.is_pending and ctx['can_review']:
            from labs.models import InventoryItem, Lab, PC
            items = list(InventoryItem.objects.filter(lab_id=issue.lab_id)
                         .exclude(status__in=InventoryItem.INACTIVE_STATUSES)
                         .select_related('assigned_pc').order_by('assigned_pc__pc_id', 'name'))
            # The report's PC's own equipment first.
            items.sort(key=lambda i: (0 if issue.pc_id and i.assigned_pc_id == issue.pc_id else 1,))
            ctx['review'] = {
                'labs': Lab.objects.order_by('name') if self.request.user.role == 'admin' else None,
                'pcs': PC.objects.filter(lab_id=issue.lab_id).order_by('pc_id'),
                'items': items,
                'similar': similar_equipment(issue) if issue.is_unregistered_equipment else [],
                'can_register': can_register_equipment(self.request.user),
                'kinds': Issue.KIND, 'priorities': Issue.PRIORITY, 'types': Issue.TYPE,
                'asset_types': InventoryItem._meta.get_field('asset_type').choices,
                'conditions': InventoryItem.CONDITION,
            }
        return ctx


# log a new issue
class IssueCreateView(RoleRequiredMixin, ModalFormMixin, CreateView):
    allowed_roles = ['admin', 'incharge', 'instructor']
    model = Issue
    fields = ['pc', 'lab', 'title', 'description', 'issue_type', 'priority', 'assigned_technician', 'status',
              'asset', 'blocks_pc_use']

    def get_initial(self):
        # ?asset=<item> (from an inventory item): link it, with its lab and workstation.
        initial = super().get_initial()
        asset_id = self.request.GET.get('asset', '')
        if asset_id.isdigit() and self.request.user.role in ('admin', 'incharge'):
            from labs.models import InventoryItem
            from labs.scope import scope_to_incharge_lab
            item = scope_to_incharge_lab(InventoryItem.objects.all(), self.request.user, 'lab_id').filter(
                pk=int(asset_id)).first()
            if item is not None:
                initial.update(asset=item.pk, lab=item.lab_id, pc=item.assigned_pc_id)
        return initial

    def get_form(self, form_class=None):
        from .instructor_report_form import style_issue_form
        from labs.scope import incharge_lab_id, lock_lab_field
        form = super().get_form(form_class)
        form = style_issue_form(form, self.request.user)
        status_field = form.fields.get('status')
        if status_field is not None:
            # Pending / Rejected come only from the report review.
            status_field.choices = [c for c in status_field.choices if c[0] not in Issue.REVIEW_STATUSES]
        if 'blocks_pc_use' in form.fields and self.request.user.role != 'instructor':
            from .forms import blocks_field
            form.fields['blocks_pc_use'] = blocks_field()
        if 'asset' in form.fields and self.request.user.role != 'instructor':
            # Staff: optional link to an inventory item (active, in the user's labs);
            # clean() below checks it is in the chosen laboratory.
            from labs.forms import LabTaggedSelect
            from labs.models import InventoryItem
            from labs.scope import scope_to_incharge_lab
            asset = form.fields['asset']
            asset.required = False
            asset.label = 'Equipment (optional)'
            asset.queryset = scope_to_incharge_lab(
                InventoryItem.objects.exclude(status__in=InventoryItem.INACTIVE_STATUSES), self.request.user, 'lab_id',
            ).select_related('lab', 'assigned_pc').order_by('lab__name', 'name')
            asset.label_from_instance = lambda i: f'{i}' + (f' · {i.assigned_pc.pc_id}' if i.assigned_pc else '')
            asset.empty_label = 'Not linked to an inventory item'
            asset.widget = LabTaggedSelect(choices=asset.choices, attrs={'class': 'form-control'})
        own = incharge_lab_id(self.request.user)
        if own:
            # Lab In-Charge logs issues for their own lab only: lab locked,
            # PCs and "Assigned to" limited to that lab (+ Instructors).
            lock_lab_field(form, self.request.user)
            if 'pc' in form.fields:
                form.fields['pc'].queryset = form.fields['pc'].queryset.filter(lab_id=own)
                form.fields['pc'].widget.choices = form.fields['pc'].choices
            tech = form.fields.get('assigned_technician')
            if tech is not None:
                tech.queryset = tech.queryset.filter(Q(role='instructor') | Q(role='incharge', assigned_lab_id=own))
                tech.widget.choices = tech.choices
        return form

    template_name = 'issues/issue_form.html'
    success_url = reverse_lazy('issues')

    def get_success_url(self):
        if self.request.user.role == 'instructor':
            from django.urls import reverse
            # Stay on the Report-an-issue page; ?submitted=<id> shows the SweetAlert there.
            url = reverse('issue_create')
            if getattr(self, 'object', None) is not None and self.object.pk:
                url = f'{url}?submitted={self.object.pk}'
            return url
        return super().get_success_url()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        from labs.linked_actions import linked_return_url
        ctx['return_to'] = linked_return_url(self.request)
        if ctx['return_to']:
            # Show which item this report is for (preselected from the row).
            form = ctx.get('form')
            asset_id = form['asset'].value() if form is not None and 'asset' in form.fields else None
            if str(asset_id or '').isdigit():
                from labs.models import InventoryItem
                ctx['target_equipment'] = (InventoryItem.objects.select_related('lab', 'assigned_pc')
                                           .filter(pk=asset_id).first())
        sub = self.request.GET.get('submitted', '')
        if self.request.user.role == 'instructor' and sub.isdigit() and not ctx.get('is_modal'):
            issue = Issue.objects.select_related('lab', 'pc', 'assigned_technician').filter(
                pk=int(sub), reported_by=self.request.user).first()
            if issue:
                ctx['submitted_payload'] = _submitted_payload(issue)
        return ctx

    def get_form_class(self):
        if self.request.user.role == 'instructor':
            from .instructor_report_form import InstructorIssueReportForm
            return InstructorIssueReportForm
        return super().get_form_class()

    def form_valid(self, form):
        form.instance.reported_by = self.request.user
        if self.request.user.role != 'instructor':
            # Phase 4: an issue on a PC must say whether it blocks that PC.
            from .forms import BLOCKS_REQUIRED, blocks_chosen
            if form.cleaned_data.get('pc') is None:
                form.instance.blocks_pc_use = False
            elif not blocks_chosen(form):
                form.add_error('blocks_pc_use', BLOCKS_REQUIRED)
                return self.form_invalid(form)
        # Admin / In-Charge pick the status when logging; an instructor's report
        # always starts Open (staff move it forward).
        status = 'open'
        if self.request.user.role in ('admin', 'incharge'):
            status = form.cleaned_data.get('status') or 'open'
        form.instance.status = status
        if status == 'resolved':
            form.instance.resolved_at = timezone.now()
        if self.request.user.role == 'instructor':
            # An Instructor's report waits for Admin / the lab's In-Charge to
            # confirm it (Pending confirmation): nothing changes in Inventory,
            # PC Power Status or PC blocking until then. Nobody is assigned and
            # a tampered "assigned_technician" / status is ignored.
            form.instance.assigned_technician = None
            form.instance.status = 'pending'
            form.instance.resolved_at = None
            form.instance.blocks_pc_use = False
        else:
            # Admin / In-Charge logging an issue still pick who handles it
            # (unchanged staff rule). Status stays as chosen above.
            from .instructor_report_form import can_handle
            chosen = form.cleaned_data.get('assigned_technician')
            if chosen is None:
                form.add_error('assigned_technician', 'Choose who will handle this report.')
                return self.form_invalid(form)
            if not can_handle(chosen, form.instance.lab):
                form.add_error('assigned_technician', "Choose this lab's In-Charge or an Instructor.")
                return self.form_invalid(form)
            form.instance.assigned_technician = chosen
            # Logged by Admin / In-Charge: official straight away (auto-confirmed).
            form.instance.confirmed_by = self.request.user
            form.instance.confirmed_at = timezone.now()
            form.instance.issue_kind = ('equipment' if form.cleaned_data.get('asset') or form.cleaned_data.get('pc')
                                        else 'general')
            asset = form.cleaned_data.get('asset')
            if asset is not None and asset.lab_id != form.instance.lab_id:
                form.add_error('asset', 'That equipment is in another laboratory.')
                return self.form_invalid(form)
            from .forms import equipment_pc_error
            equipment_error = equipment_pc_error(form.cleaned_data.get('pc'), asset)
            if equipment_error:
                form.add_error('asset', equipment_error)
                return self.form_invalid(form)
        with transaction.atomic():
            # One reporter's submissions are serialized, so a double click /
            # resubmit can't create the same report twice.
            get_user_model().objects.select_for_update().filter(pk=self.request.user.pk).exists()
            duplicate = _recent_duplicate_report(self.request.user, form)
            if duplicate is not None:
                return self._duplicate_response(duplicate)
            response = super().form_valid(form)
            if self.object.is_active:
                # Official issue: only the selected equipment is marked Has
                # issue (a workstation-level report marks no equipment);
                # maintenance, missing and disposal/retirement states are kept.
                _mark_linked_asset_has_issue(self.object)
                # A blocking issue on a PC shows that PC as Has issue (Phase 4).
                from labs.pc_condition import flag_pc_for_issue
                flag_pc_for_issue(self.object, self.request.user)
        # Notify only after the report is committed — once per report.
        if self.object.is_pending:
            notify_service.notify_issue_pending(self.object)
        else:
            notify_service.notify_issue_reported(self.object)
        if self.request.user.role == 'instructor':
            if isinstance(response, JsonResponse):
                # Submitted from the modal: close it and show the SweetAlert on
                # the page the instructor is already on (no redirect elsewhere).
                response = JsonResponse({'success': True, 'swal': _submitted_payload(self.object)})
        else:
            messages.success(self.request, 'Issue logged.')
            # Started from PC Power Status -> Linked equipment: back to that PC.
            from labs.linked_actions import linked_success
            response = linked_success(self.request, response)
        return response


    def _duplicate_response(self, existing):
        """A repeat of a report just made: show the existing one, create and
        notify nothing."""
        self.object = existing
        if self.request.user.role == 'instructor':
            if is_modal_request(self.request):
                return JsonResponse({'success': True, 'swal': _submitted_payload(existing)})
            return redirect(f"{reverse_lazy('issue_create')}?submitted={existing.pk}")
        messages.info(self.request, f'This issue was already logged (issue #{existing.pk}); no duplicate was created.')
        from labs.linked_actions import linked_success
        if is_modal_request(self.request):
            return linked_success(self.request, JsonResponse({'success': True}))
        return linked_success(self.request, redirect(self.get_success_url()))


def _recent_duplicate_report(user, form):
    """The same person's identical, still-unresolved report (same lab, PC,
    equipment, title and description) submitted within
    ISSUE_DUPLICATE_WINDOW_SECONDS — i.e. a repeated submission, not a new
    problem. None if there is none."""
    from datetime import timedelta
    from django.conf import settings
    data = form.cleaned_data
    window = getattr(settings, 'ISSUE_DUPLICATE_WINDOW_SECONDS', 120)
    # A repeat of a report still waiting for review counts too (no second pending copy).
    return (Issue.objects.filter(status__in=('pending',) + Issue.ACTIVE_STATUSES)
            .filter(reported_by=user, lab=data.get('lab'), pc=data.get('pc'), asset=form.instance.asset,
                    title__iexact=(data.get('title') or '').strip(),
                    description=(data.get('description') or '').strip(),
                    created_at__gte=timezone.now() - timedelta(seconds=window))
            .order_by('-pk').first())


class IssueUpdateView(RoleRequiredMixin, ModalFormMixin, UpdateView):
    allowed_roles = ['admin', 'incharge']
    model = Issue
    template_name = 'issues/issue_form.html'
    success_url = reverse_lazy('issues')

    def get_form_class(self):
        from issues.forms import IssueUpdateForm
        return IssueUpdateForm

    def get_queryset(self):
        return scope_issues(Issue.objects.all(), self.request.user)

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and getattr(request.user, 'role', None) in ('admin', 'incharge'):
            issue = scope_issues(Issue.objects.all(), request.user).filter(pk=kwargs.get('pk')).first()
            if issue is not None and not _official_or_refuse(request, issue):
                return modal_redirect(request, 'issue_detail', pk=issue.pk)
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        # form.instance is already mutated by validation, so read the stored status.
        old_status, old_asset_id = Issue.objects.filter(pk=form.instance.pk).values_list(
            'status', 'asset_id').first()
        new_status = form.instance.status
        if new_status == 'resolved' and not form.instance.resolved_at:
            form.instance.resolved_at = timezone.now()
        if old_status == 'resolved' and new_status != 'resolved':
            # Reopened: no longer resolved (so "resolved today" and reports
            # don't count it); resolution_notes stay as history.
            form.instance.resolved_at = None
        messages.success(self.request, 'Issue updated.' if form.has_changed() else 'No changes to save.')
        response = super().form_valid(form)
        if old_asset_id and old_asset_id != self.object.asset_id:
            # The report moved to other equipment: the previous item is only
            # restored if nothing else still applies to it.
            _restore_asset_if_clear(old_asset_id)
        if new_status != 'resolved':
            _mark_linked_asset_has_issue(self.object)
        else:
            _refresh_linked_asset_after_resolution(self.object)
            from labs.pc_condition import clear_pc_issue_when_resolved
            clear_pc_issue_when_resolved(self.object, self.request.user)
        from labs.pc_condition import flag_pc_for_issue
        flag_pc_for_issue(self.object, self.request.user)
        if new_status != old_status:
            if new_status == 'resolved':
                notify_service.notify_issue_resolved(self.object, actor=self.request.user)
            else:
                notify_service.notify_issue_status_changed(self.object, actor=self.request.user)
        return response


# equipment monitor view
class EquipmentView(RoleRequiredMixin, ListView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'issues/equipment.html'
    context_object_name = 'issues'

    def get_queryset(self):
        return scope_issues(Issue.objects.filter(
            status__in=Issue.ACTIVE_STATUSES
        ), self.request.user).select_related('pc', 'lab').order_by('priority')


# assign an issue to a technician (admin or incharge staff member)
def _official_or_refuse(request, issue):
    """Assign / Update / Resolve act on official issues only: a report still
    waiting for review (or rejected) is refused on the server."""
    if issue.is_official:
        return True
    if issue.is_pending:
        messages.error(request, 'Confirm or reject this report first.')
    else:
        messages.error(request, 'This report was rejected; it is not an official issue.')
    return False


def issue_assign(request, pk):
    issue = get_managed_issue_or_404(request, pk)
    if request.method == 'POST' and _official_or_refuse(request, issue):
        from issues.assignment import is_eligible_assignee
        User = get_user_model()
        technician_id = request.POST.get('assigned_technician', '')
        technician = User.objects.filter(pk=technician_id).first() if str(technician_id).isdigit() else None
        if technician and is_eligible_assignee(technician, issue.lab):
            issue.assigned_technician = technician
            issue.status = 'assigned'
            issue.save(update_fields=['assigned_technician', 'status'])
            notify_service.notify_issue_assigned(issue, actor=request.user)
            messages.success(request, f'Issue assigned to {technician.display_name}.')
        else:
            messages.error(request, "Choose this lab's In-Charge or an Instructor.")
    return modal_redirect(request, 'issue_detail', pk=issue.pk)


def _resolve_issue(request, issue):
    """Resolve an issue and verify its linked Inventory asset in one transaction.

    A physical condition is NEVER guessed from issue status. A linked equipment
    issue needs affirmative working verification and a Good/Fair condition;
    otherwise the issue remains open and the existing equipment/PC state stays.
    """
    resolution_notes = request.POST.get('resolution_notes', '').strip()
    if not resolution_notes:
        messages.error(request, 'Add resolution notes to mark this issue as resolved.')
        return False

    with transaction.atomic():
        issue = Issue.objects.select_for_update().get(pk=issue.pk)
        if issue.status == 'resolved':
            messages.info(request, 'This issue is already resolved.')
            return False

        condition = None
        if issue.asset_id:
            # The PC Condition service takes the PC lock before Inventory items.
            # Keep the same order to avoid a lock-order inversion.
            if issue.pc_id:
                from labs.models import PC
                PC.objects.select_for_update().get(pk=issue.pc_id)
            from labs.models import InventoryItem
            asset = InventoryItem.objects.select_for_update().get(pk=issue.asset_id)
            working = request.POST.get('equipment_working', '').strip()
            condition = request.POST.get('verified_equipment_condition', '').strip()
            if working not in ('yes', 'no'):
                messages.error(request, 'Confirm whether the equipment is working properly.')
                return False
            if working == 'no':
                messages.error(request, 'Equipment still needs repair. The issue remains open; do not mark it resolved yet.')
                return False
            if condition not in ('good', 'fair'):
                messages.error(request, 'Select Good or Fair after verifying that the equipment works. Damaged equipment cannot be returned to service.')
                return False
            if asset.status in ('retired', 'disposed', 'missing', 'for_disposal'):
                messages.error(request, 'This asset is not eligible for return to service. Review its inventory lifecycle first.')
                return False

        issue.resolution_notes = resolution_notes
        issue.status = 'resolved'
        issue.resolved_at = timezone.now()
        issue.save(update_fields=['resolution_notes', 'status', 'resolved_at'])
        if condition is not None:
            # Only the specifically linked equipment receives a new verified
            # physical condition; last_checked remains inspection-owned.
            InventoryItem.objects.filter(pk=asset.pk).update(condition=condition)
        _refresh_linked_asset_after_resolution(issue)
        from labs.pc_condition import clear_pc_issue_when_resolved
        clear_pc_issue_when_resolved(issue, request.user)
    # Notify only after the transaction has committed successfully.
    notify_service.notify_issue_resolved(issue, actor=request.user)
    if request.user.role == 'instructor':
        notify_service.notify_issue_resolved_to_staff(issue, actor=request.user)

    messages.success(request, 'Issue resolved. Verified equipment condition and linked PC/Inventory status refreshed.')
    return True


# mark an issue resolved, with resolution notes
def issue_resolve(request, pk):
    issue = get_managed_issue_or_404(request, pk)
    if request.method == 'POST' and _official_or_refuse(request, issue):
        _resolve_issue(request, issue)
    return modal_redirect(request, 'issue_detail', pk=issue.pk)


# ---------------------------------------------------------------- #
# Report review (Pending confirmation -> Open / Rejected), Block / Unblock.
# Admin, or the In-Charge of the report's lab only (issues.review.can_review),
# checked on the server; every decision is idempotent and logged.
# ---------------------------------------------------------------- #
def _reviewable_issue_or_404(request, pk):
    from .review import can_review
    if not request.user.is_authenticated or request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied
    issue = get_object_or_404(Issue.objects.select_related('lab', 'pc', 'asset'), pk=pk)
    if not can_review(request.user, issue):
        raise Http404  # another lab's report: same answer as a missing one
    return issue


def _post_choice(request, model, name, **filters):
    value = (request.POST.get(name) or '').strip()
    if not value.isdigit():
        return None
    return model.objects.filter(pk=int(value), **filters).first()


def _register_errors(form):
    parts = []
    for field, errors in form.errors.items():
        label = form.fields[field].label if field in form.fields else 'Equipment'
        parts.append(f"{label}: {' '.join(errors)}")
    return '; '.join(parts)


def issue_confirm(request, pk):
    from labs.forms import InventoryItemForm
    from labs.models import PC, Lab, InventoryItem
    from .review import ReviewError, confirm_report
    issue = _reviewable_issue_or_404(request, pk)
    if request.method != 'POST':
        return modal_redirect(request, 'issue_detail', pk=issue.pk)
    post = request.POST
    lab = _post_choice(request, Lab, 'lab') if request.user.role == 'admin' else None
    target_lab = lab or issue.lab
    kind = post.get('issue_kind') if post.get('issue_kind') in dict(Issue.KIND) else None
    pc = _post_choice(request, PC, 'pc', lab=target_lab)
    asset = _post_choice(request, InventoryItem, 'asset', lab=target_lab)
    action = post.get('equipment_action', '')
    register_form = None
    if action == 'register':
        data = post.copy()
        data['reg-lab'] = str(target_lab.pk)
        # Registered on the PC chosen in the review, else the report's own PC.
        reg_pc = pc or (issue.pc if issue.pc_id and issue.pc.lab_id == target_lab.pk else None)
        data['reg-assigned_pc'] = str(reg_pc.pk) if reg_pc else ''
        if not data.get('reg-quantity'):
            data['reg-quantity'] = '1'
        register_form = InventoryItemForm(data, prefix='reg')
        if not register_form.is_valid():
            messages.error(request, f'New equipment not registered. {_register_errors(register_form)}')
            return modal_redirect(request, 'issue_detail', pk=issue.pk)
        twin = register_form.same_name_in_lab()
        if twin is not None and post.get('confirm_duplicate') != 'yes':
            messages.warning(request, f'{target_lab.name} already has "{twin}". Link that item instead, or tick '
                                      '"Register anyway" if this is really a different piece of equipment.')
            return modal_redirect(request, 'issue_detail', pk=issue.pk)
    try:
        confirm_report(
            issue.pk, request.user, lab=lab, pc=pc, kind=kind,
            priority=post.get('priority') if post.get('priority') in dict(Issue.PRIORITY) else None,
            issue_type=post.get('issue_type') if post.get('issue_type') in dict(Issue.TYPE) else None,
            asset=asset, equipment_action=action, register_form=register_form,
            block_pc=post.get('block_pc') == 'yes')
    except ReviewError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, 'Report confirmed. It is now an official issue.')
    return modal_redirect(request, 'issue_detail', pk=issue.pk)


def issue_reject(request, pk):
    from .review import ReviewError, reject_report
    issue = _reviewable_issue_or_404(request, pk)
    if request.method == 'POST':
        try:
            reject_report(issue.pk, request.user, request.POST.get('rejection_reason', ''))
        except ReviewError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, 'Report rejected. The reporter can see your reason.')
    return modal_redirect(request, 'issue_detail', pk=issue.pk)


def issue_block_toggle(request, pk):
    """POST action=block|unblock: whether this official issue blocks its PC."""
    from .review import ReviewError, block_pc, unblock_pc
    issue = _reviewable_issue_or_404(request, pk)
    if request.method == 'POST':
        try:
            if request.POST.get('action') == 'block':
                _issue, changed = block_pc(issue.pk, request.user)
                if changed:
                    messages.success(request, f'{issue.pc.pc_id} is now blocked from use.')
            else:
                _issue, changed = unblock_pc(issue.pk, request.user)
                if changed:
                    messages.success(request, f'{issue.pc.pc_id} is no longer blocked by this issue.')
            if not changed:
                messages.info(request, 'Nothing to change.')
        except ReviewError as error:
            messages.error(request, str(error))
    return modal_redirect(request, 'issue_detail', pk=issue.pk)


# ---------------------------------------------------------------- #
# Archive / Restore (Admin + In-Charge in scope) and permanent Delete
# (Admin only) from Manage issues. Archived issues still count in
# Reporting & analytics and stay in the instructors' "My issue reports".
# ---------------------------------------------------------------- #
ONLY_RESOLVED = 'Only resolved issues can be archived.'


def _list_return_url(request):
    """Where to go after a list/modal action: the Manage issues page the
    user was on (filters, view and page kept), same-site only, without
    ?open= so a deleted issue's modal doesn't re-open."""
    from urllib.parse import urlencode, urlsplit, parse_qsl
    from django.urls import reverse
    from django.utils.http import url_has_allowed_host_and_scheme
    fallback = reverse('issues')
    nxt = (request.POST.get('next') or '').strip()
    if not nxt or not url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()},
                                                      require_https=request.is_secure()):
        return fallback
    parts = urlsplit(nxt)
    if parts.path != fallback:
        return fallback
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if k != 'open'])
    return fallback + (f'?{query}' if query else '')


def _back_to_list(request):
    url = _list_return_url(request)
    from accounts.mixins import is_modal_request
    if is_modal_request(request):
        # Close the modal and load the list page (not a reload: the URL may carry ?open=).
        return JsonResponse({'success': True, 'redirect': url, 'navigate': True})
    return redirect(url)


def _log_issue_action(user, issue_pk, title, action, verb):
    """One line in the existing Activity log (accounts.ActivityLog)."""
    from accounts.models import ActivityLog
    ActivityLog.objects.create(
        actor=user, action=action, target_identifier=f'Issue #{issue_pk}'[:150],
        details=f"Issue #{issue_pk} '{title}' {verb} by {user.display_name}",
    )


def _archive(issue, user):
    """Archive one resolved issue; False if it isn't resolved or already archived."""
    if issue.status != 'resolved' or issue.archived_at is not None:
        return False
    issue.archived_at = timezone.now()
    issue.archived_by = user
    issue.save(update_fields=['archived_at', 'archived_by'])  # syncs as an update (cloud_sync)
    _log_issue_action(user, issue.pk, issue.title, 'issue_archive', 'archived')
    return True


def _selected_ids(request):
    return [v for v in request.POST.getlist('selected_ids') if v.isdigit()]


@login_required
@require_POST
def issue_archive(request, pk):
    issue = get_managed_issue_or_404(request, pk)  # Admin: any; In-Charge: own scope (else 404)
    if issue.status != 'resolved':
        messages.error(request, ONLY_RESOLVED)
    elif _archive(issue, request.user):
        messages.success(request, f"'{issue.title}' archived.")
    else:
        messages.info(request, f"'{issue.title}' is already archived.")
    return _back_to_list(request)


@login_required
@require_POST
def issue_restore(request, pk):
    issue = get_managed_issue_or_404(request, pk)
    if issue.archived_at is not None:
        issue.archived_at = None
        issue.archived_by = None
        issue.save(update_fields=['archived_at', 'archived_by'])
        _log_issue_action(request.user, issue.pk, issue.title, 'issue_restore', 'restored')
        messages.success(request, f"'{issue.title}' restored.")
    return _back_to_list(request)


@login_required
@require_POST
def issues_bulk_archive(request):
    if request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied
    ids = _selected_ids(request)
    candidates = scope_issues(Issue.objects.filter(pk__in=ids), request.user)  # re-checked server-side
    archived = sum(1 for issue in candidates if _archive(issue, request.user))
    skipped = len(ids) - archived
    if archived or skipped:
        msg = f'{archived} archived' + (f', {skipped} skipped' if skipped else '') + '.'
        if skipped:
            msg += ' ' + ONLY_RESOLVED
        (messages.success if archived else messages.warning)(request, msg)
    return _back_to_list(request)


def _require_admin(request):
    if request.user.role != 'admin':
        raise PermissionDenied


def _hard_delete(issue, user):
    """Permanently delete the Issue row only (notifications keep their text;
    their link then shows "That item is no longer available")."""
    pk, title = issue.pk, issue.title
    from labs.models import PC
    from labs.pc_restrictions import refresh_pcs, release_restriction
    asset_id = issue.asset_id
    pc_ids = {issue.pc_id, issue.asset.assigned_pc_id if issue.asset_id else None} - {None}
    with transaction.atomic():
        # A PC restriction this issue owned must not outlive it (it would leave
        # the PC "Has issue" with no record behind it and nothing to clear it):
        # recompute it without this issue, like any other finished record.
        owned = list(PC.objects.select_for_update().select_related('lab').filter(condition_issue_id=pk))
        issue.delete()  # cloud_sync records the delete (post_delete)
        # Equipment first (it goes back In service only if no other open issue
        # or maintenance applies), then the PCs, which read the equipment.
        if asset_id:
            _restore_asset_if_clear(asset_id)
        for pc in owned:
            release_restriction(pc, user, f"its issue #{pk} '{title}' was deleted")
        refresh_pcs(pc_ids - {pc.pk for pc in owned}, user)
    _log_issue_action(user, pk, title, 'issue_delete', 'deleted')


@login_required
@require_POST
def issue_delete(request, pk):
    _require_admin(request)
    issue = get_object_or_404(Issue, pk=pk)
    title = issue.title
    _hard_delete(issue, request.user)
    messages.success(request, f"'{title}' deleted.")
    return _back_to_list(request)


@login_required
@require_POST
def issues_bulk_delete(request):
    _require_admin(request)
    issues = list(Issue.objects.filter(pk__in=_selected_ids(request)))
    for issue in issues:
        _hard_delete(issue, request.user)
    if issues:
        messages.success(request, f'{len(issues)} issue{"s" if len(issues) != 1 else ""} deleted.')
    return _back_to_list(request)


# ---------------------------------------------------------------- #
# Instructor: "My issue reports" (status, technician and resolution)
# ---------------------------------------------------------------- #
def _my_reports(user):
    """Reports this instructor filed (and hasn't hidden): what they may delete."""
    return Issue.objects.filter(reported_by=user, hidden_by_reporter=False)


def _my_issues(user):
    """What "My issue reports" shows: their own reports (not hidden) plus any
    issue assigned to them. One query, so no duplicates."""
    return Issue.objects.filter(Q(reported_by=user, hidden_by_reporter=False) | Q(assigned_technician=user))


class MyIssuesView(RoleRequiredMixin, ListView):
    allowed_roles = ['instructor']
    template_name = 'issues/my_issues.html'
    context_object_name = 'issues'

    def get_queryset(self):
        qs = _my_issues(self.request.user).select_related(
            'lab', 'pc', 'assigned_technician'
        ).order_by('-created_at', '-pk')
        status = self.request.GET.get('status', '')
        if status in dict(Issue.STATUS):
            qs = qs.filter(status=status)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        mine = _my_issues(self.request.user)  # same set the list shows
        counts = {code: mine.filter(status=code).count() for code, _ in Issue.STATUS}
        selected = self.request.GET.get('status', '')
        ctx['total_count'] = mine.count()
        ctx['status_counts'] = counts
        ctx['status_filters'] = [(code, label, counts[code]) for code, label in Issue.STATUS]
        ctx['selected_status'] = selected if selected in counts else ''
        ctx['has_own_reports'] = any(i.reported_by_id == self.request.user.pk for i in ctx['issues'])
        # Summary cards (same partial as Manage issues), from the counts above:
        # this instructor's reports + issues assigned to them, ignoring ?status=.
        from django.urls import reverse
        total = ctx['total_count']
        base_url = reverse('my_issues')
        cards = [{'label': 'Total reports', 'count': total, 'tone': 'total', 'url': base_url,
                  'active': not ctx['selected_status']}]
        for code, label, tone in (('open', 'Open', 'open'), ('assigned', 'Assigned', 'assigned'),
                                  ('in_progress', 'In progress', 'progress'), ('resolved', 'Resolved', 'resolved')):
            cards.append({
                'label': label, 'count': counts[code], 'tone': tone, 'url': f'{base_url}?status={code}',
                'pct': round(counts[code] / total * 100) if total else 0,
                'active': ctx['selected_status'] == code,
            })
        ctx['summary_cards'] = cards
        # Confirmation banner right after a report is submitted.
        submitted = self.request.GET.get('submitted', '')
        if submitted.isdigit():
            ctx['submitted_issue'] = _my_reports(self.request.user).select_related(
                'lab', 'pc', 'assigned_technician'
            ).filter(pk=int(submitted)).first()
        return ctx


class MyIssueDetailView(RoleRequiredMixin, ModalDetailMixin, DetailView):
    allowed_roles = ['instructor']
    model = Issue
    template_name = 'issues/my_issue_detail.html'
    context_object_name = 'issue'

    def get_queryset(self):
        return _my_issues(self.request.user).select_related('lab', 'pc', 'assigned_technician', 'reported_by')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        # Assigned to them: staff-like view with Update issue + Mark as resolved.
        # Only reported by them: the read-only view (and Delete) as before.
        ctx['is_assignee'] = self.object.assigned_technician_id == self.request.user.pk
        ctx['is_reporter'] = self.object.reported_by_id == self.request.user.pk
        return ctx


def _assigned_to_me_or_404(request, pk):
    """An issue currently assigned to this instructor (else 403/404). Reassigning
    it to someone else removes their update/resolve access at once."""
    _require_instructor(request)
    return get_object_or_404(Issue.objects.select_related('lab', 'pc', 'reported_by'),
                             pk=pk, assigned_technician=request.user)


class MyIssueUpdateView(IssueUpdateView):
    """The assigned instructor's limited "Update issue": status (Assigned / In
    progress), type and priority. Same save + notification path as the staff
    IssueUpdateView (it IS that view, with a smaller form and queryset)."""
    allowed_roles = ['instructor']
    success_url = reverse_lazy('my_issues')

    def get_form_class(self):
        from issues.forms import AssigneeIssueUpdateForm
        return AssigneeIssueUpdateForm

    def get_queryset(self):
        return Issue.objects.filter(assigned_technician=self.request.user)


@require_POST
def my_issue_resolve(request, pk):
    """The assigned instructor's "Mark as resolved" (same rules as staff)."""
    issue = _assigned_to_me_or_404(request, pk)
    _resolve_issue(request, issue)
    return modal_redirect(request, 'my_issue_detail', pk=issue.pk)


def _require_instructor(request):
    if not request.user.is_authenticated or request.user.role != 'instructor':
        raise PermissionDenied


@require_POST
def my_issue_delete(request, pk):
    """Hide a report from the instructor's own list. The record is kept."""
    _require_instructor(request)
    issue = get_object_or_404(_my_reports(request.user), pk=pk)
    issue.hidden_by_reporter = True
    issue.save(update_fields=['hidden_by_reporter'])
    messages.success(request, 'Report removed from your list.')
    return modal_redirect(request, 'my_issues')


@require_POST
def my_issues_bulk_delete(request):
    _require_instructor(request)
    ids = [v for v in request.POST.getlist('selected_ids') if v.isdigit()]
    count = _my_reports(request.user).filter(pk__in=ids).update(hidden_by_reporter=True)
    if count:
        messages.success(request, f'{count} report{"s" if count != 1 else ""} removed from your list.')
    return redirect('my_issues')


# ---------------------------------------------------------------- #
# Excel / PDF export: exactly the rows the list shows (all pages).
# The list views' own get_queryset() is reused, so scope and filters
# are never duplicated here.
# ---------------------------------------------------------------- #
def _export_format(request):
    return 'pdf' if (request.GET.get('format') or '').lower() == 'pdf' else 'xlsx'


def _staff_filter_summary(f, user=None):
    from labs.models import Lab
    parts = ['Archived issues' if f['view'] == 'archived' else 'Active issues']
    if getattr(user, 'role', None) == 'incharge':
        lab = user.assigned_lab
        parts.append(f"Laboratory: {lab.name if lab else 'none assigned'}")
    if f['reporter']:
        reporter = get_user_model().objects.filter(pk=f['reporter']).first()
        parts.append(f'Reporter: {reporter.display_name if reporter else f["reporter"]}')
    for key, label, choices in (('status', 'Status', Issue.STATUS), ('priority', 'Priority', Issue.PRIORITY),
                                ('issue_type', 'Type', Issue.TYPE)):
        if f[key]:
            parts.append(f'{label}: {dict(choices)[f[key]]}')
    if f.get('report_type'):
        parts.append('Report type: ' + dict(pc='PC issue', equipment='Equipment issue', general='General issue')[f['report_type']])
    if f.get('equipment_type'):
        from labs.models import InventoryItem
        parts.append('Equipment type: ' + dict(InventoryItem._meta.get_field('asset_type').choices)[f['equipment_type']])
    if f['lab']:
        lab = Lab.objects.filter(pk=f['lab']).first()
        parts.append(f'Lab: {lab.name if lab else f["lab"]}')
    return ' · '.join(parts)


@login_required
def issues_export(request):
    """Manage issues export (Admin: all; In-Charge: their scope)."""
    from issues.exports import build_export
    if request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied
    view = IssuesView()
    view.setup(request)
    return build_export(request, view.get_queryset(), staff=True,
                        filter_summary=_staff_filter_summary(view._filters(), request.user), fmt=_export_format(request))


@login_required
def my_issues_export(request):
    """My issue reports export: the instructor's list (own reports + issues
    assigned to them) with the active status tab. Never internal notes."""
    from issues.exports import build_export
    _require_instructor(request)
    view = MyIssuesView()
    view.setup(request)
    status = request.GET.get('status', '')
    summary = 'My issue reports · ' + (f'Status: {dict(Issue.STATUS)[status]}' if status in dict(Issue.STATUS)
                                             else 'All statuses')
    return build_export(request, view.get_queryset(), staff=False, filter_summary=summary,
                        fmt=_export_format(request))
