"""Phase 2 inventory workflows: physical inspection, transfer, replacement.

Every workflow runs in one transaction with the rows it changes locked
(select_for_update), validates again under the lock, and raises
django.core.exceptions.ValidationError with a plain message on refusal.
History rows (AssetInspection / AssetMovement) are only ever added.
"""
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from labs.models import PC, AssetInspection, AssetMovement, InventoryItem

# A second identical submit this soon after the first is a retry, not a new inspection.
RETRY_WINDOW = timedelta(minutes=2)
SERVICEABLE = ('good', 'fair')


def _user_may_manage(user, lab_id):
    return user.role == 'admin' or (user.role == 'incharge' and user.assigned_lab_id and user.assigned_lab_id == lab_id)


def _assignment_clash(pc, asset):
    """One active asset of each tracked type per workstation."""
    if not asset.is_tracked:
        return ''
    other = (InventoryItem.objects.filter(assigned_pc=pc, asset_type=asset.asset_type)
             .exclude(status__in=InventoryItem.INACTIVE_STATUSES).exclude(pk=asset.pk).first())
    if other:
        return (f'{pc.pc_id} already has a {other.get_asset_type_display().lower()}: "{other}". '
                f'Use Replace to swap them, or move that one first.')
    return ''


def _lock_pcs(*pc_ids):
    """Lock workstations first (project lock order: PC, log, item), by pk."""
    return {pc.pk: pc for pc in PC.objects.select_for_update().select_related('lab')
            .filter(pk__in=[pk for pk in pc_ids if pk]).order_by('pk')}


# --------------------------------------------------------------------------- retirement
def retire_asset(asset, user, reason=''):
    """Retire one asset. Returns (item, changed).

    The record and all its history stay; it is never deleted or reused. If it
    was assigned, it is taken off its workstation and that move is recorded
    (AssetMovement from the PC to no PC), which keeps the equipment-to-PC
    relationship in history. When it is a required component, that PC stays
    restricted until a serviceable replacement of the same type is assigned
    (labs.pc_restrictions); nothing here touches the automatic PC status.
    Retiring twice is a no-op (a retry), not an error.
    """
    reason = (reason or '').strip()
    with transaction.atomic():
        pc_id = InventoryItem.objects.filter(pk=asset.pk).values_list('assigned_pc_id', flat=True).get()
        pcs = _lock_pcs(pc_id)
        item = InventoryItem.objects.select_for_update().select_related('lab').get(pk=asset.pk)
        if not _user_may_manage(user, item.lab_id):
            raise ValidationError('You can only manage equipment in your own laboratory.')
        if item.status == 'retired':
            return item, False
        if item.status == 'disposed':
            raise ValidationError('Disposed equipment can\'t be retired.')
        if item.assigned_pc_id != pc_id:
            raise ValidationError('This equipment was just moved. Refresh the page and try again.')
        item.status = 'retired'
        item.retired_at, item.retired_by = timezone.now(), user
        item.retirement_reason = reason[:255]
        fields = ['status', 'retired_at', 'retired_by', 'retirement_reason', 'updated_at']
        pc = pcs.get(pc_id)
        if pc is not None:
            AssetMovement.objects.create(
                asset=item, kind='transfer', moved_on=timezone.localdate(), from_lab=item.lab, from_pc=pc,
                to_lab=item.lab, to_pc=None, reason=f'Retired: {reason}' if reason else 'Retired',
                actor=user, resulting_status='retired', resulting_condition=item.condition)
            item.assigned_pc = None
            fields.append('assigned_pc')
        item.save(update_fields=fields)
        from labs.pc_restrictions import refresh_pcs
        refresh_pcs([pc_id], user)
    return item, True


