import os
import sys
from django.apps import AppConfig
from django.conf import settings


class NotificationsConfig(AppConfig):
    name = 'notifications'

    def ready(self):
        # Same reloader guard as labs.apps.LabsConfig.ready() — avoids
        # starting two copies of the loop under `runserver`'s autoreloader.
        # The cloud copy only receives synced data. Lab-PC pings, the daily log wipe
        # and session reminders belong to the lab server (edge) alone.
        if getattr(settings, 'CLOUD_SYNC_ROLE', 'edge') == 'cloud':
            return
        is_dev_server = 'runserver' in sys.argv
        # --noreload (used by start_compulab.bat) has no watcher parent: that
        # single process IS the server and must start the background workers.
        is_reloader_parent = (
            is_dev_server
            and '--noreload' not in sys.argv
            and os.environ.get('RUN_MAIN') != 'true'
        )
        if is_reloader_parent:
            return
        # Same rule as labs.apps / cloud_sync.apps: other management commands
        # (test, migrate, shell, process_email_queue, ...) must not start the
        # reminder loop. Otherwise `manage.py test` runs it against the
        # database, and the email worker started next to Waitress runs a
        # second copy that can send duplicate session reminders.
        is_management = os.path.basename(sys.argv[0] if sys.argv else '').lower() == 'manage.py'
        if is_management and not is_dev_server:
            return

        from notifications.reminders import start_background_session_reminder_checker
        start_background_session_reminder_checker()

        # Deliver outbox emails automatically while the server is running
        # (runserver or waitress), so pending emails are sent as soon as the
        # Internet returns. Not started for migrate/shell/test/etc.
        is_waitress = 'waitress' in (sys.argv[0] if sys.argv else '').lower()
        if is_dev_server or is_waitress:
            from notifications.email_queue import start_background_email_worker
            start_background_email_worker()
