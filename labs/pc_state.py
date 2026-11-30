"""Phase 4: one place for "can this PC be used?" and "what does it show?".

PC.status is AUTOMATIC (online / offline / in_use: pings, the PC agent,
sessions). PC.condition is MANUAL (maintenance / issue: staff, PC Condition).

Usable rule, shared by allocation, check-in, walk-in capacity, Override and
Manual Unlock. A PC can NOT be used when:
  - its condition is Under maintenance, or
  - it has an open issue that blocks use, or
  - its condition is Has issue with no issue record behind it (set before
    Phase 4, or replicated without its local link): treated as blocking, as
    it was before, until someone returns it to service, or
  - its System unit is Missing / For disposal / Retired / Disposed.
Being offline does not make a PC unusable for allocation (it may be powered
off now and on at the reserved time).

Display state (filters, cards, reports): the condition if any, otherwise the
automatic status, so the groups always add up to the number of PCs.
"""
from django.db.models import Count, Q

UNUSABLE_UNIT_STATUSES = ('missing', 'for_disposal', 'retired', 'disposed')
DISPLAY_KEYS = ('online', 'in_use', 'offline', 'maintenance', 'issue')


def blocking_issue_pc_ids():
    from issues.models import Issue
    return (Issue.objects.active()
            .filter(pc__isnull=False, blocks_pc_use=True).values('pc_id'))


def bad_unit_pc_ids():
    from labs.models import InventoryItem
    return (InventoryItem.objects
            .filter(asset_type='system_unit', assigned_pc__isnull=False, status__in=UNUSABLE_UNIT_STATUSES)
            .values('assigned_pc_id'))


def usable(qs):
    """Narrow a PC queryset to PCs that may be used. An Inactive or Retired
    PC (labs.pc_lifecycle) is never usable: this one rule removes it from
    reservation capacity, check-in, walk-in capacity, the Override / Manual
    Unlock pickers and agent login."""
    return (qs.filter(lifecycle='active')
            .exclude(condition='maintenance')
            .exclude(condition='issue', condition_issue__isnull=True)
            .exclude(pk__in=blocking_issue_pc_ids())
            .exclude(pk__in=bad_unit_pc_ids()))


# --------------------------------------------------------------------------
# Reservation eligibility vs. check-in assignment: two separate rules.
#
# RESERVABLE (capacity for approving / editing / generating reservations):
#   registered (a PC row) and serviceable (usable() above). The connection
#   status is NOT part of it: Online, Offline and Agent Disconnected (expired
#   heartbeat) PCs all count, because a PC that is off or disconnected now
#   may be on at the reserved time. Being offline never makes a PC "Has
#   issue" either. Used by scheduling.allocation.eligible_pc_ids().
#
# CHECK-IN READY (actually putting a person on a PC right now):
#   serviceable AND Online with a valid agent heartbeat (labs.pc_monitor's
#   one connection rule, unchanged) AND not In Use by another session.
#   Used by the staff Override Check-In and Manual Unlock pickers and their
#   submit-time re-checks.
# --------------------------------------------------------------------------
def reservable(qs):
    """PCs that count toward reservation capacity, whatever their connection."""
    return usable(qs)


def checkin_ready(qs, now=None):
    """PCs a person can be placed on right now: serviceable, Online with a
    current agent heartbeat, and not In Use."""
    from labs.pc_monitor import power_q
    return usable(qs).filter(power_q('online', now))


def connection_block_reason(pc, now=None):
    """None if the PC is connected (Online / In Use with a current agent
    heartbeat), else a short reason. For check-in only — never for
    reservation eligibility."""
    from labs.pc_monitor import effective_status
    if effective_status(pc, now) == 'offline':
        return (f'{pc.pc_id} is offline — its PC agent has no current heartbeat. '
                'It stays reservable, but nobody can be checked in on it until it reconnects.')
    return None


