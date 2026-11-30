"""PC lifecycle: Deactivate (temporary), Retire (permanent), Reactivate, Delete.

One place for the rules, used by the single-PC confirm modals and the bulk
actions on PC Power Status:

  Deactivate  lifecycle -> 'inactive'. Equipment STAYS linked. The PC is
              hidden from PC Power Status / Manage Labs counts and excluded
              from reservation capacity, check-in, walk-in capacity, Override
              / Manual Unlock pickers and agent login (labs.pc_state.usable).
  Retire      lifecycle -> 'retired', same exclusions, and ALL linked
              equipment is unlinked in the same transaction: each item stays
              in its lab with no PC, condition and status unchanged, open
              issues stay on the item, and an AssetMovement row records
              "Allocated to <PC> until <date> (PC retired)". Required-component
              rules stop applying to a retired PC (labs.pc_restrictions).
  Reactivate  lifecycle -> 'active'. Never re-links equipment.
  Delete      only when the PC has NO history at all (history_counts()).
              Linked equipment is unlinked first, the same way as Retire.

Reservations are never changed: they book the room by quantity and PCs are
picked at check-in (scheduling.allocation), so taking a PC out of service
only lowers how many PCs people can sit at.

A PC with a session in progress is refused for every action until the
session ends or is force-released. Admin may act on any lab, a Lab In-Charge
only on their own lab (checked here, so URL tampering is refused too).
Every action and every equipment unlink is written to the activity log.
"""
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

ACTIONS = ('deactivate', 'retire', 'reactivate', 'delete')
ACTION_LABELS = {'deactivate': 'Deactivate', 'retire': 'Retire', 'reactivate': 'Reactivate', 'delete': 'Delete'}
# Activity-log actions written BY this module: they describe the PC's
# lifecycle, not its use, so they never count as history that blocks Delete.
LIFECYCLE_LOG_ACTIONS = ('pc_deactivate', 'pc_retire', 'pc_reactivate', 'pc_delete', 'equipment_unlink')

# (key, singular, plural) in the order the blocked-delete sentence lists them.
HISTORY_LABELS = [
    ('reservations', 'past reservation', 'past reservations'),
    ('attendance', 'attendance record', 'attendance records'),
    ('activity', 'PC activity record', 'PC activity records'),
    ('activity_log', 'activity log entry', 'activity log entries'),
    ('agent_events', 'agent event', 'agent events'),
    ('issues', 'issue report', 'issue reports'),
    ('maintenance', 'maintenance record', 'maintenance records'),
    ('movements', 'equipment history record', 'equipment history records'),
]


# --------------------------------------------------------------------------- permissions
def can_manage(user, pc):
    """Admin: any lab. Lab In-Charge: only their own lab. Nobody else."""
    role = getattr(user, 'role', None)
    if role == 'admin':
        return True
    return role == 'incharge' and bool(user.assigned_lab_id) and user.assigned_lab_id == pc.lab_id


def check_permission(user, pc):
    if not can_manage(user, pc):
        raise PermissionDenied('You can only manage PCs in your own laboratory.')


# --------------------------------------------------------------------------- facts
def in_use_reason(pc):
    """'' if no session is in progress on the PC, else why it must wait."""
    if pc.status == 'in_use' or pc.current_user_id or pc.current_session_id or pc.current_guest_name:
        return (f'{pc.pc_id} is in use right now (a session is in progress). Wait until the session ends, '
                'or release it first (Force Release on PC Power Status for a stuck session).')
    return ''


