import os
import sys
from django.apps import AppConfig


class CloudSyncConfig(AppConfig):
    name = 'cloud_sync'
    default_auto_field = 'django.db.models.BigAutoField'

    def ready(self):
        # Don't start background threads for migrations, shell, tests, or
        # collectstatic. Under runserver, only skip the autoreloader parent;
        # --noreload is the actual server and MUST start the workers.
        is_dev_server = 'runserver' in sys.argv
        is_management = os.path.basename(sys.argv[0]).lower() == 'manage.py'
        if is_management and not is_dev_server:
            return
        if is_dev_server and '--noreload' not in sys.argv and os.environ.get('RUN_MAIN') != 'true':
            return

        from cloud_sync.sync import start_cloud_sync_worker
        start_cloud_sync_worker()
