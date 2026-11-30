"""What keeps a PC out of use, and which restriction may be cleared by whom.

PC.status (Available / Offline / In Use) is AUTOMATIC: pings, the PC agent
and sessions set it. Nothing in this module reads it for a decision or
writes it. Only PC.condition (the usability restriction) is managed here.

Required components
    A workstation can't be used without its system unit, monitor, keyboard
    and mouse (REQUIRED_COMPONENT_TYPES). Optional equipment assigned to a PC
    (UPS, printer, projector, network device, bulk items) never takes the
    whole PC out of use through the automatic sync; staff can still block a
    PC explicitly with a blocking issue on the PC.

Blockers (blockers()): every reason the PC must stay restricted
    maintenance  - active maintenance recorded for the PC itself
                 - active maintenance of an assigned required component
                 - an assigned required component that is Under maintenance
    issue        - an unresolved issue on the PC that blocks its use
                 - an open (confirmed) issue on an assigned required component
                   that the reviewer marked "Block this PC" (blocks_pc_use)
                 - an assigned required component marked Has issue by hand
                   (no unresolved issue behind the status)
                 - an assigned required component that is Missing / For disposal
                 - a required component that was retired from this PC and has
                   no serviceable (In service, Good/Fair) item of the same
                   type assigned in its place yet

Ownership of PC.condition
    managed  - condition_reason starts with SYNC_PREFIX: derived from the
               blockers above; recomputed (set, changed or cleared) by
               refresh_pc() whenever a related record changes.
    owned    - set for one record (a maintenance log, an issue, a staff
               decision). refresh_pc() never overwrites or clears it. The
               owning workflow hands it over with release_restriction() when
               its record is done: cleared only if no blocker remains,
               otherwise it becomes a managed restriction for what is left.

Lock order everywhere: PC, maintenance log, inventory item.
"""
from django.db.models import Q
from django.utils import timezone

REQUIRED_COMPONENT_TYPES = ('system_unit', 'monitor', 'keyboard', 'mouse')
RETIRED_STATUSES = ('retired', 'disposed')
UNAVAILABLE_COMPONENT_STATUSES = ('missing', 'for_disposal')
CONDITION_FIELDS = ['condition', 'condition_reason', 'condition_set_at', 'condition_set_by',
                    'condition_issue', 'condition_maintenance']


def is_required(asset_type):
    return asset_type in REQUIRED_COMPONENT_TYPES


def sync_prefix():
    from labs.inventory_pc_sync import SYNC_PREFIX
    return SYNC_PREFIX


def is_managed(pc):
    return bool(pc.condition) and pc.condition_reason.startswith(sync_prefix())


# --------------------------------------------------------------------------- retirement
def retirement_pc_id(item):
    """The workstation a retired item was taken out of, from recorded data only.

    Still assigned (retired before assignments were released) -> that PC.
    Otherwise its latest movement, if that movement is the retirement taking
    it OFF a workstation (from a PC to no PC, resulting in Retired/Disposed,
    or the "replaced" half of a replacement link). An item that was moved to
    storage while still active and retired later is not tied to its old PC.
    Anything else, including legacy records without movement history -> None:
    no relationship is guessed or fabricated.
    """
    if item.assigned_pc_id:
        return item.assigned_pc_id
    last = _last_movement(item)
    if (last is not None and last.from_pc_id and last.to_pc_id is None
            and (last.resulting_status in RETIRED_STATUSES or last.kind == 'replaced')):
        return last.from_pc_id
    return None


def _last_movement(item):
    """The item's latest movement (moved_on, created_at, pk), using
    prefetched movements when present so a page of PCs needs no query per item."""
    cache = getattr(item, '_prefetched_objects_cache', {})
    if 'movements' in cache:
        moves = sorted(cache['movements'], key=lambda m: (m.moved_on, m.created_at, m.pk), reverse=True)
        return moves[0] if moves else None
    return item.movements.order_by('-moved_on', '-created_at', '-pk').first()


def retired_components(pc_id):
    """Retired / disposed REQUIRED components whose recorded workstation is this PC."""
    from labs.models import InventoryItem
    candidates = (InventoryItem.objects
                  .filter(status__in=RETIRED_STATUSES, asset_type__in=REQUIRED_COMPONENT_TYPES)
                  .filter(Q(assigned_pc_id=pc_id) | Q(movements__from_pc_id=pc_id))
                  .distinct().order_by('pk'))
    return [item for item in candidates if retirement_pc_id(item) == pc_id]


