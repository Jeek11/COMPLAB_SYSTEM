"""Phase 3 inventory: start and complete maintenance (Phase 4: the PC restriction).

Start  -> the asset goes Under maintenance. When the maintenance was recorded
          for a PC (PC Condition: the affected equipment, or the whole
          workstation) or the asset is the System unit of a PC, that PC's
          Condition becomes Under maintenance, so nobody can be allocated or
          check in to it.
Complete requires an OUTCOME; nothing is assumed serviceable:
  Fixed         -> condition after repair (Good / Fair) and In service, unless
                   another maintenance on the same item is still in progress
  Not fixed     -> stays Under maintenance, condition Damaged
  Replaced      -> Retired (it was replaced by another item); taken off its
                   workstation, the move kept in its history
  For disposal  -> For disposal (Phase 5 finishes the disposal); taken off
                   its workstation, the move kept in its history
A linked report is resolved only when the person completing asks for it, and
the PC goes back to service only when asked (labs.pc_condition rules).
Each step runs in one transaction. Lock order everywhere: PC, log, item.
"""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from labs.models import PC, AssetMovement, InventoryItem, MaintenanceLog

SERVICEABLE = ('good', 'fair')


def _may_manage(user, lab_id):
    return user.role == 'admin' or (user.role == 'incharge' and user.assigned_lab_id and user.assigned_lab_id == lab_id)


def _pc_id_for(log):
    """The workstation this maintenance restricts, read before locking: the
    PC it was recorded for, else the PC of the equipment when that equipment
    is a required component (system unit, monitor, keyboard, mouse:
    labs.pc_restrictions). Optional equipment never restricts the whole PC."""
    if log.pc_id:
        return log.pc_id
    if log.equipment_id:
        from labs.pc_restrictions import is_required
        unit = InventoryItem.objects.filter(pk=log.equipment_id).values('asset_type', 'assigned_pc_id').first()
        if unit and is_required(unit['asset_type']) and unit['assigned_pc_id']:
            return unit['assigned_pc_id']
        return None
    return log.pc_id


def _lock(log):
    """(pc or None, log, item or None), locked in the fixed order."""
    pc_id = _pc_id_for(MaintenanceLog.objects.get(pk=log.pk))
    pc = PC.objects.select_for_update().select_related('lab').get(pk=pc_id) if pc_id else None
    log = MaintenanceLog.objects.select_for_update().get(pk=log.pk)
    item = None
    if log.equipment_id:
        item = InventoryItem.objects.select_for_update().select_related('lab', 'assigned_pc').get(pk=log.equipment_id)
    return pc, log, item


def _lab_id(log, item, pc):
    if item is not None:
        return item.lab_id
    return pc.lab_id if pc is not None else (log.pc.lab_id if log.pc_id else None)


def restrict_pc(pc, user, log, reason=''):
    """PC Condition -> Under maintenance for this maintenance (PC already locked).

    Takes over a managed restriction, or one owned by a maintenance that is
    already completed (a follow-up after "Not fixed"), so that the follow-up's
    completion can release it. Never replaces an active maintenance owner, or
    a restriction owned by an issue / staff decision."""
    from labs.inventory_pc_sync import SYNC_PREFIX
    if pc.condition == 'maintenance' and pc.condition_maintenance_id:
        if pc.condition_maintenance_id == log.pk or not MaintenanceLog.objects.filter(
                pk=pc.condition_maintenance_id, completed=True).exists():
            return False
    # An independent manual PC restriction must not be overwritten by a
    # maintenance operation on one assigned asset. The active log remains
    # authoritative and blocks PC usability until completion.
    elif pc.condition and not pc.condition_reason.startswith(SYNC_PREFIX):
        return False
    pc.condition = 'maintenance'
    pc.condition_reason = (reason or log.problem or f'Maintenance #{log.pk}')[:2000]
    pc.condition_set_at, pc.condition_set_by = timezone.now(), user
    pc.condition_maintenance = log
    pc.save(update_fields=['condition', 'condition_reason', 'condition_set_at', 'condition_set_by',
                           'condition_maintenance'])
    return True


