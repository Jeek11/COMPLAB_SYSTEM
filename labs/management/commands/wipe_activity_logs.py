from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from labs.models import PCActivityLog


class Command(BaseCommand):
    help = (
        'Archives and deletes ONLY PC activity older than '
        'PC_ACTIVITY_LOG_RETENTION_DAYS (default 365 days). '
        'Use --dry-run to preview without changing data.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Show expired row count only')

    def handle(self, *args, **options):
        keep_days = int(getattr(settings, 'PC_ACTIVITY_LOG_RETENTION_DAYS', 365))
        if keep_days < 1:
            raise ValueError('PC_ACTIVITY_LOG_RETENTION_DAYS must be >= 1')
        cutoff = timezone.now() - timedelta(days=keep_days)
        count = PCActivityLog.objects.filter(captured_at__lt=cutoff).count()
        if options['dry_run']:
            self.stdout.write(f'Dry run: {count} rows older than {keep_days} days would be archived and deleted.')
            return
        from labs.maintenance import _backup_then_wipe
        archived = _backup_then_wipe()
        self.stdout.write(self.style.SUCCESS(
            f'Archived and deleted {archived} expired row(s); recent PC activity is retained.'
        ))