def serviceable_component_types(pc_id):
    """Required types this PC currently has a working (In service, Good/Fair) item for."""
    from labs.models import InventoryItem
    return set(InventoryItem.objects.filter(
        assigned_pc_id=pc_id, asset_type__in=REQUIRED_COMPONENT_TYPES,
        status='in_service', condition__in=('good', 'fair'),
    ).values_list('asset_type', flat=True))


def _retirement_order(item):
    """Sort key: when the item was retired (its retired_at, else its latest
    recorded movement), then its id — later retirements sort higher."""
    last = _last_movement(item)
    when = item.retired_at or (last.created_at if last is not None else None)
    return (when.timestamp() if when else 0.0, item.pk)


def missing_replacements(pc_id):
    """The required components this PC is still waiting to have replaced:
    at most ONE per required equipment type.

    A restriction is about a missing TYPE (the PC has no keyboard), not about
    each retired item that ever left it. When an item and later its own
    replacement were both retired from the PC (MON-001 -> Keyboard 001 ->
    retired), only the most recently retired one is reported; the older ones
    stay in Inventory history but raise no warning of their own.

    A type is satisfied only by an item assigned to THIS PC, of that type and
    serviceable (In service, Good/Fair). Registered but unassigned, assigned
    elsewhere, defective, under maintenance or retired -> still missing.
    """
    return missing_replacements_for([pc_id]).get(pc_id, [])


def _serviceable_types_for(ids):
    from labs.models import InventoryItem
    present = {}
    for pc_id, kind in InventoryItem.objects.filter(
            assigned_pc_id__in=ids, asset_type__in=REQUIRED_COMPONENT_TYPES,
            status='in_service', condition__in=('good', 'fair')).values_list('assigned_pc_id', 'asset_type'):
        present.setdefault(pc_id, set()).add(kind)
    return present


def missing_replacements_for(pc_ids):
    """{pc_id: [retired item, ...]}: missing_replacements() for many PCs in a
    fixed number of queries (same rules, same order)."""
    from labs.models import InventoryItem
    ids = {pk for pk in pc_ids if pk}
    if not ids:
        return {}
    present = _serviceable_types_for(ids)
    candidates = (InventoryItem.objects
                  .filter(status__in=RETIRED_STATUSES, asset_type__in=REQUIRED_COMPONENT_TYPES)
                  .filter(Q(assigned_pc_id__in=ids) | Q(movements__from_pc_id__in=ids))
                  .distinct().prefetch_related('movements').order_by('pk'))
    latest = {}
    for item in candidates:
        pc_id = retirement_pc_id(item)
        if pc_id not in ids or item.asset_type in present.get(pc_id, ()):
            continue
        key = _retirement_order(item)
        per_pc = latest.setdefault(pc_id, {})
        if item.asset_type not in per_pc or key > per_pc[item.asset_type][0]:
            per_pc[item.asset_type] = (key, item)
    return {pc_id: [per_pc[kind][1] for kind in REQUIRED_COMPONENT_TYPES if kind in per_pc]
            for pc_id, per_pc in latest.items()}


def awaiting_replacement_pc_id(item):
    """The PC still waiting for a replacement of this retired required
    component, else None. Such a record is the PC's restriction evidence."""
    if item.status not in RETIRED_STATUSES or not is_required(item.asset_type):
        return None
    pc_id = retirement_pc_id(item)
    from labs.models import PC
    if pc_id and PC.objects.filter(pk=pc_id, lifecycle='retired').exists():
        return None                      # a retired PC waits for no replacement
    if pc_id and item.asset_type not in serviceable_component_types(pc_id):
        return pc_id
    return None


def workstation_ids_of(items):
    """Current and recorded-retirement workstations of some items."""
    return {pk for item in items for pk in (item.assigned_pc_id, retirement_pc_id(item)) if pk}


# --------------------------------------------------------------------------- blockers
def blockers(pc_id, exclude_log_ids=()):
    """[(kind, text)] where kind is 'maintenance' or 'issue'; [] when the PC may be used."""
    return blockers_for([pc_id], exclude_log_ids).get(pc_id, [])


