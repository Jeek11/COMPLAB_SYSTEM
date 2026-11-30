import os
import sys
from django.apps import AppConfig
from django.conf import settings


class LabsConfig(AppConfig):
    name = 'labs'

    def ready(self):
        # Under `runserver`, Django's autoreloader launches a parent "watcher"
        # process plus a child process that actually serves requests — only
        # the child has RUN_MAIN=true. Without this check we'd start two
        # background schedulers. In production (gunicorn/waitress/etc.)
        # RUN_MAIN is never set, so the scheduler starts normally there too.
        # The cloud copy only receives synced data. Lab-PC pings, the daily log wipe
        # and session reminders belong to the lab server (edge) alone.
        if getattr(settings, 'CLOUD_SYNC_ROLE', 'edge') == 'cloud':
            return
        # Don't start background threads for migrations, shell, tests, or
        # collectstatic. Under runserver, only skip the autoreloader parent;
        # --noreload is the actual server and MUST start the workers.
        is_dev_server = 'runserver' in sys.argv
        is_management = os.path.basename(sys.argv[0]).lower() == 'manage.py'
        if is_management and not is_dev_server:
            return
        if is_dev_server and '--noreload' not in sys.argv and os.environ.get('RUN_MAIN') != 'true':
            return

        from labs.network import start_background_status_checker
        from labs.maintenance import start_daily_activity_log_wipe
        start_background_status_checker()
        start_daily_activity_log_wipe()
