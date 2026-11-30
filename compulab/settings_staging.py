"""Isolated STAGING settings for pre-deployment checks (DEBUG=False).

Uses its own database (compulab_staging), its own static/media folders and a
file-based email backend, so nothing here can touch production data or send
real email. Production keeps using compulab/settings.py unchanged.

    set DJANGO_SETTINGS_MODULE=compulab.settings_staging
    python manage.py migrate
    python manage.py collectstatic --noinput
    python -m waitress --listen=127.0.0.1:8765 compulab.wsgi:application
"""
import os

from .settings import *  # noqa: F401,F403
from .settings import BASE_DIR, DATABASES

DEBUG = False
ALLOWED_HOSTS = ['127.0.0.1', 'localhost']
CSRF_TRUSTED_ORIGINS = ['http://127.0.0.1:8765', 'http://localhost:8765']

DATABASES = {
    'default': {
        **DATABASES['default'],
        'NAME': os.environ.get('COMPULAB_STAGING_DB', 'compulab_staging'),
    },
}

STAGING_ROOT = BASE_DIR / 'staging_data'
STATIC_ROOT = STAGING_ROOT / 'staticfiles'
MEDIA_ROOT = STAGING_ROOT / 'media'

# Never send real email from staging.
EMAIL_BACKEND = 'django.core.mail.backends.filebased.EmailBackend'
EMAIL_FILE_PATH = STAGING_ROOT / 'sent_emails'

# Staging must never sync to the cloud.
CLOUD_SERVER_URL = ''
CLOUD_SYNC_API_KEY = ''
