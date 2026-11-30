"""Activity log lines for inventory add / edit / delete / bulk delete (Phase 4).

Each line keeps the item name, asset tag, lab and who did it as plain text, so
it stays readable after the item itself is deleted.
"""


def describe(item):
    tag = f' [{item.asset_tag}]' if item.asset_tag else ''
    lab = item.lab.name if item.lab_id else 'no lab'
    return f'"{item.name}"{tag} in {lab}'


def log_inventory(user, action, item, extra=''):
    from accounts.models import ActivityLog
    verb = {'inventory_add': 'added', 'inventory_edit': 'edited', 'inventory_delete': 'deleted'}[action]
    who = user.display_name if user is not None else 'system'
    details = f'Inventory item {describe(item)} {verb} by {who}'
    if extra:
        details += f' ({extra})'
    ActivityLog.objects.create(
        actor=user, action=action,
        target_identifier=(item.asset_tag or item.name)[:150],
        details=details[:2000],
    )