def start_maintenance(log, user, started_on=None):
    """Returns the log. Starting twice is a no-op (a retry), not an error."""
    started_on = started_on or timezone.localdate()
    if started_on > timezone.localdate():
        raise ValidationError("The start date can't be in the future.")
    with transaction.atomic():
        pc, log, item = _lock(log)
        if not _may_manage(user, _lab_id(log, item, pc)):
            raise ValidationError('You can only manage maintenance in your own laboratory.')
        if log.completed:
            raise ValidationError('This maintenance is already completed.')
        if log.started_on:
            return log
        if item is not None and (not item.is_active or item.status in ('missing', 'for_disposal')):
            raise ValidationError(f'{item.get_status_display()} equipment can\'t go into maintenance.')
        if item is not None:
            # One active maintenance per item: a second start (another
            # scheduled record, a repeated or concurrent request) is refused.
            # The item row is locked above, so concurrent starts serialize.
            running = (MaintenanceLog.objects.filter(equipment=item, completed=False, started_on__isnull=False)
                       .exclude(pk=log.pk).order_by('pk').first())
            if running is not None:
                raise ValidationError(f'"{item}" is already Under maintenance (maintenance #{running.pk} is in '
                                      'progress). Complete it before starting another one.')
        log.started_on, log.started_by = started_on, user
        fields = ['started_on', 'started_by']
        if pc is not None and not log.pc_id:
            log.pc = pc
            fields.append('pc')
        log.save(update_fields=fields)
        if item is not None and item.status != 'under_maintenance':
            item.status = 'under_maintenance'
            item.save(update_fields=['status', 'updated_at'])
        if pc is not None:
            restrict_pc(pc, user, log)
        return log


def _take_off_workstation(item, user, when, reason, log):
    pc = item.assigned_pc
    if pc is None:
        return
    item.assigned_pc = None
    AssetMovement.objects.create(
        asset=item, kind='transfer', moved_on=when, from_lab=item.lab, from_pc=pc, to_lab=item.lab, to_pc=None,
        reason=f'{reason} (maintenance #{log.pk})', actor=user,
        resulting_status=item.status, resulting_condition=item.condition)


