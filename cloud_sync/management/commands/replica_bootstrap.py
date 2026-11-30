"""
Queue every existing row for the other server, so a freshly connected pair
becomes identical. Run it once on the lab server (and once on the cloud if it
already holds data of its own):

    python manage.py replica_bootstrap             # last 3 days of PC activity
    python manage.py replica_bootstrap --days 7
    python manage.py replica_bootstrap --resend    # send everything again

Safe to repeat: rows that have not changed are not queued twice.
"""
from django.core.management.base import BaseCommand, CommandError

from cloud_sync import replica
from cloud_sync.models import ChangeLog, ReplicaPending


class Command(BaseCommand):
    help = 'Queue all existing rows for replication to the other server.'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=3, help='Days of PC activity to include (default 3).')
        parser.add_argument('--resend', action='store_true', help='Send every row again, even unchanged ones.')

    def handle(self, *args, **opts):
        if not replica.enabled():
            raise CommandError('Replication is off: set CLOUD_SYNC_ROLE and (on the lab server) CLOUD_SERVER_URL.')
        logged = replica.reconcile(recent_days=opts['days'], force=opts['resend'])
        self.stdout.write(self.style.SUCCESS(
            f'Queued {logged} changes. Waiting to send: {ChangeLog.objects.count()}. '
            f'Held back: {ReplicaPending.objects.filter(failed=False).count()}, '
            f'failed: {ReplicaPending.objects.filter(failed=True).count()}.'))
