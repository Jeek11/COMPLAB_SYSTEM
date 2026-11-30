"""Synchronize a workstation's *manual condition* from assigned inventory.

The rules themselves live in labs.pc_restrictions (single source of truth).

Never write PC.status (online/offline/in_use), close reports, or complete
maintenance records here. Only a condition created by this service may be
automatically cleared by it. Independent PC Condition restrictions survive.
"""


SYNC_PREFIX = '[Inventory sync] '


def sync_pc_for_equipment(item, actor, previous_pc_id=None):
    """Re-evaluate both a new assignment and its former workstation.

    Call within transaction.atomic() after an equipment save. This function
    locks PCs before adjusting the manual condition, and does not mutate
    any InventoryItem, Issue, or MaintenanceLog.
    """
    ids = {pc_id for pc_id in (previous_pc_id, item.assigned_pc_id) if pc_id}
    for pc_id in sorted(ids):
        _sync_one_pc(pc_id, actor)


def _sync_one_pc(pc_id, actor):
    """Recompute this PC's managed restriction from every blocker (required
    components, maintenance, issues, retired components still waiting for a
    replacement). Owned restrictions are never touched: labs.pc_restrictions."""
    from labs.pc_restrictions import refresh_pc
    refresh_pc(pc_id, actor)
