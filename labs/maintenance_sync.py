"""Shared helpers for Inventory -> Maintenance -> PC synchronization.

Existing PC Condition and Maintenance Logs already use the same InventoryItem
record. Never update PC.status (ping/session derived) here.
"""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from labs.models import InventoryItem, MaintenanceLog, PC


@transaction.atomic
def ensure_active_maintenance(item, user, reason=''):
    """Reuse an in-progress log or start one scheduled log; never duplicate it.

    Refused when the item is already Under maintenance with an active log.
    Only a required component (labs.pc_restrictions) restricts its PC.

    This helper is called only for the Under Maintenance transition. It uses
    existing start_maintenance(), which sets the asset and linked PC statuses.
    """
    from labs.maintenance_workflows import start_maintenance
    # Match the project lock order (PC -> maintenance log -> inventory item).
    pc_id = InventoryItem.objects.filter(pk=item.pk).values_list('assigned_pc_id', flat=True).get()
    if pc_id:
        PC.objects.select_for_update().get(pk=pc_id)
    item = InventoryItem.objects.select_for_update().get(pk=item.pk)
    if item.status in ('retired', 'disposed', 'missing', 'for_disposal'):
        raise ValidationError('This equipment cannot start maintenance in its current lifecycle state.')
    open_logs = (MaintenanceLog.objects.select_for_update()
                 .filter(equipment=item, completed=False).order_by('pk'))
    running = open_logs.filter(started_on__isnull=False).first()
    if running and item.status == 'under_maintenance':
        # Duplicate "Under maintenance" (a repeated or concurrent submit): the
        # item row is locked, so the second request always sees the first.
        raise ValidationError(f'"{item}" is already Under maintenance (maintenance #{running.pk} is in '
                              'progress). Complete it in Maintenance Logs first.')
    from labs.pc_restrictions import is_required
    workstation = item.assigned_pc if is_required(item.asset_type) else None
    if running:
        # A pre-existing standalone equipment log may lack a workstation link.
        # Its active state is still visible through the shared PC sync below.
        log = running
    else:
        # One scheduled record is reused instead of creating a duplicate.
        log = open_logs.filter(started_on__isnull=True).first()
        if log is None:
            log = MaintenanceLog.objects.create(
                equipment=item, pc=workstation,
                maintenance_date=timezone.localdate(),
                problem=(reason or 'Maintenance started from Inventory'),
                notes='Created automatically from Inventory status update.',
            )
        if not log.pc_id and workstation is not None:
            log.pc = workstation
            log.save(update_fields=['pc'])
        log = start_maintenance(log, user)
    from labs.inventory_pc_sync import sync_pc_for_equipment
    sync_pc_for_equipment(item, user)
    return log


def reflect_open_issues(item):
    """After a restriction on `item` ends (maintenance completed, a repair
    recorded): an item that would read In service but still has unresolved
    issues linked to it shows Has issue instead, until the last of them is
    resolved (issues.views._refresh_linked_asset_after_resolution then puts
    it back In service). Under maintenance, Missing, disposal and
    retirement states are never overridden, and the physical condition is
    never changed here. Returns True if the status changed."""
    from issues.models import Issue
    if item is None or item.status != 'in_service':
        return False
    if not Issue.objects.active().filter(asset_id=item.pk).exists():
        return False
    item.status = 'has_issue'
    InventoryItem.objects.filter(pk=item.pk, status='in_service').update(status='has_issue')
    return True


@transaction.atomic
def update_equipment_to_service(item, user):
    """Validate that returning one equipment to service cannot hide blockers."""
    from issues.models import Issue
    item = InventoryItem.objects.select_for_update().get(pk=item.pk)
    if Issue.objects.active().filter(asset=item).exists():
        raise ValidationError('Resolve all linked equipment issues first.')
    if MaintenanceLog.objects.filter(equipment=item, completed=False,
                                     started_on__isnull=False).exists():
        raise ValidationError('Complete active maintenance before marking In Service.')
    if item.condition == 'damaged':
        raise ValidationError('Damaged equipment requires a recorded repair outcome.')
    return item


def sync_after_completion(pc, item, log, actor, outcome):
    """Finalize linked workstations after a Maintenance Log outcome.

    Called inside complete_maintenance's transaction, after inventory status
    and assignment have been persisted, and BEFORE the maintenance's own PC
    restriction is released (labs.maintenance_workflows).

    For disposal  -> the item left its workstation: an open blocking report
                     asks staff to confirm the workstation (kept as before).
    Replaced      -> the item was retired and taken off its workstation; the
                     PC stays restricted by the retirement rule until a valid
                     replacement is assigned (labs.pc_restrictions), so no
                     report is created that would later need auto-resolving.
    Then every managed restriction of the PCs involved is recomputed; owned
    restrictions are left for their own workflow. PC.status is never touched.
    """
    from issues.models import Issue
    from labs.pc_restrictions import refresh_pcs

    removed_from = None
    if item is not None:
        last = item.movements.order_by('-moved_on', '-created_at', '-pk').first()
        if last is not None and last.from_pc_id and last.to_pc_id is None and outcome in ('replaced', 'for_disposal'):
            removed_from = last.from_pc
    from labs.pc_restrictions import is_required
    if (outcome == 'for_disposal' and removed_from is not None
            and (is_required(item.asset_type) or (pc is not None and pc.pk == removed_from.pk))):
        title = 'Equipment removed for disposal'
        exists = (Issue.objects.active()
                  .filter(pc_id=removed_from.pk, asset_id=item.pk, title=title).exists())
        if not exists:
            Issue.objects.create(
                lab=removed_from.lab, pc=removed_from, asset=item, title=title,
                description=(f'{item} was removed from {removed_from.pc_id} after maintenance '
                             f'#{log.pk}. Confirm replacement or safe workstation '
                             'configuration before closing this issue.'),
                issue_type='hardware', priority='high',
                reported_by=actor, status='open', blocks_pc_use=True,
            )
    refresh_pcs([pc.pk if pc is not None else None,
                 removed_from.pk if removed_from is not None else None,
                 item.assigned_pc_id if item is not None else None], actor)
