"""Phase 4: the manual PC Condition (Under maintenance / Has issue).

A PC is a workstation (system unit, monitor, keyboard, mouse, ...). The
record goes to the equipment that actually has the problem: the "Affected
equipment" chosen on the form.

set_condition()      choice "choose": an active item on this PC, or an
                     unassigned active item of the same lab (optionally
                     assigned to the PC, one of each tracked type per PC);
                     "add": a new item created right there (same validation
                     as Add Equipment), assigned to the PC; "whole": no item
                     ("No equipment linked"), the record is linked to the PC.
                     ONLY the chosen item changes:
                       Has issue          -> Issue (asset + PC), item Has issue,
                                             condition selected (or Damaged if blank)
                       Under maintenance  -> MaintenanceLog started (item + PC),
                                             item Under maintenance
                     The PC gets the condition (blocking rules unchanged).
return_to_service()  Clears only manual PC Condition after all linked
                      issues and active maintenance are already resolved.
                      Never changes equipment or the automatic PC status.
flag_pc_for_issue()  A blocking issue logged in Manage Issues shows the PC as
                     Has issue (only if it has no condition yet).
Nothing here ends, cancels or reallocates sessions or reservations. A second
submit of the same form is refused (the PC is already flagged), so nothing is
created twice. Lock order: PC, maintenance log, inventory item.
"""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from labs.models import PC, AssetMovement, InventoryItem, MaintenanceLog

NO_EQUIPMENT = 'No equipment linked'
UNAVAILABLE = ('missing', 'for_disposal') + InventoryItem.INACTIVE_STATUSES
SERVICEABLE = ('good', 'fair')


def _may_manage(user, lab_id):
    return user.role == 'admin' or (user.role == 'incharge' and user.assigned_lab_id and user.assigned_lab_id == lab_id)


def candidate_items(pc):
    """Only active Inventory equipment actually allocated to this PC."""
    return (InventoryItem.objects.filter(lab_id=pc.lab_id, assigned_pc_id=pc.pk)
            .exclude(status__in=UNAVAILABLE)
            .order_by('asset_type', 'asset_tag', 'name'))


def item_label(item):
    """ "LAB01-MON-001 · Monitor" (the name when there is no tag)."""
    return f'{item.asset_tag or item.name} · {item.type_label}'


def linked_items(pc):
    """The items the current condition's open records point to (no duplicates)."""
    items = []
    log, issue = pc.condition_maintenance, pc.condition_issue
    if log is not None and not log.completed and log.equipment_id:
        items.append(log.equipment)
    if issue is not None and issue.is_active and issue.asset_id:
        if all(i.pk != issue.asset_id for i in items):
            items.append(issue.asset)
    return [i for i in items if i.status not in InventoryItem.INACTIVE_STATUSES]


def _assignment_clash(pc, item_type, exclude_pk=None):
    from labs.asset_types import is_tracked
    if not is_tracked(item_type):
        return ''
    other = (InventoryItem.objects.filter(assigned_pc=pc, asset_type=item_type)
             .exclude(status__in=InventoryItem.INACTIVE_STATUSES).exclude(pk=exclude_pk).first())
    if other:
        return (f'{pc.pc_id} already has a {other.get_asset_type_display().lower()}: "{other}". '
                'Move or retire that one first (one of each type per workstation).')
    return ''


def new_item_form(pc, data):
    """Add Equipment's own form (same validation: unique tag, tag required for
    tracked types, one of each tracked type per PC, quantity 1), with the lab
    and workstation fixed to this PC. An empty name becomes the type label."""
    from labs.asset_types import ASSET_TYPE_CHOICES
    from labs.forms import InventoryItemForm
    item_type = data.get('asset_type') or ''
    name = (data.get('name') or '').strip() or dict(ASSET_TYPE_CHOICES).get(item_type, '')
    return InventoryItemForm(data={
        'asset_type': item_type, 'asset_tag': data.get('asset_tag') or '', 'name': name,
        'brand': data.get('brand') or '', 'model_name': data.get('model_name') or '',
        'lab': pc.lab_id, 'assigned_pc': pc.pk,
        'condition': data.get('condition') or 'fair',
        'quantity': data.get('quantity') or 1,
        'category': data.get('category') or '',
        'serial_number': data.get('serial_number') or '',
        'date_received': data.get('date_received') or '',
        'custodian': data.get('custodian') or '',
        'notes': data.get('notes') or '',
    })