def complete_maintenance(log, user, completed_on, outcome, work_performed, resulting_condition='',
                         resolve_issue=False, return_pc=False):
    """Returns (log, notes) where notes are extra messages for the person."""
    work_performed = (work_performed or '').strip()
    if outcome not in dict(MaintenanceLog.OUTCOME):
        raise ValidationError('Choose the outcome.')
    if not work_performed:
        raise ValidationError('Describe the work performed.')
    if completed_on > timezone.localdate():
        raise ValidationError("The completion date can't be in the future.")
    notes = []
    issue_to_notify = None
    with transaction.atomic():
        pc, log, item = _lock(log)
        if item is None and pc is None and log.pc_id:
            pc = PC.objects.select_for_update().get(pk=log.pc_id)
        if outcome == 'fixed' and item is not None and resulting_condition not in SERVICEABLE:
            raise ValidationError('Fixed: choose the condition after the repair (Good or Fair).')
        if item is None and outcome in ('replaced', 'for_disposal'):
            raise ValidationError('Replaced / For disposal need an inventory item; this record has no equipment linked. '
                                  'Choose Fixed or Not fixed.')
        if not _may_manage(user, _lab_id(log, item, pc)):
            raise ValidationError('You can only manage maintenance in your own laboratory.')
        if log.completed:
            raise ValidationError('This maintenance was already recorded as completed.')
        if log.started_on and completed_on < log.started_on:
            raise ValidationError("It can't be completed before it started.")
        log.started_on = log.started_on or completed_on
        log.started_by = log.started_by or user
        log.completed, log.completed_at, log.completed_by = True, timezone.now(), user
        log.outcome, log.completion_notes = outcome, work_performed
        log.save(update_fields=['started_on', 'started_by', 'completed', 'completed_at', 'completed_by',
                                'outcome', 'completion_notes'])

        if item is not None:
            fields = ['status', 'condition', 'updated_at']
            if item.is_active:
                other_open = (MaintenanceLog.objects.filter(equipment=item, completed=False, started_on__isnull=False)
                              .exclude(pk=log.pk).exists())
                if outcome == 'fixed':
                    item.condition = resulting_condition
                    item.last_checked = completed_on
                    fields.append('last_checked')
                    if other_open:
                        item.status = 'under_maintenance'
                        notes.append(f'"{item}" stays Under maintenance: another maintenance on it is still in progress.')
                    elif item.status in ('under_maintenance', 'in_service'):
                        item.status = 'in_service'
                elif outcome == 'not_fixed':
                    item.condition, item.status = 'damaged', 'under_maintenance'
                elif outcome == 'replaced':
                    # Retired first, so the recorded removal says Retired: that
                    # movement is what keeps the PC waiting for a replacement.
                    item.status = 'retired'
                    _take_off_workstation(item, user, completed_on, 'Replaced', log)
                    item.retired_at, item.retired_by = timezone.now(), user
                    item.retirement_reason = f'Replaced (maintenance #{log.pk}): {work_performed}'[:255]
                    fields += ['assigned_pc', 'retired_at', 'retired_by', 'retirement_reason']
                elif outcome == 'for_disposal':
                    _take_off_workstation(item, user, completed_on, 'Marked for disposal', log)
                    item.status = 'for_disposal'
                    fields.append('assigned_pc')
                item.save(update_fields=fields)
            else:
                notes.append(f'"{item}" is {item.get_status_display()}, so its status was left as it is.')

        issue = log.issue
        if resolve_issue and issue is not None and issue.is_active:
            issue.status, issue.resolved_at = 'resolved', timezone.now()
            issue.resolution_notes = (issue.resolution_notes + '\n' if issue.resolution_notes else '') + (
                f'Maintenance #{log.pk} completed ({log.get_outcome_display()}): {work_performed}')
            issue.save(update_fields=['status', 'resolved_at', 'resolution_notes', 'archived_at', 'archived_by'])
            issue_to_notify = issue
            notes.append('The linked report was marked Resolved.')

        # Maintenance done but other reports on the item still unresolved: it
        # shows Has issue (not In service) until the last one is resolved.
        if item is not None and item.is_active:
            from labs.maintenance_sync import reflect_open_issues
            if reflect_open_issues(item):
                notes.append(f'"{item}" shows Has issue: it still has unresolved reported issues.')

        # THREE_WAY_MAINTENANCE_SYNC_V1: record follow-up reports and recalculate
        # managed restrictions of the linked PCs first (owned ones are left alone).
        from labs.maintenance_sync import sync_after_completion
        sync_after_completion(pc, item, log, user, outcome)

        # The PC restriction this maintenance owns is released automatically
        # (there is no manual "Return to service"): cleared only when NO
        # blocker is left on the PC (other maintenance, blocking / equipment
        # issues, unavailable or retired required components); otherwise it
        # becomes a managed restriction naming what remains, which clears
        # itself later. Restrictions owned by anything else are never touched.
        # `return_pc` is still accepted for older callers; it is not needed.
        if pc is not None:
            from labs.pc_restrictions import CONDITION_FIELDS
            pc.refresh_from_db(fields=CONDITION_FIELDS)   # the sync above may have updated it
            owned = pc.condition == 'maintenance' and pc.condition_maintenance_id == log.pk
            owned_by_resolved_issue = (pc.condition == 'issue' and issue is not None
                                       and pc.condition_issue_id == issue.pk and issue.status == 'resolved')
            if owned and outcome == 'not_fixed' and item is None:
                # Whole-workstation maintenance, not fixed: keep it restricted.
                notes.append(f'{pc.pc_id} stays Under maintenance: the workstation was not fixed.')
            elif owned or owned_by_resolved_issue:
                from labs.pc_restrictions import release_restriction
                remaining = release_restriction(
                    pc, user, f'Maintenance #{log.pk} completed ({log.get_outcome_display()}): {work_performed}')
                if remaining:
                    notes.append(f'{pc.pc_id} stays restricted: ' + ' '.join(text for _, text in remaining))
                else:
                    notes.append(f'{pc.pc_id} can be used again (nothing else blocks it).')

        from notifications import services as notify_service
        transaction.on_commit(lambda: notify_service.notify_maintenance_completed(log))
        if issue_to_notify is not None:
            transaction.on_commit(lambda: notify_service.notify_issue_resolved(issue_to_notify, actor=user))
    return log, notes
