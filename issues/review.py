"""Report review: Pending confirmation -> Open (confirmed) / Rejected, and
Block / Unblock of a PC for an official issue.

Who may review: an Admin, or the In-Charge of the REPORT'S lab (never another
lab's In-Charge, never an Instructor) — checked here, on the server, for
every action (can_review()).

What a decision changes (only here, inside one transaction, the issue row
locked first, then the PC, then the equipment — the order used everywhere):
  confirm   status Open, confirmed_by/at; then the official-issue effects:
            linked equipment -> Has issue, PC issue indicator (derived from
            confirmed active issues), and the PC is blocked only if the
            reviewer chose "Block this PC?" (default No)
  reject    status Rejected with a required reason; nothing else changes
  unblock   the issue no longer blocks its PC; the PC's restriction is
            recomputed (other blockers, if any, keep it restricted)
A decision on a report that was already decided does nothing (idempotent):
ReviewError says it was already confirmed / rejected.
"""
from django.db import transaction
from django.utils import timezone

from .models import Issue

REJECT_REASON_REQUIRED = 'Enter the reason for rejecting this report (the reporter will see it).'
EQUIPMENT_DECISION_REQUIRED = ('This report names equipment that is not in Inventory. Link it to existing '
                               'equipment, register it as new equipment, or confirm it as a General issue.')


class ReviewError(Exception):
    """A decision that can't be applied; the message is shown to the reviewer."""


def can_review(user, issue):
    """Admin, or the In-Charge of the report's own laboratory."""
    role = getattr(user, 'role', None)
    if role == 'admin':
        return True
    return role == 'incharge' and bool(user.assigned_lab_id) and user.assigned_lab_id == issue.lab_id


def can_register_equipment(user):
    """Registering new Inventory equipment is Admin-only (as Add Equipment)."""
    return getattr(user, 'role', None) == 'admin'


def normalize_name(value):
    """Case- and space-insensitive comparison key for equipment names."""
    return ' '.join(str(value or '').split()).casefold()


def similar_equipment(issue, limit=8):
    """Active Inventory items that look like the typed-in equipment: same lab,
    the report's PC first, then name matches (exact, then contained), then
    same category. Used to suggest "Link to existing" and to warn before
    registering a duplicate."""
    from labs.models import InventoryItem
    items = list(InventoryItem.objects.filter(lab_id=issue.lab_id)
                 .exclude(status__in=InventoryItem.INACTIVE_STATUSES)
                 .select_related('assigned_pc').order_by('name', 'pk'))
    wanted = normalize_name(issue.reported_equipment_name)
    category = issue.reported_equipment_category

    def score(item):
        name = normalize_name(item.name)
        exact = bool(wanted) and name == wanted
        contains = bool(wanted) and (wanted in name or name in wanted)
        return (
            0 if issue.pc_id and item.assigned_pc_id == issue.pc_id else 1,
            0 if exact else (1 if contains else 2),
            0 if category and item.asset_type == category else 1,
        )

    ranked = sorted(items, key=score)
    return [i for i in ranked if score(i)[1] < 2 or (category and i.asset_type == category)][:limit]


def _log(user, issue, action, details):
    from accounts.models import ActivityLog
    ActivityLog.objects.create(actor=user, action=action, target_identifier=f'Issue #{issue.pk}'[:150],
                               pc=issue.pc if issue.pc_id else None, details=details[:2000])


def _locked(issue_pk):
    return Issue.objects.select_for_update().select_related('lab', 'pc', 'asset').get(pk=issue_pk)


def _already(issue):
    if issue.status == 'rejected':
        return 'This report was already rejected.'
    return 'This report was already confirmed.'


