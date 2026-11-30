# ==== Add/replace these in compulab/settings.py on the LAB SERVER (edge) ====
import os

ALLOWED_HOSTS = ['your-lab-server-ip', 'localhost', '127.0.0.1']   # <- the lab server's own LAN IP

CLOUD_SYNC_ROLE = 'edge'
CLOUD_SERVER_URL = 'https://your-domain.example'          # <- your cPanel domain (no trailing slash)
# Set CLOUD_SYNC_API_KEY in the lab server's .env; it MUST be identical on the cloud.
CLOUD_SYNC_API_KEY = os.environ.get('CLOUD_SYNC_API_KEY', '')
CLOUD_SYNC_INTERVAL_SECONDS = 60
CLOUD_SYNC_TIMEOUT_SECONDS = 5

# Also change this to a long random string and use the same value in every lab PC's agent_config.json ("secret"):
# PC_AGENT_SHARED_SECRET = '...'