def history_counts_for(pc_ids):
    """{pc_pk: {key: count}} for every key in HISTORY_LABELS (a few queries
    for a whole page of PCs). Anything > 0 means the PC has history."""
    from django.db.models import Count, Q
    from accounts.models import ActivityLog
    from cloud_sync.models import AgentEvent
    from issues.models import Issue
    from labs.models import AssetMovement, MaintenanceLog, PCActivityLog
    from scheduling.models import SessionCheckIn, SessionPCAllocation

    ids = [pk for pk in dict.fromkeys(pc_ids) if pk]
    out = {pk: {key: 0 for key, _s, _p in HISTORY_LABELS} for pk in ids}
    if not ids:
        return out

    def add(key, rows):
        for pc_id, n in rows:
            if pc_id in out:
                out[pc_id][key] += n

    def grouped(qs, field='pc_id'):
        return qs.filter(**{f'{field}__in': ids}).values_list(field).annotate(n=Count('pk')).order_by()

    add('reservations', grouped(SessionPCAllocation.objects))
    add('attendance', grouped(SessionCheckIn.objects))
    add('activity', grouped(PCActivityLog.objects))
    add('activity_log', grouped(ActivityLog.objects.exclude(action__in=LIFECYCLE_LOG_ACTIONS)))
    add('agent_events', grouped(AgentEvent.objects))
    add('issues', grouped(Issue.objects))
    add('maintenance', grouped(MaintenanceLog.objects))
    # Equipment allocation history (transfers to/from this PC, replacements,
    # and the unlink rows Retire writes) all count.
    moves = AssetMovement.objects.filter(Q(from_pc_id__in=ids) | Q(to_pc_id__in=ids))
    for from_pc, to_pc in moves.values_list('from_pc_id', 'to_pc_id'):
        for pc_id in {from_pc, to_pc}:
            if pc_id in out:
                out[pc_id]['movements'] += 1
    return out


def history_counts(pc):
    return history_counts_for([pc.pk])[pc.pk]


def has_history(counts):
    return any(counts.values())


def _join(parts):
    if len(parts) <= 1:
        return ''.join(parts)
    return ', '.join(parts[:-1]) + ' and ' + parts[-1]


def history_phrase(counts):
    """'15 past reservations and 120 attendance records' (non-zero kinds only)."""
    parts = [f'{counts[key]} {singular if counts[key] == 1 else plural}'
             for key, singular, plural in HISTORY_LABELS if counts.get(key)]
    return _join(parts)


def delete_block_sentence(pc, counts):
    """One clear sentence, or '' when the PC may be deleted."""
    if not has_history(counts):
        return ''
    return f"{pc.pc_id} has {history_phrase(counts)}, so it can't be deleted."


def linked_equipment(pc):
    from labs.models import InventoryItem
    return list(InventoryItem.objects.filter(assigned_pc=pc).select_related('lab').order_by('asset_type', 'name', 'pk'))


def action_error(pc, action, counts=None):
    """'' if `action` is allowed on `pc` right now, else the reason."""
    if action not in ACTIONS:
        return 'Unknown action.'
    if action == 'deactivate' and pc.lifecycle != 'active':
        return f'{pc.pc_id} is already {pc.get_lifecycle_display().lower()}.'
    if action == 'retire' and pc.lifecycle == 'retired':
        return f'{pc.pc_id} is already retired.'
    if action == 'reactivate' and pc.lifecycle == 'active':
        return f'{pc.pc_id} is already active.'
    busy = in_use_reason(pc)
    if busy:
        return busy
    if action == 'delete':
        return delete_block_sentence(pc, counts if counts is not None else history_counts(pc))
    return ''


# --------------------------------------------------------------------------- actions
def _log(actor, action, pc, details, keep_pc_link=True):
    from accounts.models import ActivityLog
    ActivityLog.objects.create(
        actor=actor, action=action, pc=pc if keep_pc_link else None,
        target_identifier=f'{pc.pc_id} ({pc.lab.name})'[:150], details=details[:2000],
    )


def _unlink_equipment(pc, actor, why):
    """Unlink every item from `pc` (already locked): same lab, no PC, condition
    and status untouched, one AssetMovement + one activity-log entry each.
    The movement's reason carries the PC's name as text, so it survives a
    later delete of the PC. Returns the items."""
    from labs.models import AssetMovement, InventoryItem
    today = timezone.localdate()
    items = list(InventoryItem.objects.select_for_update().select_related('lab')
                 .filter(assigned_pc=pc).order_by('pk'))
    for item in items:
        AssetMovement.objects.create(
            asset=item, kind='transfer', moved_on=today, from_lab=item.lab, from_pc=pc,
            to_lab=item.lab, to_pc=None,
            reason=f'Allocated to {pc.pc_id} until {today:%Y-%m-%d} (PC {why})',
            actor=actor, resulting_status=item.status, resulting_condition=item.condition,
        )
        item.assigned_pc = None
        item.save(update_fields=['assigned_pc', 'updated_at'])
        _log(actor, 'equipment_unlink', pc,
             f'"{item}" unlinked from {pc.pc_id} ({pc.lab.name}) because the PC was {why}. '
             f'It stays in {item.lab.name} with no PC (condition {item.get_condition_display()}, '
             f'status {item.get_status_display()} unchanged).',
             keep_pc_link=why != 'deleted')
    return items


