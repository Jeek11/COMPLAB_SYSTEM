"""READ-ONLY review of existing inventory before/after the Phase 1 migration.

Lists, without changing anything:
  * rows in a one-by-one tracked type with quantity > 1 (NOT split automatically)
  * rows whose type is unclear (category/name don't clearly name one type)
  * former "Needs check" rows -> "needs inspection"
  * items whose name looks like a PC ID (possible PC link to confirm by hand)

The database session is switched to READ ONLY first, so any accidental
write fails instead of changing data. Only existing columns are read.
"""
from django.core.management.base import BaseCommand
from django.db import connection

from labs.asset_types import classify, is_tracked, TRACKED_TYPES


class Command(BaseCommand):
    help = 'Read-only list of inventory rows that need a human decision (nothing is changed).'

    def handle(self, *args, **opts):
        with connection.cursor() as cursor:
            if connection.vendor == 'mysql':
                cursor.execute('SET SESSION TRANSACTION READ ONLY')
            columns = {c.name for c in connection.introspection.get_table_description(cursor, 'labs_inventoryitem')}
            migrated = 'needs_inspection' in columns   # after migration labs 0022
            extra = ', i.needs_inspection, i.asset_type' if migrated else ', 0, NULL'
            cursor.execute(
                'SELECT i.id, i.name, i.category, i.quantity, i.`condition`, i.status, l.name' + extra + ' '
                'FROM labs_inventoryitem i JOIN labs_lab l ON l.id = i.lab_id ORDER BY l.name, i.id')
            rows = cursor.fetchall()
            cursor.execute('SELECT p.pc_id, l.name FROM labs_pc p JOIN labs_lab l ON l.id = p.lab_id')
            pcs = cursor.fetchall()
        labels = dict(TRACKED_TYPES)
        pc_ids = {pc_id.strip().lower() for pc_id, _ in pcs}

        qty, unclear, needs_check, pc_like, typed = [], [], [], [], {}
        for pk, name, category, quantity, condition, status, lab, flagged, stored_type in rows:
            asset_type, how = classify(category, name)
            if stored_type is not None:                 # migrated: the stored type is what counts
                asset_type, how = stored_type, ('stored' if stored_type else 'unclear')
            typed.setdefault(how, 0)
            typed[how] += 1
            line = f'#{pk:<5} {lab:<24} {name[:40]:<40} category "{category}"  qty {quantity}  {condition}/{status}'
            if is_tracked(asset_type) and quantity > 1:
                qty.append(f'{line}  -> {labels[asset_type]} (tracked one by one)')
            if how == 'unclear':
                unclear.append(line)
            if condition == 'needs_check' or flagged:
                needs_check.append(f'{line}  -> becomes Fair; needs inspection')
            if any(tok in pc_ids for tok in name.lower().replace(',', ' ').split()):
                pc_like.append(line)

        w = self.stdout.write
        w(f'Inventory rows: {len(rows)}   PCs registered: {len(pcs)}   (read-only; nothing was changed)')
        w('How each row would be typed: ' + ', '.join(f'{k}={v}' for k, v in sorted(typed.items())))
        for title, items in (
            ('1. Tracked type with quantity > 1 (NOT split; decide per row)', qty),
            ('2. Type unclear (kept as typed; choose a type when editing)', unclear),
            ('3. Former "Needs check" (mapped to Fair) - needs inspection', needs_check),
            ('4. Name contains a registered PC ID (possible PC link; not linked automatically)', pc_like),
        ):
            w('')
            w(f'{title}: {len(items)}')
            for item in items:
                w('   ' + item)