def blockers_for(pc_ids, exclude_log_ids=()):
    """{pc_id: [(kind, text), ...]} for every given PC ([] = may be used).

    THE restriction rule (see the module docstring), evaluated for many PCs
    at once in a fixed number of queries; blockers() is this for one PC, so
    the PC Power Status filter, the dashboard, the Linked equipment modal and
    the automatic restriction sync can never disagree. Per PC the reasons
    keep their order: maintenance logs, components under maintenance,
    blocking issues on the PC, issues on required components, unavailable
    components, components marked Has issue by hand, missing replacements."""
    from issues.models import Issue
    from labs.models import InventoryItem, MaintenanceLog

    ids = [pk for pk in dict.fromkeys(pc_ids) if pk]
    found = {pk: [] for pk in ids}
    if not ids:
        return found
    wanted = set(ids)
    required = set(REQUIRED_COMPONENT_TYPES)

    logs = (MaintenanceLog.objects.filter(completed=False, started_on__isnull=False)
            .filter(Q(pc_id__in=ids)
                    | Q(equipment__assigned_pc_id__in=ids, equipment__asset_type__in=REQUIRED_COMPONENT_TYPES))
            .exclude(pk__in=list(exclude_log_ids)).select_related('equipment').distinct().order_by('pk'))
    for log in logs:
        targets = [log.pc_id] if log.pc_id in wanted else []
        if (log.equipment_id and log.equipment.assigned_pc_id in wanted and log.equipment.asset_type in required
                and log.equipment.assigned_pc_id not in targets):
            targets.append(log.equipment.assigned_pc_id)
        subject = f' on "{log.equipment}"' if log.equipment_id else ''
        for pc_id in targets:
            found[pc_id].append(('maintenance', f'Active maintenance #{log.pk}{subject}.'))

    components = list(InventoryItem.objects.filter(assigned_pc_id__in=ids, asset_type__in=REQUIRED_COMPONENT_TYPES)
                      .order_by('pk'))
    for item in components:
        if item.status == 'under_maintenance':
            found[item.assigned_pc_id].append(('maintenance', f'Equipment "{item}" is Under maintenance.'))

    open_issues = Issue.objects.active()
    for issue in open_issues.filter(pc_id__in=ids, blocks_pc_use=True).order_by('pk'):
        found[issue.pc_id].append(('issue', f'Unresolved issue #{issue.pk}: {issue.title}.'))
    # Whether an issue on a required component takes its PC out of use is the
    # reviewer's "Block this PC?" decision (Issue.blocks_pc_use), never an
    # automatic rule: a "no" (the default) leaves the PC usable.
    component_issues = (open_issues
                        .filter(asset__assigned_pc_id__in=ids, asset__asset_type__in=REQUIRED_COMPONENT_TYPES)
                        .filter(blocks_pc_use=True)
                        .select_related('asset').order_by('pk'))
    for issue in component_issues:
        pc_id = issue.asset.assigned_pc_id
        if issue.pc_id == pc_id and issue.blocks_pc_use:
            continue                                                   # already listed above
        found[pc_id].append(('issue', f'Unresolved issue #{issue.pk} on "{issue.asset}": {issue.title}.'))

    gaps = component_gaps_for(ids, components=components)
    for pc_id in ids:
        found[pc_id] += [('issue', gap['text']) for gap in gaps.get(pc_id, []) if gap['source'] == 'unavailable']
    # A required component marked Has issue BY HAND (no unresolved issue
    # behind it). When an issue is behind the status, that issue's own
    # "blocks PC use?" answer (above) decides instead.
    flagged = [item for item in components if item.status == 'has_issue']
    with_open_issue = set(open_issues.filter(asset_id__in=[item.pk for item in flagged])
                          .values_list('asset_id', flat=True)) if flagged else set()
    for item in flagged:
        if item.pk not in with_open_issue:
            found[item.assigned_pc_id].append(('issue', f'Equipment "{item}" is marked Has issue.'))
    for pc_id in ids:
        found[pc_id] += [('issue', gap['text']) for gap in gaps.get(pc_id, []) if gap['source'] == 'replacement']
    return found


def restricted_pc_ids(pc_ids):
    """The given PCs that are restricted (at least one blocker), each once."""
    return {pc_id for pc_id, reasons in blockers_for(pc_ids).items() if reasons}


def component_gaps(pc_id):
    """Required components this workstation is missing — the part of
    blockers() that PC Power Status also shows as a badge on the PC row.
    [{'source', 'label', 'text', 'item'}] in blockers() order:
      unavailable  an assigned required component that is Missing / For
                   disposal ("Required monitor missing");
      replacement  a retired required component with no serviceable item of
                   that type assigned in its place yet ("Missing required
                   keyboard") — cleared as soon as one is assigned.
    `text` is exactly the sentence blockers() (and the Linked equipment
    modal) uses, so the badge and the modal can't disagree."""
    return component_gaps_for([pc_id]).get(pc_id, [])


