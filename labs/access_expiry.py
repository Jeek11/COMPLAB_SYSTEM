"""Time-limited manual PC access (Override Check-in and Guest Unlock)."""
from datetime import timedelta

from django.utils import timezone
from django.conf import settings

# Choose one fixed duration: no arbitrary or unlimited access in browser POST.
DURATION_CHOICES = (
    (15, '15 minutes'),
    (30, '30 minutes'),
    (60, '1 hour'),
    (120, '2 hours'),
    (180, '3 hours'),
    (240, '4 hours'),
    (360, '6 hours'),
    (480, '8 hours'),
)
ALLOWED_DURATIONS = frozenset(minutes for minutes, _ in DURATION_CHOICES)


def get_duration_minutes(value):
    """Raise ValueError on invalid/missing duration (including booleans)."""
    try:
        minutes = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('Please select a valid access duration.') from exc
    if isinstance(value, bool) or minutes not in ALLOWED_DURATIONS:
        raise ValueError('Please select a valid access duration (15 minutes to 8 hours).')
    return minutes


def grant_expiry(minutes):
    return timezone.now() + timedelta(minutes=minutes)


def expire_timed_pc_access():
    """Edge fallback: retry /lock for expired grants if local agent timer didn't fire.

    Must not release the DB record unless agent accepts the lock command:
    'freeing' a still-unlocked workstation could let the next user be placed
    there. Compare-and-swap prevents clearing a newer, distinct grant.
    """
    from accounts.models import ActivityLog
    from labs.models import PC
    from labs.network import lock_pc

    if getattr(settings, 'CLOUD_SYNC_ROLE', 'edge') == 'cloud':
        return 0
    now = timezone.now()
    expired = PC.objects.filter(
        status='in_use', manual_access_expires_at__isnull=False,
        manual_access_expires_at__lte=now,
    ).select_related('lab', 'current_user')
    locked = 0
    for pc in expired:
        success, detail = lock_pc(pc)
        if not success:
            continue  # retry next poll; agent may be offline
        updated = PC.objects.filter(
            pk=pc.pk, status='in_use', manual_access_expires_at=pc.manual_access_expires_at,
        ).update(
            status='online', current_user=None, current_guest_name='',
            current_session=None, current_login_via_override=False,
            manual_access_expires_at=None,
        )
        if updated:
            from labs.occupancy import close_open_checkins
            close_open_checkins(pc, at=pc.manual_access_expires_at)   # the access ended at its expiry time
            ActivityLog.objects.create(
                actor=None, action='pc_lock', pc=pc,
                target_identifier=pc.current_user.id_number if pc.current_user else (pc.current_guest_name or ''),
                details=f'{pc.pc_id} ({pc.lab.name}) timed manual access expired; lock signal sent to the agent.',
            )
            locked += 1
    return locked