NEW_ITEM_FIELD_MAP = {'asset_type': 'new_type', 'asset_tag': 'new_asset_tag', 'name': 'new_name',
                      'brand': 'new_brand', 'model_name': 'new_model', 'assigned_pc': 'new_type',
                      'category': 'new_category', 'serial_number': 'new_serial_number',
                      'quantity': 'new_quantity', 'date_received': 'new_date_received',
                      'custodian': 'new_custodian', 'notes': 'new_notes'}


def commitments(pc):
    """Current occupant and future reservations, shown ONLY when taking this PC
    out of service would leave its lab with no other usable workstation.

    A PC's automatic Offline/In Use status is not a future booking restriction;
    use the shared eligibility rule, rather than counting today's powered-on PCs.
    The selector on the condition form decides whether the warning is currently
    visible, since staff may be choosing the issue/maintenance condition now.
    """
    from labs.pc_state import usable
    from scheduling.models import Session
    now = timezone.localtime()
    alternate = usable(PC.objects.filter(lab_id=pc.lab_id).exclude(pk=pc.pk).exclude(condition__in=('issue', 'maintenance'))).exists()
    if alternate:
        return {'occupant': '', 'session': None, 'upcoming': [],
                'upcoming_count': 0, 'no_alternative_pc': False}
    occupant = ''
    if pc.status == 'in_use':
        if pc.current_user_id:
            occupant = pc.current_user.display_name
        else:
            occupant = pc.current_guest_name or 'someone'
    # Reservations hold a quantity of the lab's PCs (no pinned PC numbers),
    # so taking the lab's last usable PC out affects every upcoming booking
    # in that lab.
    upcoming = (Session.objects.filter(lab_id=pc.lab_id, date__gte=now.date())
                .exclude(date=now.date(), end_time__lte=now.time())
                .select_related('instructor').order_by('date', 'start_time').distinct())
    return {'occupant': occupant,
            'session': pc.current_session if pc.status == 'in_use' else None,
            'upcoming': list(upcoming[:10]), 'upcoming_count': upcoming.count(),
            'no_alternative_pc': True}


def open_maintenance_q(pc):
    from django.db.models import Q
    return MaintenanceLog.objects.filter(completed=False, started_on__isnull=False).filter(
        Q(pc=pc) | Q(equipment__assigned_pc=pc, equipment__asset_type='system_unit'))


def other_blockers(pc, exclude_log=None, exclude_issue=None):
    """Reasons the PC must stay out of service besides the given records."""
    from issues.models import Issue
    reasons = []
    issues = Issue.objects.active().filter(pc=pc, blocks_pc_use=True)
    if exclude_issue is not None:
        issues = issues.exclude(pk=exclude_issue.pk)
    for issue in issues[:3]:
        reasons.append(f'open issue "{issue.title}" blocks its use')
    logs = open_maintenance_q(pc)
    if exclude_log is not None:
        logs = logs.exclude(pk=exclude_log.pk)
    for log in logs[:3]:
        reasons.append(f'maintenance #{log.pk} is still in progress')
    return reasons


def _activity(user, pc, action, details):
    from accounts.models import ActivityLog
    ActivityLog.objects.create(actor=user, action=action, pc=pc,
                               target_identifier=f'{pc.pc_id} ({pc.lab.name})'[:150], details=details[:2000])


def clear_condition_locked(pc, user, notes):
    """Clears the condition of an already-locked PC and logs it."""
    previous = pc.get_condition_display()
    pc.condition, pc.condition_reason = '', ''
    pc.condition_set_at = pc.condition_set_by = pc.condition_issue = pc.condition_maintenance = None
    pc.save(update_fields=['condition', 'condition_reason', 'condition_set_at', 'condition_set_by',
                           'condition_issue', 'condition_maintenance'])
    _activity(user, pc, 'pc_return', f'{pc.pc_id} ({pc.lab.name}) returned to service by {user.display_name} '
                                     f'(was {previous}). {notes}')


def _resolve_item(pc, user, choice, item, also_assign, new_item, notes):
    """Validate the PC assignment again during the locked save."""
    if choice != 'choose' or item is None:
        raise ValidationError({
            'equipment': 'Select existing equipment assigned to this PC.'
        })
    item = InventoryItem.objects.select_for_update().select_related('lab').get(pk=item.pk)
    if (item.lab_id != pc.lab_id or item.assigned_pc_id != pc.pk
            or item.status in UNAVAILABLE):
        raise ValidationError({
            'equipment': 'This equipment is no longer assigned to this PC. '
                         'Refresh the form and select an assigned item.'
        })
    return item