def component_gaps_for(pc_ids, components=None):
    """{pc_id: gaps}: component_gaps() for many PCs in a fixed number of queries.
    A RETIRED PC (labs.pc_lifecycle) has no required components any more:
    it gets no gaps ("Missing keyboard" etc. never apply to it)."""
    from labs.models import InventoryItem, PC
    ids = [pk for pk in dict.fromkeys(pc_ids) if pk]
    if ids:
        retired = set(PC.objects.filter(pk__in=ids, lifecycle='retired').values_list('pk', flat=True))
        ids = [pk for pk in ids if pk not in retired]
    if not ids:
        return {}
    if components is None:
        components = (InventoryItem.objects.filter(assigned_pc_id__in=ids, asset_type__in=REQUIRED_COMPONENT_TYPES)
                      .order_by('pk'))
    gaps = {}
    wanted = set(ids)
    for item in components:
        if item.status in UNAVAILABLE_COMPONENT_STATUSES and item.assigned_pc_id in wanted:
            kind = item.get_asset_type_display().lower()
            gaps.setdefault(item.assigned_pc_id, []).append({
                'source': 'unavailable', 'item': item,
                'label': f'Required {kind} {item.get_status_display().lower()}',
                'text': f'Equipment "{item}" is {item.get_status_display()}.'})
    for pc_id, items in missing_replacements_for(ids).items():
        for item in items:
            kind = item.get_asset_type_display().lower()
            gaps.setdefault(pc_id, []).append({
                'source': 'replacement', 'item': item,
                'label': f'Missing required {kind}',
                'text': (f'Required {kind} "{item}" was {item.get_status_display().lower()}; '
                         'register and assign a serviceable replacement.')})
    return gaps


def desired_condition(found):
    if any(kind == 'maintenance' for kind, _ in found):
        return 'maintenance', next(text for kind, text in found if kind == 'maintenance')
    if found:
        return 'issue', found[0][1]
    return '', ''


# --------------------------------------------------------------------------- writers (PC already locked)
def _log_activity(actor, pc, action, details):
    from accounts.models import ActivityLog
    ActivityLog.objects.create(actor=actor, action=action, pc=pc,
                               target_identifier=f'{pc.pc_id} ({pc.lab.name})'[:150], details=details[:2000])


def _set_managed(pc, actor, condition, detail):
    reason = sync_prefix() + detail
    if (pc.condition, pc.condition_reason, pc.condition_issue_id, pc.condition_maintenance_id) == \
            (condition, reason, None, None):
        return False
    if not (is_managed(pc) and pc.condition_set_at):   # keep when the restriction began
        pc.condition_set_at = timezone.now()
    pc.condition, pc.condition_reason = condition, reason
    pc.condition_set_by = actor
    pc.condition_issue = pc.condition_maintenance = None
    pc.save(update_fields=CONDITION_FIELDS)
    return True


def _clear(pc, actor, note):
    previous = pc.get_condition_display()
    pc.condition, pc.condition_reason = '', ''
    pc.condition_set_at = pc.condition_set_by = pc.condition_issue = pc.condition_maintenance = None
    pc.save(update_fields=CONDITION_FIELDS)
    _log_activity(actor, pc, 'pc_return',
                  f'{pc.pc_id} ({pc.lab.name}) is usable again (was {previous}): {note}')


def refresh_locked(pc, actor):
    """Recompute a managed restriction (or impose one on an unrestricted PC).
    An owned restriction is left exactly as it is. Returns the condition."""
    if pc.condition and not is_managed(pc):
        return pc.condition
    condition, detail = desired_condition(blockers(pc.pk))
    if condition:
        _set_managed(pc, actor, condition, detail)
    elif pc.condition:
        _clear(pc, actor, 'no remaining blockers.')
    return pc.condition


def refresh_pc(pc_id, actor):
    """Lock and refresh one PC. Call inside transaction.atomic()."""
    from labs.models import PC
    pc = PC.objects.select_for_update().select_related('lab').filter(pk=pc_id).first()
    if pc is None:
        return None
    refresh_locked(pc, actor)
    return pc


def refresh_pcs(pc_ids, actor):
    for pc_id in sorted({pk for pk in pc_ids if pk}):
        refresh_pc(pc_id, actor)


def release_restriction(pc, actor, note, exclude_log_ids=()):
    """The record that owns this PC's restriction is done (PC already locked).

    No blocker left -> the restriction is cleared (and logged). Otherwise it
    becomes a managed restriction naming what still blocks the PC, which
    clears itself once that is resolved too. Returns the remaining blockers.
    """
    found = blockers(pc.pk, exclude_log_ids=exclude_log_ids)
    condition, detail = desired_condition(found)
    if condition:
        _set_managed(pc, actor, condition, detail)
    elif pc.condition:
        _clear(pc, actor, note)
    return found