def confirm_report(issue_pk, user, *, lab=None, pc=None, kind=None, priority=None, issue_type=None,
                   asset=None, equipment_action='', register_form=None, block_pc=False):
    """Confirm a pending report, with the reviewer's corrections.

    pc / asset / kind / priority / issue_type: corrected values (None keeps).
    equipment_action for typed-in equipment: 'link' (asset), 'register'
    (register_form: a bound, VALID labs.forms.InventoryItemForm; Admin only)
    or 'general'. Returns the confirmed issue; raises ReviewError.
    """
    from labs.models import InventoryItem
    from .forms import equipment_pc_error
    with transaction.atomic():
        issue = _locked(issue_pk)
        if not can_review(user, issue):
            raise ReviewError('Only an Admin or this laboratory\'s In-Charge can review this report.')
        if issue.status != 'pending':
            raise ReviewError(_already(issue))
        changes = []

        def change(field, label, value, shown):
            old = getattr(issue, field)
            if value is not None and value != old:
                old_shown = shown(old)
                setattr(issue, field, value)
                changes.append(f'{label}: {old_shown} -> {shown(value)}')

        if lab is not None and lab.pk != issue.lab_id:
            if getattr(user, 'role', None) != 'admin':
                raise ReviewError('Only an Admin can move a report to another laboratory.')
            change('lab', 'Lab', lab, lambda v: v.name if v else '-')
        if pc is not None or kind == 'general':
            if pc is not None and pc.lab_id != issue.lab_id:
                raise ReviewError(f'{pc.pc_id} is not in {issue.lab.name}.')
            change('pc', 'PC', pc, lambda v: v.pc_id if v else '-')
        if priority:
            change('priority', 'Priority', priority, lambda v: dict(Issue.PRIORITY).get(v, v))
        if issue_type:
            change('issue_type', 'Type', issue_type, lambda v: dict(Issue.TYPE).get(v, v))
        if kind in ('equipment', 'general'):
            change('issue_kind', 'Kind', kind, lambda v: dict(Issue.KIND).get(v, v))

        if issue.issue_kind == 'general':
            # Not equipment-related: no Inventory item, no typed-in equipment.
            if issue.asset_id:
                changes.append(f'Equipment: {issue.asset} -> -')
            issue.asset = None
        elif equipment_action == 'general':
            issue.issue_kind = 'general'
            issue.asset = None
            changes.append('Kind: Equipment -> General (equipment not in Inventory)')
        elif equipment_action == 'register':
            if not can_register_equipment(user):
                raise ReviewError('Only an Admin can register new equipment. Link existing equipment or '
                                  'confirm it as a General issue.')
            if register_form is None or not register_form.is_valid():
                raise ReviewError('Fix the new equipment details below before confirming.')
            item = register_form.save(commit=False)
            if item.lab_id != issue.lab_id:
                raise ReviewError('New equipment must be registered in the report\'s laboratory.')
            item.status = 'in_service'          # becomes Has issue below, with the confirmed issue
            item.save()
            from labs.inventory_log import log_inventory
            from labs.inventory_pc_sync import sync_pc_for_equipment
            log_inventory(user, 'inventory_add', item, extra=f'registered from issue report #{issue.pk}')
            sync_pc_for_equipment(item, user)
            issue.asset = item
            if item.assigned_pc_id and not issue.pc_id:
                issue.pc_id = item.assigned_pc_id
            changes.append(f'Equipment registered in Inventory: {item}')
        elif asset is not None or equipment_action == 'link':
            if asset is None:
                raise ReviewError('Choose the existing equipment to link.')
            if asset.lab_id != issue.lab_id:
                raise ReviewError('That equipment is in another laboratory.')
            if asset.status in InventoryItem.INACTIVE_STATUSES:
                raise ReviewError('That equipment is retired or disposed.')
            if asset.pk != issue.asset_id:
                error = equipment_pc_error(issue.pc, asset)
                if error:
                    raise ReviewError(error)
                changes.append(f'Equipment: {issue.asset or "-"} -> {asset}')
                issue.asset = asset
        elif issue.is_unregistered_equipment:
            raise ReviewError(EQUIPMENT_DECISION_REQUIRED)
        if issue.asset_id and issue.pc_id:
            error = equipment_pc_error(issue.pc, issue.asset)
            if error:
                raise ReviewError(error)

        issue.status = 'open'
        issue.confirmed_by = user
        issue.confirmed_at = timezone.now()
        # A General issue never changes the PC (an older one may name it for context).
        issue.blocks_pc_use = bool(block_pc and issue.pc_id and issue.issue_kind == 'equipment')
        issue.save()
        details = (f"Report #{issue.pk} '{issue.title}' confirmed by {user.display_name}"
                   + (f"; PC {issue.pc.pc_id} blocked from use" if issue.blocks_pc_use else '')
                   + (f". Corrections: {'; '.join(changes)}" if changes else ''))
        _log(user, issue, 'issue_confirm', details)
        _apply_official_effects(issue, user)
        transaction.on_commit(lambda: _notify_confirmed(issue, user))
    return issue


