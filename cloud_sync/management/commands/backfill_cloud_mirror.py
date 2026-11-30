"""
Queue the lab's EXISTING issues, PC-action log and recent PC activity so the
cloud dashboard is not empty on day one. Run once on the lab server (edge):

    python manage.py backfill_cloud_mirror            # last 3 days of PC activity
    python manage.py backfill_cloud_mirror --days 7

Safe to run again: the cloud ignores anything it already has.
"""
import datetime

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from accounts.models import ActivityLog
from cloud_sync.mirror import account_log_snapshot, issue_snapshot, pc_activity_snapshot
from cloud_sync.models import enqueue
from issues.models import Issue
from labs.models import PCActivityLog


class Command(BaseCommand):
    help = 'Queue existing issues, account/PC-action logs and recent PC activity for the cloud mirror.'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=3, help='Days of PC activity samples to send (default 3).')

    def handle(self, *args, **opts):
        if getattr(settings, 'CLOUD_SYNC_ROLE', 'edge') != 'edge':
            raise CommandError('Run this on the lab server (CLOUD_SYNC_ROLE = "edge").')

        issues = Issue.objects.select_related('lab', 'pc', 'reported_by', 'assigned_technician')
        for i in issues:
            enqueue('issue', i.pk, issue_snapshot(i))

        logs = ActivityLog.objects.select_related('actor', 'pc', 'pc__lab')
        for entry in logs:
            enqueue('account_log', entry.pk, account_log_snapshot(entry))

        since = timezone.now() - datetime.timedelta(days=opts['days'])
        samples = (PCActivityLog.objects.filter(captured_at__gte=since)
                   .select_related('pc', 'pc__lab', 'student').order_by('captured_at'))
        sent, last = 0, {}
        for s in samples:  # same "only when something changed" rule as the live feed
            sig = (s.student_id, s.guest_name, s.window_title, s.page_url)
            prev = last.get(s.pc_id)
            if prev and prev[0] == sig and (s.captured_at - prev[1]).total_seconds() < 300:
                continue
            last[s.pc_id] = (sig, s.captured_at)
            enqueue('activity_log', s.pk, pc_activity_snapshot(s))
            sent += 1

        self.stdout.write(self.style.SUCCESS(
            f'Queued {issues.count()} issues, {logs.count()} log entries, {sent} activity samples.'))
