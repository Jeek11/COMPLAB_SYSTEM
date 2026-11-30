# ==== Add/replace these in compulab/settings.py on the CLOUD server ====
import os

DEBUG = False
ALLOWED_HOSTS = ['your-domain.example']
CSRF_TRUSTED_ORIGINS = ['https://your-domain.example']

CLOUD_SYNC_ROLE = 'cloud'
CLOUD_SERVER_URL = ''   # iwanang blangko, hindi tumatawag palabas ang cloud
# Shared secret for /api/sync/: set CLOUD_SYNC_API_KEY in the server's .env
# (a long random value, identical on the cloud and every lab server).
CLOUD_SYNC_API_KEY = os.environ.get('CLOUD_SYNC_API_KEY', '')