def _set_lifecycle(pc, actor, value, reason):
    pc.lifecycle = value
    pc.lifecycle_changed_at = timezone.now()
    pc.lifecycle_changed_by = actor
    pc.lifecycle_reason = (reason or '').strip()[:255]
    pc.save(update_fields=['lifecycle', 'lifecycle_changed_at', 'lifecycle_changed_by', 'lifecycle_reason'])


def perform(pc_pk, action, actor, reason=''):
    """Run one action on one PC, atomically, re-checking everything under a
    row lock. Returns (pc_label, message, unlinked_items). Raises
    PermissionDenied / ValidationError when refused (nothing changed)."""
    from labs.models import PC
    from labs.pc_restrictions import refresh_pcs
    reason = (reason or '').strip()
    with transaction.atomic():
        pc = PC.objects.select_for_update().select_related('lab').filter(pk=pc_pk).first()
        if pc is None:
            raise ValidationError('That PC no longer exists.')
        check_permission(actor, pc)
        error = action_error(pc, action)
        if error:
            raise ValidationError(error)
        note = f' Reason: {reason}' if reason else ''
        who = actor.display_name if actor else 'System'
        unlinked = []
        if action == 'deactivate':
            _set_lifecycle(pc, actor, 'inactive', reason)
            n = pc.assets.count()
            _log(actor, 'pc_deactivate', pc,
                 f'{pc.pc_id} ({pc.lab.name}) deactivated by {who}; {n} linked equipment item'
                 f'{"s" if n != 1 else ""} stay linked.{note}')
            message = f'{pc.pc_id} deactivated. It is hidden from counts and can\'t be used until reactivated.'
        elif action == 'retire':
            unlinked = _unlink_equipment(pc, actor, 'retired')
            _set_lifecycle(pc, actor, 'retired', reason)
            refresh_pcs([pc.pk], actor)          # required-component rules no longer apply
            _log(actor, 'pc_retire', pc,
                 f'{pc.pc_id} ({pc.lab.name}) retired by {who}; {len(unlinked)} equipment item'
                 f'{"s" if len(unlinked) != 1 else ""} unlinked and kept in {pc.lab.name} with no PC.{note}')
            message = (f'{pc.pc_id} retired. {len(unlinked)} equipment item{"s" if len(unlinked) != 1 else ""} '
                       f'now in {pc.lab.name} with no PC.')
        elif action == 'reactivate':
            was = pc.get_lifecycle_display().lower()
            _set_lifecycle(pc, actor, 'active', reason)
            refresh_pcs([pc.pk], actor)          # restrictions apply again (equipment is not re-linked)
            _log(actor, 'pc_reactivate', pc,
                 f'{pc.pc_id} ({pc.lab.name}) reactivated by {who} (was {was}). '
                 f'{"Equipment was not re-linked." if was == "retired" else ""}{note}'.strip())
            message = f'{pc.pc_id} reactivated.'
            if was == 'retired':
                message += ' Its old equipment was not re-linked: assign equipment to it in Inventory.'
        else:  # delete
            unlinked = _unlink_equipment(pc, actor, 'deleted')
            label, lab_name = pc.pc_id, pc.lab.name
            _log(actor, 'pc_delete', pc,
                 f'{label} ({lab_name}) deleted by {who} (it had no history); {len(unlinked)} equipment item'
                 f'{"s" if len(unlinked) != 1 else ""} unlinked and kept in {lab_name} with no PC.{note}',
                 keep_pc_link=False)
            pc.delete()
            message = f'PC "{label}" deleted.'
            if unlinked:
                message += f' {len(unlinked)} equipment item{"s" if len(unlinked) != 1 else ""} now in {lab_name} with no PC.'
        return pc.pc_id, message, unlinked


def perform_bulk(pc_pks, action, actor, reason=''):
    """Each PC on its own (one failure never undoes another). Returns
    (done_messages, skipped) where skipped = [(pc_label, why), ...]."""
    from labs.models import PC
    done, skipped = [], []
    labels = dict(PC.objects.filter(pk__in=pc_pks).values_list('pk', 'pc_id'))
    for pk in pc_pks:
        if pk not in labels:
            continue
        try:
            done.append(perform(pk, action, actor, reason)[1])
        except PermissionDenied:
            skipped.append((labels[pk], 'not in your laboratory'))
        except ValidationError as exc:
            skipped.append((labels[pk], ' '.join(exc.messages)))
    return done, skipped
