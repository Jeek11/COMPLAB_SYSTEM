"""CompuLab email outbox.

Every email is first saved to the local database (QueuedEmail) and only then
sent to Gmail. This means:

* A request (add user, log an issue, reservation, password reset...) never
  waits for SMTP and never fails because there is no Internet.
* With Internet, a short background "kick" sends the email within seconds.
* Without Internet, the row stays 'pending'. send_due_emails() retries it with
  exponential backoff (15s ... 10 min) from the Scheduled Task / worker, and it
  is delivered automatically once the connection is back. Nothing is dropped.
"""
import logging
import os
import threading
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.db import close_old_connections, connection, transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from notifications.models import QueuedEmail
from notifications import email_content
from notifications.email_assets import attach_email_logo

logger = logging.getLogger(__name__)
LEASE_SECONDS = 120

# Every CompuLab email is automated. These ask mail servers and Outlook /
# Exchange not to answer it with out-of-office or other auto-replies (RFC 3834).
# "Precedence: bulk" is deliberately NOT used: it can hurt delivery.
AUTOMATED_HEADERS = {
    'Auto-Submitted': 'auto-generated',
    'X-Auto-Response-Suppress': 'All',
}


def _reply_to():
    """Reply-To from settings.EMAIL_REPLY_TO, or none (the header is omitted)."""
    address = (getattr(settings, 'EMAIL_REPLY_TO', '') or '').strip()
    return [address] if address else None

_kick_lock = threading.Lock()
_kick_again = False


def _kick_worker():
    """Try to deliver due emails right now, in a background thread.

    Only one kicker runs at a time. If another email is queued while it is
    busy, it loops once more instead of starting a second thread. Failures are
    harmless: the rows stay pending and the worker/Scheduled Task retries.
    """
    global _kick_again
    if not getattr(settings, 'EMAIL_KICK_ON_QUEUE', True):
        return
    if not _kick_lock.acquire(blocking=False):
        _kick_again = True
        return

    def _run():
        global _kick_again
        try:
            while True:
                _kick_again = False
                try:
                    send_due_emails(batch_size=20)
                finally:
                    close_old_connections()
                if not _kick_again:
                    break
        except Exception:
            logger.exception('Background email kick failed (will retry via worker)')
        finally:
            connection.close()
            _kick_lock.release()

    try:
        threading.Thread(target=_run, name='compulab-email-kick', daemon=True).start()
    except Exception:
        _kick_lock.release()
        logger.exception('Could not start email kick thread')


_worker_started = False
_worker_stop = threading.Event()


def start_background_email_worker(interval=None, startup_delay=5):
    """Run the email worker inside the server process (runserver / waitress).

    Every `interval` seconds (default EMAIL_WORKER_INTERVAL, 5) it delivers due
    outbox emails, so pending emails are sent automatically once the Internet
    returns, with no separate worker window or Scheduled Task. Safe to call
    more than once; set EMAIL_AUTO_WORKER = False to disable. Returns True if a
    worker thread was started.
    """
    global _worker_started
    if _worker_started or not getattr(settings, 'EMAIL_AUTO_WORKER', True):
        return False
    _worker_started = True
    _worker_stop.clear()
    if interval is None:
        interval = float(getattr(settings, 'EMAIL_WORKER_INTERVAL', 5))
    interval = max(0.05, interval)

    def _loop():
        _worker_stop.wait(startup_delay)  # let Django finish starting up
        while not _worker_stop.is_set():
            try:
                with _kick_lock:  # never overlap with a kick thread
                    send_due_emails(batch_size=20)
            except Exception:
                logger.exception('Email worker tick failed (will retry)')
            finally:
                close_old_connections()
            _worker_stop.wait(interval)
        connection.close()

    threading.Thread(target=_loop, name='compulab-email-worker', daemon=True).start()
    return True