def unusable_reason(pc):
    """None if the PC may be used, else a short reason for people."""
    from issues.models import Issue
    from labs.models import InventoryItem
    if pc.lifecycle != 'active':
        return lifecycle_reason(pc)
    if pc.condition == 'maintenance':
        return f'{pc.pc_id} is under maintenance.'
    if pc.condition == 'issue' and not pc.condition_issue_id:
        return f'{pc.pc_id} is flagged Has issue.'
    if Issue.objects.active().filter(pc=pc, blocks_pc_use=True).exists():
        return f'{pc.pc_id} has an open issue that blocks its use.'
    unit = InventoryItem.objects.filter(asset_type='system_unit', assigned_pc=pc,
                                        status__in=UNUSABLE_UNIT_STATUSES).first()
    if unit is not None:
        return f'The system unit of {pc.pc_id} is {unit.get_status_display()}.'
    return None


def lifecycle_reason(pc):
    """Why an Inactive / Retired PC can't be used ('' for an active PC)."""
    if pc.lifecycle == 'inactive':
        return f"{pc.pc_id} has been deactivated and can't be used until staff reactivate it."
    if pc.lifecycle == 'retired':
        return f'{pc.pc_id} has been retired and is no longer in use.'
    return ''


def state_q(value):
    """Q for one display state, or None for an unknown value (ignored).
    Online / In use / Offline follow the connection rule (labs.pc_monitor):
    an expired agent heartbeat counts as Offline."""
    from labs.pc_monitor import power_q
    if value in ('maintenance', 'issue'):
        return Q(condition=value)
    if value in ('online', 'in_use', 'offline'):
        return Q(condition='') & power_q(value)
    return None


def filter_state(qs, value):
    q = state_q(value)
    return qs.filter(q) if q is not None else qs


def state_counts(qs):
    """{'online', 'in_use', 'offline', 'maintenance', 'issue', 'total', 'reachable'}"""
    counts = qs.order_by().aggregate(
        total=Count('pk'),
        reachable=Count('pk', filter=~Q(status='offline')),
        **{key: Count('pk', filter=state_q(key)) for key in DISPLAY_KEYS},
    )
    return counts


def connectivity_counts(qs):
    """Counts by the AUTOMATIC status only — the classification PC Power
    Status shows (Offline / Online+In Use / Online+Available). A PC Condition
    (Has issue / Under maintenance) or missing agent data never moves a PC
    out of its bucket, so every registered PC in `qs` is counted exactly once:
    online + in_use + offline == total.

    Use this wherever a page reports connectivity (PC Power Status, Manage
    Labs summary and lab cards). state_counts() above is a different view
    (condition first) used by the PC filters and reports."""
    from labs.pc_monitor import power_q
    counts = qs.order_by().aggregate(          # an expired heartbeat counts as Offline (labs.pc_monitor)
        total=Count('pk'),
        in_use=Count('pk', filter=power_q('in_use')),
        offline=Count('pk', filter=power_q('offline')),
    )
    # Anything that is neither In Use nor Offline is Online ...
    counts['online'] = counts['total'] - counts['in_use'] - counts['offline']
    counts['reachable'] = counts['online'] + counts['in_use']
    # ... and an online PC that is kept out of use (a blocking issue,
    # maintenance or another restriction: labs.incharge_dashboard.
    # restriction_reasons, the In-Charge dashboard's "Restricted") is
    # Blocked, not Available. In Use stays In Use, Offline stays Offline, so
    # available + blocked + in_use + offline == total.
    counts['blocked'] = len(blocked_pc_ids(qs))
    counts['available'] = counts['online'] - counts['blocked']
    return counts


def blocked_pc_ids(qs):
    """Online (not In Use, not Offline) PCs in `qs` that are restricted."""
    from labs.incharge_dashboard import restriction_reasons
    from labs.pc_monitor import power_q
    idle = (qs.exclude(power_q('in_use')).exclude(power_q('offline'))
            .select_related(None).only('pk', 'condition', 'condition_issue', 'condition_reason'))
    return set(restriction_reasons(idle))


