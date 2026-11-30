"""Scheduled Task entrypoint: deliver due outbox messages, then exit.

Run manually for diagnosis: python email_queue_once.py
"""
import os
import sys
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
os.chdir(BASE)
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'compulab.settings')
LOG_FILE = BASE / 'logs' / 'compulab_email_worker.log'


def write_log(text):
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open('a', encoding='utf-8') as log:
        log.write(f'{datetime.now().isoformat(timespec="seconds")} {text}\n')


try:
    import django
    django.setup()
    from django.db import close_old_connections
    from notifications.email_queue import send_due_emails
    close_old_connections()
    sent, retried = send_due_emails(batch_size=20)
    close_old_connections()
    if sent or retried:
        write_log(f'Sent={sent} Retrying={retried}')
    elif not LOG_FILE.exists():
        write_log('Worker ready; queue empty or no emails are due yet')
except Exception as exc:
    write_log(f'Worker error: {type(exc).__name__}: {str(exc)[:300]}')
    raise
