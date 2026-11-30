"""Equipment Status (the Inventory table): one filter definition shared by
the page and its Excel/PDF export, and the four summary cards.

One rule for the whole page: only ACTIVE records (not Retired / Disposed)
appear in the cards, the equipment-type buttons, All Equipment, the table
and its export. Retired records are listed only under Retired Equipment.

Card definitions (asset RECORDS, not bulk quantities; Retired / Disposed
are out of use and not counted):
  Total assets      every record that is not Retired or Disposed
  Serviceable       In service AND condition Good or Fair
  Under maintenance status Under maintenance
  Missing           status Missing
"""
from django.db.models import Q, Sum

from labs.models import InventoryItem, Lab
from labs.scope import scope_to_incharge_lab

PAGE_SIZES = (10, 25, 50)


def scoped_items(user):
    """Admin: every lab. Lab In-Charge: their own lab only."""
    return scope_to_incharge_lab(InventoryItem.objects.all(), user, 'lab_id')


def active_items(user):
    """scoped_items() without Retired / Disposed records: what Equipment
    Status counts and lists everywhere (cards, type buttons, table, export)."""
    return scoped_items(user).exclude(status__in=InventoryItem.INACTIVE_STATUSES)


# Status filter choices on Equipment Status: inactive statuses would always
# give an empty list there (retired records live under Retired Equipment).
ACTIVE_STATUS_CHOICES = [(value, label) for value, label in InventoryItem.STATUS
                         if value not in InventoryItem.INACTIVE_STATUSES]


def read_filters(request):
    """The filters in the query string, cleaned. A Lab In-Charge never gets
    a lab filter (their lab is fixed); a hand-edited ?lab=abc is ignored."""
    from labs.reports import _clean_id
    get = request.GET
    from labs.asset_types import ASSET_TYPE_CHOICES
    valid_types = dict(ASSET_TYPE_CHOICES)
    selected_type = get.get('type', '').strip()
    # No category or an invalid category defaults to All Equipment.
    # `filter_type` only applies to All Equipment.
    chosen_type = selected_type if selected_type in valid_types or selected_type == 'all' else 'all'
    subset_type = get.get('filter_type', '').strip() if chosen_type == 'all' else ''
    f = {
        'type': chosen_type,
        'filter_type': subset_type if subset_type in valid_types else '',
        'q': get.get('q', '').strip(),
        'condition': get.get('condition', '').strip(),
        'status': get.get('status', '').strip(),
        'lab': '' if request.user.role == 'incharge' else _clean_id(get.get('lab', '')),
    }
    if f['condition'] not in dict(InventoryItem.CONDITION):
        f['condition'] = ''
    if f['status'] not in dict(ACTIVE_STATUS_CHOICES):
        f['status'] = ''
    return f


def filtered_items(user, f):
    qs = active_items(user).select_related('lab', 'assigned_pc', 'custodian')
    if f.get('type') and f['type'] != 'all':
        qs = qs.filter(asset_type=f['type'])
    elif f.get('type') == 'all' and f.get('filter_type'):
        qs = qs.filter(asset_type=f['filter_type'])
    if f['q']:
        q = f['q']
        qs = qs.filter(Q(name__icontains=q) | Q(asset_tag__icontains=q) | Q(serial_number__icontains=q)
                       | Q(brand__icontains=q) | Q(model_name__icontains=q) | Q(category__icontains=q)
                       | Q(assigned_pc__pc_id__icontains=q))
    if f['condition']:
        qs = qs.filter(condition=f['condition'])
    if f['status']:
        qs = qs.filter(status=f['status'])
    if f['lab']:
        qs = qs.filter(lab_id=f['lab'])
    return qs.order_by('lab__name', 'name', 'pk')   # stable: pages never shuffle


def page_size(request):
    try:
        size = int(request.GET.get('per_page', PAGE_SIZES[0]))
    except (TypeError, ValueError):
        return PAGE_SIZES[0]
    return size if size in PAGE_SIZES else PAGE_SIZES[0]



def pagination_links(page_obj):
    """Bounded page buttons with first/last links and ellipses.

    Never walk ``paginator.page_range`` in a template: a large inventory can
    have thousands of pages and should still render a small pagination bar.
    """
    paginator = page_obj.paginator
    return [
        {
            'number': number if number != paginator.ELLIPSIS else None,
            'is_current': number == page_obj.number,
            'is_gap': number == paginator.ELLIPSIS,
        }
        for number in paginator.get_elided_page_range(
            number=page_obj.number, on_each_side=1, on_ends=1
        )
    ]


def summary_cards(user):
    items = scoped_items(user)
    active = active_items(user)
    return {
        'total_assets': active.count(),
        'serviceable': active.filter(status='in_service', condition__in=('good', 'fair')).count(),
        'has_issue': active.filter(status='has_issue').count(),
        'under_maintenance': active.filter(status='under_maintenance').count(),
        'missing': active.filter(status='missing').count(),
        'total_units': active.aggregate(n=Sum('quantity'))['n'] or 0,
        'retired_or_disposed': items.filter(status__in=InventoryItem.INACTIVE_STATUSES).count(),
    }


def filter_description(user, f):
    """Plain-text filter summary for export headers."""
    parts = []
    type_labels = dict(InventoryItem._meta.get_field('asset_type').choices)
    if f.get('type') == 'all':
        parts.append('all equipment')
        if f.get('filter_type'):
            parts.append('equipment type ' + type_labels[f['filter_type']])
    elif f.get('type'):
        parts.append('type ' + type_labels[f['type']])
    if f['q']:
        parts.append(f'search "{f["q"]}"')
    if f['condition']:
        parts.append('condition ' + dict(InventoryItem.CONDITION)[f['condition']])
    if f['status']:
        parts.append('status ' + dict(InventoryItem.STATUS)[f['status']])
    if f['lab']:
        lab = Lab.objects.filter(pk=f['lab']).first()
        if lab:
            parts.append(f'laboratory {lab.name}')
    elif user.role == 'incharge' and user.assigned_lab_id:
        parts.append(f'laboratory {user.assigned_lab.name}')
    return ', '.join(parts) if parts else 'All equipment'


EXPORT_HEADERS = ['Asset tag', 'Equipment', 'Type / category', 'Brand / model', 'Serial number', 'Laboratory',
                  'Workstation', 'Condition', 'Status', 'Quantity', 'Custodian', 'Date received', 'Last checked']


def export_rows(items):
    rows = []
    for item in items:
        rows.append([
            item.asset_tag or '—', item.name, item.type_label,
            ' '.join(x for x in (item.brand, item.model_name) if x) or '—', item.serial_number or '—',
            item.lab.name, item.assigned_pc.pc_id if item.assigned_pc else '—',
            item.get_condition_display(), item.get_status_display(), item.quantity,
            item.custodian.display_name if item.custodian else '—',
            item.date_received or '—', item.last_checked or 'Never checked',
        ])
    return rows