def set_condition(pc, user, condition, reason, *, equipment_choice='', equipment=None, also_assign=False,
                  new_item=None, issue_title='', issue_details='', priority='medium', blocks=None, technician=None,
                  equipment_condition=''):
    """Returns (pc, record, notes). record is the MaintenanceLog or Issue."""
    from issues.models import Issue
    reason = (reason or '').strip()
    # Keep existing service callers compatible; browser form requires separate Issue Details.
    issue_details = (issue_details or reason).strip()
    if condition not in dict(PC.CONDITION):
        raise ValidationError({'condition': 'Choose Under maintenance or Has issue.'})
    if not reason:
        raise ValidationError({'reason': 'Describe the reason.' if condition == 'maintenance'
                               else 'Describe the issue.'})
    if condition == 'issue':
        if not (issue_title or '').strip():
            raise ValidationError({'issue_title': 'Enter a short title for the issue.'})
        if not (issue_details or '').strip():
            raise ValidationError({'issue_details': 'Describe the issue and its effect on PC use.'})
        if priority not in dict(Issue.PRIORITY):
            raise ValidationError({'priority': 'Choose the priority.'})
        if blocks is None:
            raise ValidationError({'blocks_pc_use': 'Choose whether this issue blocks use of the PC.'})
    if equipment_condition and equipment_condition not in dict(InventoryItem.CONDITION):
        raise ValidationError({'equipment_condition': 'Choose Good, Fair or Damaged.'})
    if equipment_choice != 'choose' or equipment is None:
        raise ValidationError({'equipment': 'Select equipment assigned to this PC.'})
    notes = []
    with transaction.atomic():
        pc = PC.objects.select_for_update().select_related('lab', 'condition_issue').get(pk=pc.pk)
        if not _may_manage(user, pc.lab_id):
            raise ValidationError('You can only change PCs in your own laboratory.')
        # checked under the PC lock: a retry / double submit stops here
        if pc.condition == 'maintenance':
            raise ValidationError(f'{pc.pc_id} is already Under maintenance. Return it to service first.')
        if pc.condition == 'issue' and condition == 'issue':
            raise ValidationError(f'{pc.pc_id} is already flagged Has issue. Report another problem in '
                                  'Manage Issues, or return it to service first.')
        item = _resolve_item(pc, user, equipment_choice, equipment, also_assign, new_item, notes)
        today = timezone.localdate()
        now = timezone.now()
        if condition == 'maintenance':
            running = MaintenanceLog.objects.filter(equipment=item, completed=False, started_on__isnull=False).first()
            if running is not None:
                raise ValidationError({'equipment': f'"{item}" is already Under maintenance (maintenance '
                                                    f'#{running.pk} is in progress).'})
            open_issue = pc.condition_issue if pc.condition_issue_id and pc.condition_issue.is_active else None
            record = MaintenanceLog.objects.create(
                equipment=item, pc=pc, maintenance_date=today, problem=reason, issue=open_issue,
                assigned_technician=technician, started_on=today, started_by=user,
                notes=f'Started from PC Condition for {pc.pc_id}.')
            if item is not None and item.status != 'under_maintenance':
                item.status = 'under_maintenance'
                item.save(update_fields=['status', 'updated_at'])
            from labs.maintenance_workflows import restrict_pc
            pc.condition = ''   # escalating from Has issue: restrict_pc sets Under maintenance
            restrict_pc(pc, user, record, reason)
            label = 'Under maintenance'
        else:
            record = Issue.objects.create(
                lab=pc.lab, pc=pc, asset=item, reported_by=user, title=issue_title.strip()[:200],
                description=issue_details.strip(), issue_type='hardware', priority=priority,
                assigned_technician=technician, blocks_pc_use=bool(blocks),
                status='open')
            # The affected item must be flagged Has issue in Inventory too;
            # its physical condition is the separate Good/Fair/Damaged choice.
            # An omitted physical assessment keeps the legacy Damaged default.
            if item is not None:
                item.status = 'has_issue'
                fields = ['status', 'updated_at']
                if not equipment_condition and item.condition != 'damaged':
                    item.condition = 'damaged'
                    fields.append('condition')
                item.save(update_fields=fields)
            pc.condition, pc.condition_reason = 'issue', reason
            pc.condition_set_at, pc.condition_set_by, pc.condition_issue = now, user, record
            pc.save(update_fields=['condition', 'condition_reason', 'condition_set_at', 'condition_set_by',
                                   'condition_issue'])
            label = 'Has issue' + (' (blocks use)' if blocks else '')
        # Physical equipment condition is stored on the InventoryItem, not
        # PC.condition (which represents Has issue / Under maintenance).
        # This is in the same transaction as the linked issue/maintenance.
        if item is not None and equipment_condition and item.condition != equipment_condition:
            previous_condition = item.get_condition_display()
            item.condition = equipment_condition
            item.save(update_fields=['condition', 'updated_at'])
            notes.append(f'Inventory condition for "{item}" updated: '
                         f'{previous_condition} → {item.get_condition_display()}.')
        item_text = f'equipment "{item}"' if item is not None else NO_EQUIPMENT.lower()
        _activity(user, pc, 'pc_condition',
                  f'{pc.pc_id} ({pc.lab.name}) set to {label} by {user.display_name}: {reason} [{item_text}]')
        from notifications import services as notify_service
        transaction.on_commit(lambda: notify_service.notify_pc_maintenance(pc, label))
        if condition == 'issue':
            transaction.on_commit(lambda: notify_service.notify_issue_reported(record))
    return pc, record, notes


