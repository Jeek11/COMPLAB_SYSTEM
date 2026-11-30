"""READ-ONLY report of notification rows that MAY be duplicates.

    python manage.py report_duplicate_notifications
    python manage.py report_duplicate_notifications --max-gap-seconds 5 --limit 50

Nothing is changed or deleted. Rows created before the event_key column
existed carry no event identity, so this can only list *candidates*: rows for
the same recipient with the same type, lab, title and message created within
--max-gap-seconds of the previous one. A real repeat of an event (e.g. a PC
that really went offline twice) can look identical, so review each group
before removing anything by hand. Read/pinned state is shown so it can be kept.
"""
from collections import defaultdict

from django.core.management.base import BaseCommand

from notifications.models import Notification


class Command(BaseCommand):
    help = 'List possible duplicate notifications (dry run only; nothing is deleted).'

    def add_arguments(self, parser):
        parser.add_argument('--max-gap-seconds', type=float, default=5.0,
                            help='Max seconds between two identical rows to call them candidates (default 5).')
        parser.add_argument('--limit', type=int, default=100, help='Max groups to print (default 100).')

    def handle(self, *args, **opts):
        gap = opts['max_gap_seconds']
        rows = (Notification.objects
                .filter(event_key__isnull=True, is_system_alert=True)
                .order_by('user_id', 'notification_type', 'lab_id', 'title', 'message', 'created_at', 'pk')
                .values('pk', 'user_id', 'user__email', 'notification_type', 'lab_id',
                        'title', 'message', 'created_at', 'read', 'pinned'))

        groups = defaultdict(list)
        for row in rows.iterator():
            key = (row['user_id'], row['notification_type'], row['lab_id'], row['title'], row['message'])
            groups[key].append(row)

        clusters = []
        for items in groups.values():
            cluster = [items[0]]
            for prev, cur in zip(items, items[1:]):
                if (cur['created_at'] - prev['created_at']).total_seconds() <= gap:
                    cluster.append(cur)
                else:
                    if len(cluster) > 1:
                        clusters.append(cluster)
                    cluster = [cur]
            if len(cluster) > 1:
                clusters.append(cluster)

        extra = sum(len(c) - 1 for c in clusters)
        self.stdout.write(f'DRY RUN - nothing was changed. {len(clusters)} candidate group(s), '
                          f'{extra} possible extra row(s) (window {gap:g}s).')
        for cluster in clusters[:opts['limit']]:
            first = cluster[0]
            self.stdout.write(f"\n{first['user__email']} | {first['notification_type']} | {first['title']}")
            for row in cluster:
                flags = ('read' if row['read'] else 'unread') + (', pinned' if row['pinned'] else '')
                self.stdout.write(f"   id={row['pk']}  {row['created_at']:%Y-%m-%d %H:%M:%S.%f}  ({flags})")
        if len(clusters) > opts['limit']:
            self.stdout.write(f'\n... {len(clusters) - opts["limit"]} more group(s); raise --limit to see them.')