# --------------------------------------------------------------------------- inspection
def record_inspection(asset, user, inspected_on, located, observed_condition='', findings=''):
    """Returns (inspection, created). Found -> condition / last checked updated
    (Missing is reversed). Not found -> Missing + one linked discrepancy
    report (an open one is reused, never duplicated)."""
    from issues.models import Issue
    findings = (findings or '').strip()
    if inspected_on > timezone.localdate():
        raise ValidationError("The inspection date can't be in the future.")
    if located and observed_condition not in dict(InventoryItem.CONDITION):
        raise ValidationError('Choose the condition you observed.')
    if not located and not findings:
        raise ValidationError('Describe where you looked and what is missing.')

    new_issue = None
    with transaction.atomic():
        pc_id = InventoryItem.objects.filter(pk=asset.pk).values_list('assigned_pc_id', flat=True).get()
        _lock_pcs(pc_id)
        item = InventoryItem.objects.select_for_update().select_related('lab', 'assigned_pc').get(pk=asset.pk)
        if not item.is_active:
            raise ValidationError(f'{item.get_status_display()} equipment is not inspected.')
        if not _user_may_manage(user, item.lab_id):
            raise ValidationError('You can only inspect equipment in your own laboratory.')
        retry = item.inspections.filter(
            inspector=user, inspected_on=inspected_on, located=located,
            observed_condition=observed_condition if located else '', findings=findings,
            created_at__gte=timezone.now() - RETRY_WINDOW,
        ).first()
        if retry:
            return retry, False

        previous_status, previous_condition = item.status, item.condition
        fields = ['status', 'condition', 'needs_inspection', 'last_checked', 'updated_at']
        discrepancy = None
        if located:
            item.condition = observed_condition
            item.needs_inspection = False
            if not item.last_checked or inspected_on >= item.last_checked:
                item.last_checked = inspected_on
            if item.status == 'missing':
                # Finding a missing item resolves only its inspection
                # discrepancy reports, not unrelated repair/PC issues.
                for issue in Issue.objects.select_for_update().filter(asset=item, inspections__isnull=False) \
                        .active().distinct():
                    issue.status = 'resolved'
                    issue.resolved_at = timezone.now()
                    issue.resolution_notes = (issue.resolution_notes + '\n' if issue.resolution_notes else '') + (
                        f'Found during the inspection on {inspected_on:%b %d, %Y} by {user.display_name}.')
                    issue.save(update_fields=['status', 'resolved_at', 'resolution_notes', 'archived_at', 'archived_by'])
                if item.maintenance_logs.filter(completed=False).exists() or observed_condition == 'damaged':
                    item.status = 'under_maintenance'
                elif item.linked_issues.active().exists():
                    item.status = 'has_issue'
                else:
                    item.status = 'in_service'
            elif item.status == 'in_service':
                # Inspection alone cannot close any issue or maintenance.
                if item.maintenance_logs.filter(completed=False).exists() or observed_condition == 'damaged':
                    item.status = 'under_maintenance'
                elif item.linked_issues.active().exists():
                    item.status = 'has_issue'
        else:
            item.status = 'missing'
            discrepancy = (Issue.objects.select_for_update()
                           .filter(asset=item, inspections__isnull=False).active()
                           .order_by('-created_at').first())
            if discrepancy is None:
                where = item.assigned_pc.pc_id if item.assigned_pc else 'no workstation'
                discrepancy = Issue.objects.create(
                    lab=item.lab, pc=item.assigned_pc, reported_by=user, asset=item, issue_type='other',
                    priority='high',
                    title=f'Missing equipment: {item}'[:200],
                    description=(f'Not located during the physical inspection on {inspected_on:%b %d, %Y} '
                                 f'({item.lab.name}, {where}).\n\nFindings: {findings}'),
                )
                new_issue = discrepancy
        item.save(update_fields=fields)
        inspection = AssetInspection.objects.create(
            asset=item, inspected_on=inspected_on, inspector=user, located=located,
            observed_condition=observed_condition if located else '', findings=findings,
            previous_status=previous_status, resulting_status=item.status,
            previous_condition=previous_condition, discrepancy_issue=discrepancy,
        )
        if new_issue is not None:
            from notifications import services as notify_service
            transaction.on_commit(lambda: notify_service.notify_issue_reported(new_issue))
        # Missing / found again changes whether its workstation can be used.
        from labs.pc_restrictions import refresh_pcs
        refresh_pcs([item.assigned_pc_id], user)
    return inspection, True


# --------------------------------------------------------------------------- transfer
def transfer_asset(asset, user, to_lab, to_pc, moved_on, reason):
    reason = (reason or '').strip()
    if not reason:
        raise ValidationError('Give a reason for the transfer.')
    if moved_on > timezone.localdate():
        raise ValidationError("The transfer date can't be in the future.")
    if to_pc is not None and to_pc.lab_id != to_lab.pk:
        raise ValidationError(f'{to_pc.pc_id} is in {to_pc.lab.name}, not in {to_lab.name}.')
    with transaction.atomic():
        current_pc_id = InventoryItem.objects.filter(pk=asset.pk).values_list('assigned_pc_id', flat=True).get()
        _lock_pcs(current_pc_id, to_pc.pk if to_pc is not None else None)
        item = InventoryItem.objects.select_for_update().select_related('lab', 'assigned_pc', 'custodian').get(pk=asset.pk)
        if item.assigned_pc_id != current_pc_id:
            raise ValidationError('This equipment was just moved. Refresh the page and try again.')
        if not _user_may_manage(user, item.lab_id) or not _user_may_manage(user, to_lab.pk):
            raise ValidationError('A Lab In-Charge can only move equipment within their own laboratory.')
        if not item.is_active:
            raise ValidationError(f'{item.get_status_display()} equipment can\'t be transferred.')
        if item.status == 'missing':
            raise ValidationError('Missing equipment can\'t be transferred. Record an inspection that finds it first.')
        if item.lab_id == to_lab.pk and item.assigned_pc_id == (to_pc.pk if to_pc else None):
            raise ValidationError('That is where it already is.')
        if to_pc is not None:
            pc = PC.objects.select_for_update().get(pk=to_pc.pk)
            clash = _assignment_clash(pc, item)
            if clash:
                raise ValidationError(clash)
        from_lab, from_pc = item.lab, item.assigned_pc
        fields = ['lab', 'assigned_pc', 'updated_at']
        if item.lab_id != to_lab.pk and item.custodian and item.custodian.role == 'incharge':
            # The old lab's In-Charge is no longer responsible: the new lab's one is (or nobody yet).
            from django.contrib.auth import get_user_model
            item.custodian = get_user_model().objects.filter(
                role='incharge', assigned_lab=to_lab, is_active=True).order_by('pk').first()
            fields.append('custodian')
        item.lab, item.assigned_pc = to_lab, to_pc
        item.save(update_fields=fields)
        movement = AssetMovement.objects.create(
            asset=item, kind='transfer', moved_on=moved_on, from_lab=from_lab, from_pc=from_pc,
            to_lab=to_lab, to_pc=to_pc, reason=reason, actor=user,
            resulting_status=item.status, resulting_condition=item.condition,
        )
        # Both workstations: the old one may lose a required component, the
        # new one may gain the serviceable replacement it was waiting for.
        from labs.pc_restrictions import refresh_pcs
        refresh_pcs([from_pc.pk if from_pc else None, to_pc.pk if to_pc else None], user)
        return movement