def _back_in_service(item, condition, when, exclude_log=None):
    """The linked item after repair: condition Good / Fair, In service unless
    another maintenance on it is still in progress."""
    item = InventoryItem.objects.select_for_update().get(pk=item.pk)
    if item.status in InventoryItem.INACTIVE_STATUSES:
        return item
    item.condition, item.last_checked = condition, when
    open_logs = MaintenanceLog.objects.filter(equipment=item, completed=False, started_on__isnull=False)
    if exclude_log is not None:
        open_logs = open_logs.exclude(pk=exclude_log.pk)
    if item.status in ('in_service', 'has_issue', 'under_maintenance') and not open_logs.exists():
        item.status = 'in_service'
    item.save(update_fields=['condition', 'last_checked', 'status', 'updated_at'])
    # Still has unresolved reports -> Has issue, not In service.
    from labs.maintenance_sync import reflect_open_issues
    reflect_open_issues(item)
    return item


def return_to_service_blockers(pc):
    """Return live blockers across the PC and all currently assigned equipment."""
    from django.db.models import Q
    from issues.models import Issue

    reasons = []
    issues = (Issue.objects.active()
              .filter(Q(pc_id=pc.pk) | Q(asset__assigned_pc_id=pc.pk))
              .select_related('asset').distinct().order_by('pk'))
    for issue in issues:
        subject = f' on {issue.asset}' if issue.asset_id else ''
        reasons.append(
            f'Unresolved issue #{issue.pk} "{issue.title}" '
            f'({issue.get_status_display()}){subject}'
        )

    logs = (MaintenanceLog.objects.filter(completed=False, started_on__isnull=False)
            .filter(Q(pc_id=pc.pk) | Q(equipment__assigned_pc_id=pc.pk))
            .select_related('equipment').distinct().order_by('pk'))
    for log in logs:
        subject = f' on {log.equipment}' if log.equipment_id else ''
        reasons.append(f'Active maintenance #{log.pk}{subject}')

    unavailable = (InventoryItem.objects.filter(assigned_pc_id=pc.pk)
                   .filter(status__in=('has_issue', 'under_maintenance',
                                      'missing', 'for_disposal'))
                   .order_by('pk'))
    for item in unavailable:
        reasons.append(f'Equipment "{item}" is still {item.get_status_display()}')
    from labs.pc_restrictions import missing_replacements
    for item in missing_replacements(pc.pk):
        reasons.append(f'Retired {item.get_asset_type_display().lower()} "{item}" has no serviceable '
                       'replacement assigned yet')
    return reasons


def return_to_service(pc, user, notes, resulting_condition=''):
    """Clear the PC restriction only; never resolve issues or complete maintenance.

    The optional resulting_condition is retained solely for compatibility with
    callers of the previous API; it does not modify equipment records.
    """
    notes = (notes or '').strip()
    if not notes:
        raise ValidationError({'notes': 'Describe how you verified this PC can be used.'})
    with transaction.atomic():
        pc = PC.objects.select_for_update().select_related('lab').get(pk=pc.pk)
        if not _may_manage(user, pc.lab_id):
            raise ValidationError('You can only change PCs in your own laboratory.')
        if not pc.condition:
            raise ValidationError(f'{pc.pc_id} has no PC Condition to clear.')
        blockers = return_to_service_blockers(pc)
        if blockers:
            raise ValidationError(
                f'{pc.pc_id} cannot return to service yet: '
                + '; '.join(blockers)
                + '. Resolve issues and complete maintenance first.'
            )
        clear_condition_locked(pc, user, notes)
    return pc, []