def queue_email(*, recipient, subject, text_body, html_body='', dedupe_key=None):
    """Save an email to the outbox; it is sent now if online, later if not.

    Returns the QueuedEmail row (truthy) when the email is safely stored, or
    the existing row if the same `dedupe_key` was already queued. Returns False
    if there is no recipient or the local database insert failed. A row does
    NOT mean Gmail has accepted it yet; check its `status`.
    """
    if not recipient:
        return False
    try:
        if not html_body:
            # Free-form message (e.g. an announcement): same layout, no card.
            html_body = render_to_string('emails/notification.html', email_content.announcement(
                email_content.unbranded(subject), text_body))
        # Every subject reads "<Subject> · CompuLab"; keep the suffix even if long.
        subject = email_content.branded_subject(subject)
        if len(subject) > 255:
            subject = subject[:255 - len(email_content.SUBJECT_SUFFIX)] + email_content.SUBJECT_SUFFIX
        fields = dict(
            recipient=recipient[:254], subject=subject,
            text_body=text_body, html_body=html_body,
        )
        if dedupe_key:
            job, created = QueuedEmail.objects.get_or_create(
                dedupe_key=dedupe_key[:64], defaults=fields,
            )
            if not created:
                return job  # same event already queued/sent: never send twice
        else:
            job = QueuedEmail.objects.create(**fields)
    except Exception:
        logger.exception('Could not queue email %r', subject)
        return False
    transaction.on_commit(_kick_worker)
    return job


def _claim_one():
    """Atomically claim a due item; reclaim rows from a crashed worker.

    The row lock is held only for the claim, never during network I/O.
    """
    now = timezone.now()
    expired = now - timedelta(seconds=LEASE_SECONDS)
    with transaction.atomic():
        jobs = QueuedEmail.objects.filter(
            Q(status='pending', next_attempt_at__lte=now)
            | Q(status='sending', locked_at__lt=expired)
        ).order_by('created_at', 'pk')
        if connection.features.has_select_for_update_skip_locked:
            jobs = jobs.select_for_update(skip_locked=True)
        else:
            jobs = jobs.select_for_update()
        job = jobs.first()
        if job is None:
            return None
        job.status = 'sending'
        job.locked_at = now
        job.attempts += 1
        job.save(update_fields=['status', 'locked_at', 'attempts'])
        return job


def send_due_emails(*, batch_size=20):
    """Process up to batch_size due emails. Returns (sent, retried)."""
    sent = retried = 0
    for _ in range(batch_size):
        job = _claim_one()
        if job is None:
            break
        try:
            # With no SMTP credentials, the project's console backend is
            # intended for development only: it must not mark a real email
            # delivered while merely printing it to a terminal.
            if settings.EMAIL_BACKEND == 'django.core.mail.backends.console.EmailBackend':
                raise RuntimeError('Gmail SMTP is not configured; email remains queued')
            # Explicit timeout: older Django settings did not read EMAIL_TIMEOUT
            # from .env, which made an offline Gmail SMTP call hang for too long.
            smtp_timeout = max(1, min(30, int(os.environ.get('EMAIL_TIMEOUT', '4'))))
            connection_for_job = get_connection(timeout=smtp_timeout)
            message = EmailMultiAlternatives(
                subject=job.subject,
                body=job.text_body,
                # "CompuLab (No Reply) <EMAIL_HOST_USER>" (see settings.py)
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[job.recipient],
                connection=connection_for_job,
                reply_to=_reply_to(),
                headers=dict(AUTOMATED_HEADERS),
            )
            # Legacy rows queued before the patch may not have html_body.
            # Render the same shared template at delivery time for those too.
            html_body = job.html_body or render_to_string(
                'emails/notification.html',
                email_content.announcement(email_content.unbranded(job.subject), job.text_body),
            )
            message.attach_alternative(html_body, 'text/html')
            if 'cid:compulab-dtc-logo' in html_body:
                attach_email_logo(message)
            if message.send(fail_silently=False) != 1:
                raise RuntimeError('Email backend did not accept the message')
        except Exception as exc:
            # Exponential retry, capped at 10 minutes; never discard just
            # because the lab was disconnected for a day or longer.
            delay = min(600, 15 * 2 ** min(job.attempts - 1, 6))
            QueuedEmail.objects.filter(pk=job.pk, status='sending').update(
                status='pending',
                next_attempt_at=timezone.now() + timedelta(seconds=delay),
                locked_at=None,
                last_error=str(exc)[:600],
            )
            retried += 1
            logger.warning('SMTP failed; email remains queued for retry: %s', type(exc).__name__)
        else:
            QueuedEmail.objects.filter(pk=job.pk, status='sending').update(
                status='sent', sent_at=timezone.now(), locked_at=None,
                last_error='', text_body='', html_body='',
            )
            sent += 1
    return sent, retried