def _apply_official_effects(issue, user):
    """Part 3, the same rules as an issue logged by staff: the linked
    equipment becomes Has issue (maintenance / missing / disposal states are
    kept), the PC is restricted only for a blocking issue, and managed
    restrictions of the PCs concerned are recomputed."""
    from .views import _mark_linked_asset_has_issue
    from labs.pc_condition import flag_pc_for_issue
    _mark_linked_asset_has_issue(issue)
    flag_pc_for_issue(issue, user)


def _notify_confirmed(issue, user):
    from notifications import services as notify_service
    notify_service.notify_issue_confirmed(issue, actor=user)


def reject_report(issue_pk, user, reason):
    """Reject a pending report with a reason (required). Nothing else changes."""
    reason = (reason or '').strip()
    if not reason:
        raise ReviewError(REJECT_REASON_REQUIRED)
    with transaction.atomic():
        issue = _locked(issue_pk)
        if not can_review(user, issue):
            raise ReviewError('Only an Admin or this laboratory\'s In-Charge can review this report.')
        if issue.status != 'pending':
            raise ReviewError(_already(issue))
        issue.status = 'rejected'
        issue.rejected_by = user
        issue.rejected_at = timezone.now()
        issue.rejection_reason = reason[:2000]
        issue.blocks_pc_use = False
        issue.save(update_fields=['status', 'rejected_by', 'rejected_at', 'rejection_reason', 'blocks_pc_use'])
        _log(user, issue, 'issue_reject',
             f"Report #{issue.pk} '{issue.title}' rejected by {user.display_name}. Reason: {reason[:500]}")

        def _notify():
            from notifications import services as notify_service
            notify_service.notify_issue_rejected(issue, actor=user)
        transaction.on_commit(_notify)
    return issue


def unblock_pc(issue_pk, user):
    """The official issue no longer blocks its PC (Admin / that lab's
    In-Charge, any time). The PC stays restricted only if something else
    still blocks it. Returns (issue, changed)."""
    from labs.models import PC
    from labs.pc_restrictions import refresh_locked, release_restriction
    with transaction.atomic():
        issue = _locked(issue_pk)
        if not can_review(user, issue):
            raise ReviewError('Only an Admin or this laboratory\'s In-Charge can unblock this PC.')
        if not (issue.blocks_pc_use and issue.pc_id):
            return issue, False
        pc = PC.objects.select_for_update().select_related('lab').get(pk=issue.pc_id)
        issue.blocks_pc_use = False
        issue.save(update_fields=['blocks_pc_use'])
        if pc.condition_issue_id == issue.pk:
            release_restriction(pc, user, f'unblocked from issue #{issue.pk} by {user.display_name}')
        else:
            refresh_locked(pc, user)
        _log(user, issue, 'pc_return', f'{pc.pc_id} ({pc.lab.name}) unblocked by {user.display_name}: '
                                       f"issue #{issue.pk} '{issue.title}' no longer blocks its use")
    return issue, True


def block_pc(issue_pk, user):
    """An official open issue now blocks its PC (Admin / that lab's In-Charge)."""
    from labs.pc_condition import flag_pc_for_issue
    with transaction.atomic():
        issue = _locked(issue_pk)
        if not can_review(user, issue):
            raise ReviewError('Only an Admin or this laboratory\'s In-Charge can block this PC.')
        if not (issue.is_active and issue.pc_id and issue.issue_kind == 'equipment') or issue.blocks_pc_use:
            return issue, False
        issue.blocks_pc_use = True
        issue.save(update_fields=['blocks_pc_use'])
        flag_pc_for_issue(issue, user)
        _log(user, issue, 'pc_condition', f'{issue.pc.pc_id} ({issue.lab.name}) blocked from use by '
                                          f"{user.display_name}: issue #{issue.pk} '{issue.title}'")
    return issue, True