def _sync_prefix():
    from labs.inventory_pc_sync import SYNC_PREFIX
    return SYNC_PREFIX


def _issue_pc_ids(issue):
    """The workstations an issue concerns: its PC and its equipment's PC."""
    ids = {issue.pc_id}
    if issue.asset_id:
        ids.add(InventoryItem.objects.filter(pk=issue.asset_id).values_list('assigned_pc_id', flat=True).first())
    return {pk for pk in ids if pk}


def refresh_pcs_for_issue(issue, user):
    """Recompute the managed restriction of every PC this issue concerns
    (owned restrictions are left alone): labs.pc_restrictions."""
    from labs.pc_restrictions import refresh_pcs
    with transaction.atomic():
        refresh_pcs(_issue_pc_ids(issue), user)


def clear_pc_issue_when_resolved(issue, user):
    """Clear only the matching PC's Has Issue flag once an issue is resolved.

    A different active condition, another blocking issue or active maintenance
    must never be overridden; neither may any other blocker (equipment issues,
    unavailable or retired required components): then the PC stays restricted
    for what remains. The automatic online/offline state is untouched.
    Safe to call from either issue resolution entry point.
    """
    try:
        return _clear_pc_issue_when_resolved(issue, user)
    finally:
        if issue.status == 'resolved':
            refresh_pcs_for_issue(issue, user)


def _clear_pc_issue_when_resolved(issue, user):
    if issue.status != 'resolved' or not issue.pc_id:
        return False
    with transaction.atomic():
        pc = PC.objects.select_for_update().select_related('lab').filter(pk=issue.pc_id).first()
        if not pc or pc.condition != 'issue' or pc.condition_issue_id != issue.pk:
            return False
        if other_blockers(pc, exclude_issue=issue):
            # If another blocking issue is still open, make it the active
            # condition link so resolving that later can clear the PC.
            from issues.models import Issue
            remaining = (Issue.objects.active()
                         .filter(pc=pc, blocks_pc_use=True)
                         .exclude(pk=issue.pk).order_by('pk').first())
            if remaining is not None:
                pc.condition_issue = remaining
                pc.condition_reason = remaining.title
                pc.save(update_fields=['condition_issue', 'condition_reason'])
                return False
            # Nothing else can own it (the rest is maintenance / equipment):
            # hand it over as a managed restriction naming what remains, which
            # clears itself once that is done — never left owned by a resolved
            # issue that nothing would ever release.
            from labs.pc_restrictions import release_restriction
            release_restriction(pc, user, f'Linked issue #{issue.pk} resolved.')
            return False
        from labs.pc_restrictions import release_restriction
        remaining = release_restriction(pc, user, f'Linked issue #{issue.pk} resolved; PC condition cleared.')
    return not remaining


def flag_pc_for_issue(issue, user):
    """An open blocking issue on a PC with no condition shows it as Has issue.
    Afterwards the managed restriction of the PCs it concerns is recomputed
    (e.g. an equipment report on a required component)."""
    try:
        return _flag_pc_for_issue(issue, user)
    finally:
        refresh_pcs_for_issue(issue, user)


def _flag_pc_for_issue(issue, user):
    if not (issue.pc_id and issue.blocks_pc_use and issue.is_active):
        return False
    with transaction.atomic():
        pc = PC.objects.select_for_update().select_related('lab').get(pk=issue.pc_id)
        if pc.condition and not pc.condition_reason.startswith(_sync_prefix()):
            return False
        pc.condition, pc.condition_reason = 'issue', issue.title
        pc.condition_set_at, pc.condition_set_by, pc.condition_issue = timezone.now(), user, issue
        pc.save(update_fields=['condition', 'condition_reason', 'condition_set_at', 'condition_set_by',
                               'condition_issue'])
        _activity(user, pc, 'pc_condition', f'{pc.pc_id} ({pc.lab.name}) set to Has issue (blocks use) by '
                                            f'{user.display_name}: issue "{issue.title}" logged in Manage Issues')
    return True