def connectivity_state(pc):
    """'offline' / 'in_use' / 'online' — same rule as connectivity_counts()
    (an expired heartbeat reads Offline; select_related('agent_state') avoids
    a query per PC)."""
    from labs.pc_monitor import effective_status
    status = effective_status(pc)
    return status if status in ('offline', 'in_use') else 'online'


def active_issues_by_pc(pc_ids):
    """{pc_id: [unresolved Issue, ...]} for the PCs that have one, reported
    either on the workstation itself (Issue.pc) or on equipment currently
    assigned to it (Issue.asset.assigned_pc). Being in the same lab is not a
    link: an issue on a retired / unassigned item (e.g. a keyboard in
    storage) has no workstation and flags none. One query."""
    from issues.models import Issue
    ids = [pk for pk in pc_ids if pk]
    if not ids:
        return {}
    found = {}
    issues = (Issue.objects.active().exclude(issue_kind="general")  # a General issue never flags a PC
              .filter(Q(pc_id__in=ids) | Q(asset__assigned_pc_id__in=ids))
              .select_related('asset').order_by('pk'))
    for issue in issues:
        for pc_id in {issue.pc_id, issue.asset.assigned_pc_id if issue.asset_id else None}:
            if pc_id in ids:
                found.setdefault(pc_id, []).append(issue)
    return found


def workstation_indicators(pc_ids):
    """{pc_id: {...}} — what the PC Power Status issue / maintenance
    indicators show for each workstation, from the records themselves:

      issue        unresolved issues reported on the workstation itself
                   (no equipment, or equipment no longer on it), unresolved
                   issues on equipment currently assigned to it, and assigned
                   equipment whose status is Has issue;
      maintenance  active (started, not completed) maintenance of the
                   workstation itself or of its assigned equipment, and
                   assigned equipment whose status is Under maintenance.

    Only equipment CURRENTLY assigned to the PC counts; a retired or
    unassigned item (even in the same lab) flags nothing. Each entry has
    'issue_reasons' / 'maintenance_reasons' (tooltip lines) and
    'issue_count' / 'maintenance_count' (affected equipment items, plus 1
    for the workstation itself). A few queries for the whole page; never
    touches PC.status or PC.condition."""
    from issues.models import Issue
    from labs.models import InventoryItem, MaintenanceLog
    ids = [pk for pk in pc_ids if pk]
    out = {pk: {'issue_reasons': [], 'maintenance_reasons': [], 'issue_keys': set(), 'maintenance_keys': set()}
           for pk in ids}
    if not ids:
        return {}
    items = {i.pk: i for i in InventoryItem.objects.filter(assigned_pc_id__in=ids).order_by('pk')}

    def add(pc_id, kind, key, text):
        entry = out[pc_id]
        entry[f'{kind}_keys'].add(key)
        if text not in entry[f'{kind}_reasons']:
            entry[f'{kind}_reasons'].append(text)

    issues = (Issue.objects.active().exclude(issue_kind="general")  # a General issue never flags a PC
              .filter(Q(pc_id__in=ids) | Q(asset__assigned_pc_id__in=ids)).select_related('asset').order_by('pk'))
    for issue in issues:
        on_item = issue.asset_id in items
        if on_item:
            item = items[issue.asset_id]
            add(item.assigned_pc_id, 'issue', ('item', item.pk), f'{item}: unresolved issue #{issue.pk} "{issue.title}"')
        if issue.pc_id in out and not (on_item and items[issue.asset_id].assigned_pc_id == issue.pc_id):
            add(issue.pc_id, 'issue', ('pc',), f'Workstation: unresolved issue #{issue.pk} "{issue.title}"')
    for item in items.values():
        if item.status == 'has_issue':
            add(item.assigned_pc_id, 'issue', ('item', item.pk), f'{item}: status Has issue')
        elif item.status == 'under_maintenance':
            add(item.assigned_pc_id, 'maintenance', ('item', item.pk), f'{item}: Under maintenance')
    logs = (MaintenanceLog.objects.filter(completed=False, started_on__isnull=False)
            .filter(Q(pc_id__in=ids, equipment__isnull=True) | Q(equipment_id__in=list(items)))
            .select_related('equipment').order_by('pk'))
    for log in logs:
        if log.equipment_id:
            item = items[log.equipment_id]
            add(item.assigned_pc_id, 'maintenance', ('item', item.pk), f'{item}: maintenance #{log.pk} in progress')
        else:
            add(log.pc_id, 'maintenance', ('pc',), f'Workstation: maintenance #{log.pk} in progress')
    for entry in out.values():
        entry['issue_count'] = len(entry.pop('issue_keys'))
        entry['maintenance_count'] = len(entry.pop('maintenance_keys'))
    return out


