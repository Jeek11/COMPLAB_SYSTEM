"""
PC activity housekeeping. A rolling retention period keeps the last 365
days of PCActivityLog in MariaDB (configurable via
PC_ACTIVITY_LOG_RETENTION_DAYS) instead of wiping ALL rows nightly.
An Excel archive is created before deleting expired activity.

Follows the same pattern as labs.network.start_background_status_checker:
a single daemon thread started once from LabsConfig.ready().
"""
import threading
import time
from datetime import timedelta

from django.utils import timezone


def _backup_then_wipe():
    """Archive and delete ONLY PC activity older than the configured retention.

    Despite this legacy function name, this is no longer a full wipe.
    The normal default keeps 365 rolling days of detailed activity in MariaDB.
    Old data is written to a unique Excel archive before deletion. Failed
    exports are not followed by deletion.
    """
    import logging
    import os
    import uuid
    from django.conf import settings
    from labs.models import PCActivityLog

    retention_days = int(getattr(settings, 'PC_ACTIVITY_LOG_RETENTION_DAYS', 365))
    if retention_days < 1:
        raise ValueError('PC_ACTIVITY_LOG_RETENTION_DAYS must be >= 1')

    cutoff = timezone.now() - timedelta(days=retention_days)
    expired = PCActivityLog.objects.filter(captured_at__lt=cutoff)
    count = expired.count()

    backup_dir = settings.MEDIA_ROOT / 'activity_log_backups'
    if count:
        from openpyxl import Workbook

        backup_dir.mkdir(parents=True, exist_ok=True)
        # Include both timestamp and random suffix: never overwrite an old
        # archive (important if a task is retried or run twice in one day).
        archive_name = (
            'activity_log_archive_' + timezone.localtime().strftime('%Y%m%d_%H%M%S')
            + '_' + uuid.uuid4().hex[:8] + '.xlsx'
        )
        target = backup_dir / archive_name
        temporary = backup_dir / (archive_name + '.tmp.xlsx')
        workbook = Workbook(write_only=True)
        sheet = workbook.create_sheet('Expired PC Activity')
        sheet.append([
            'Captured At', 'Laboratory', 'PC', 'User', 'Guest', 'Reservation',
            'Window / Application', 'Page URL', 'Override'
        ])
        try:
            rows = expired.select_related('pc', 'pc__lab', 'student', 'session').order_by('captured_at')
            for log in rows.iterator(chunk_size=1000):
                sheet.append([
                    timezone.localtime(log.captured_at).strftime('%Y-%m-%d %H:%M:%S'),
                    log.pc.lab.name,
                    log.pc.pc_id,
                    log.student.display_name if log.student else '',
                    log.guest_name or '',
                    str(log.session_id or ''),
                    log.window_title or '',
                    log.page_url or '',
                    'Yes' if log.via_override else 'No',
                ])
            workbook.save(temporary)
            os.replace(temporary, target)
        except Exception:
            temporary.unlink(missing_ok=True)
            logging.getLogger(__name__).exception(
                'PC activity archive failed; retaining expired database rows'
            )
            raise
        # Query again using the SAME cutoff. New live activity never matches
        # this cutoff. Only archive-backed expired rows can be deleted.
        expired.delete()

    # Never prune archives after fewer than 365 days by default: the old
    # settings.py contains 14, which is too short for the new yearly policy.
    # This is retention AFTER archive creation (not since the activity date).
    keep_days = max(retention_days, int(getattr(settings, 'PC_ACTIVITY_LOG_BACKUP_KEEP_DAYS', 365)))
    if backup_dir.exists():
        backup_cutoff = (timezone.now() - timedelta(days=keep_days)).timestamp()
        for archive in backup_dir.glob('activity_log_*.xlsx'):
            if archive.stat().st_mtime < backup_cutoff:
                archive.unlink(missing_ok=True)
    return count


def _seconds_until(hour=0, minute=0, weekday=None):
    """Seconds from right now until the next occurrence of hour:minute, in
    the local (settings.TIME_ZONE) clock.

    If `weekday` is None, targets the next daily occurrence (today if that
    time hasn't passed yet, otherwise tomorrow) — the original once-a-day
    behavior.

    If `weekday` is given (0=Monday ... 6=Sunday, matching
    date.weekday()), targets the next occurrence of that specific weekday
    at hour:minute — i.e. once a week — rolling forward a full 7 days if
    today already matches but the time has passed."""
    now = timezone.localtime()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if weekday is None:
        if target <= now:
            target += timedelta(days=1)
        return (target - now).total_seconds()

    days_ahead = (weekday - now.weekday()) % 7
    target += timedelta(days=days_ahead)
    if target <= now:
        target += timedelta(days=7)
    return (target - now).total_seconds()


_wiper_started = False  # guards against starting the loop twice in one process


def start_daily_activity_log_wipe():
    """
    Starts the daily (or weekly) rolling cleanup daemon. Only data older
    than PC_ACTIVITY_LOG_RETENTION_DAYS (default 365) is archived/deleted.
    The existing WIPE_HOUR/WIPE_WEEKDAY settings still control timing;
    they no longer cause a full wipe.

    Safe to call more than once: only the first call actually starts a
    thread. Meant to be called once from labs.apps.LabsConfig.ready().
    """
    global _wiper_started
    if _wiper_started:
        return
    _wiper_started = True

    from django.conf import settings
    hour = getattr(settings, 'PC_ACTIVITY_LOG_WIPE_HOUR', 0)
    weekday = getattr(settings, 'PC_ACTIVITY_LOG_WIPE_WEEKDAY', None)

    def _loop():
        # Import here (not at module load time) so this only touches the DB
        # once Django is fully set up.
        from django.db import connections

        while True:
            time.sleep(_seconds_until(hour, weekday=weekday))
            try:
                _backup_then_wipe()
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    'Scheduled PC activity retention failed; retrying next run'
                )
            finally:
                # Each Django DB connection is only meant to be used by the
                # thread/request that opened it; close it out here so this
                # long-lived thread doesn't hold a stale/broken connection.
                connections.close_all()

    thread = threading.Thread(target=_loop, name='pc-activity-log-retention', daemon=True)
    thread.start()
