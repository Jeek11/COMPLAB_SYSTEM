"""Dedicated local email sender. Run next to the Django/Waitress web server."""
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from notifications.email_queue import send_due_emails


class Command(BaseCommand):
    help = 'Deliver queued notification emails in the background; retry offline failures.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help='Process one batch and exit (useful for testing).')
        parser.add_argument('--batch-size', type=int, default=20)
        parser.add_argument('--interval', type=float, default=5)

    def handle(self, *args, **options):
        if options['batch_size'] <= 0 or options['interval'] <= 0:
            raise ValueError('batch-size and interval must both be positive')
        self.stdout.write('CompuLab email worker started; reservation requests do not wait for SMTP.')
        while True:
            try:
                close_old_connections()
                sent, failed = send_due_emails(batch_size=options['batch_size'])
                if sent or failed:
                    self.stdout.write(f'Sent: {sent}, queued for retry: {failed}')
            except Exception as exc:
                self.stderr.write(f'Email worker error (retrying): {type(exc).__name__}: {exc}')
            finally:
                close_old_connections()
            if options['once']:
                return
            try:
                time.sleep(options['interval'])
            except KeyboardInterrupt:
                self.stdout.write('Email worker stopped.')
                return