def issue_badge_title(issues):
    first = issues[0]
    more = f' (+{len(issues) - 1} more)' if len(issues) > 1 else ''
    return f'Unresolved issue #{first.pk}: {first.title}{more}'


def state_label(value):
    from labs.models import PC
    return dict(PC.DISPLAY_STATES).get(value, 'Unknown')


def annotate_rows(pcs):
    """Adds pc.block_reason (only for PCs not already flagged by a condition),
    pc.blocks_use, and the PC Power Status indicators pc.has_issue /
    issue_count / issue_title and pc.has_maintenance / maintenance_count /
    maintenance_title (see workstation_indicators) for a page of PCs."""
    from issues.models import Issue
    from labs.models import InventoryItem
    ids = [pc.pk for pc in pcs]
    blocking = set(Issue.objects.active()
                   .filter(pc_id__in=ids, blocks_pc_use=True).values_list('pc_id', flat=True))
    units = {u.assigned_pc_id: u for u in InventoryItem.objects.filter(
        asset_type='system_unit', assigned_pc_id__in=ids, status__in=UNUSABLE_UNIT_STATUSES)}
    from labs.pc_restrictions import component_gaps_for
    from labs.incharge_dashboard import restriction_reasons
    from labs.pc_monitor import AVAILABILITY_LABELS, availability
    indicators = workstation_indicators(ids)
    restricted = restriction_reasons(pcs)
    gaps = component_gaps_for(ids)            # one pass for the whole page, not per PC
    for pc in pcs:
        # PC Power Status indicators (see workstation_indicators): from issue,
        # equipment and maintenance records — not PC.condition, which is the
        # usability restriction and may outlive or differ from any record,
        # and never the automatic power / usage status.
        ind = indicators.get(pc.pk) or {'issue_reasons': [], 'maintenance_reasons': [],
                                        'issue_count': 0, 'maintenance_count': 0}
        pc.has_issue = bool(ind['issue_reasons'])
        pc.issue_count = ind['issue_count']
        pc.issue_title = '\n'.join(ind['issue_reasons'])
        pc.has_maintenance = bool(ind['maintenance_reasons'])
        pc.maintenance_count = ind['maintenance_count']
        pc.maintenance_title = '\n'.join(ind['maintenance_reasons'])
        # Missing / unavailable required components (labs.pc_restrictions.
        # component_gaps — the same blockers the Linked equipment modal
        # lists), shown as their own badges linking to that modal.
        pc.restriction_badges = [{'label': gap['label'], 'title': gap['text']}
                                 for gap in gaps.get(pc.pk, [])]
        # operational availability while Online (labs.pc_monitor.availability)
        pc.availability = availability(pc.status, restricted.get(pc.pk))
        pc.availability_label = AVAILABILITY_LABELS[pc.availability]
        pc.blocks_use = (pc.condition == 'maintenance' or (pc.condition == 'issue' and not pc.condition_issue_id)
                         or pc.pk in blocking or pc.pk in units)
        reason = ''
        if not pc.condition:
            if pc.pk in blocking:
                reason = 'Open issue blocks use'
            elif pc.pk in units:
                reason = f'System unit {units[pc.pk].get_status_display()}'
        pc.block_reason = reason
    return pcs
