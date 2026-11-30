"""Mark successful PC unlocks by users outside the active instructor roster.

This is an audit annotation, NOT an authorization check. Normal login,
reservation, PC capacity and remote unlock rules are left unchanged.
"""
import logging

from django.db.models import Q
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

from accounts.models import ActivityLog

logger = logging.getLogger(__name__)

AUDIT_TAG_PREFIX = '[NOT_IN_SESSION:session='


def find_non_roster_sessions(log):
    """Return current instructor sessions for which the PC user is not enrolled.

    Use the timestamp at the login event, not the time a staff member opens
    the report. Only an instructor session WITH an attached roster qualifies:
    without a roster we cannot claim somebody is "not enrolled".
    """
    from django.contrib.auth import get_user_model
    from scheduling.models import Session

    if log.action != 'pc_unlock' or not log.pc_id:
        return []
    details = (log.details or '').lower()
    # A few legacy unlock paths log failed attempts using action='pc_unlock'.
    # Never flag a rejected/failed command as though somebody used the PC.
    failed_markers = (
        'unlock command did not run', "unlock command didn't run",
        'but the unlock command', 'no check-in was recorded',
        'was verified for', 'warning sent, then access will switch',
        'could not be unlocked', "couldn't be unlocked",
    )
    if any(marker in details for marker in failed_markers):
        return []

    pc = log.pc
    if pc.status != 'in_use':
        return []
    identifier = (log.target_identifier or '').strip()
    if not identifier:
        return []
    # For actual use an ID is supplied by the agent or check-in form. The
    # event actor may be an Admin doing a manual override and is therefore
    # not necessarily the person seated at the PC.
    user = get_user_model().objects.filter(id_number__iexact=identifier).first()
    normalized_id = identifier.casefold().strip()

    local = timezone.localtime(log.created_at)
    active = Session.objects.filter(
        lab_id=pc.lab_id,
        date=local.date(),
        start_time__lte=local.time(),
        end_time__gt=local.time(),
        roster__isnull=False,
    ).filter(
        Q(requester_type='instructor') | Q(roster__instructor__isnull=False)
    ).select_related('roster', 'instructor', 'roster__instructor').distinct()

    flagged = []
    for session in active:
        roster_members = session.roster.students
        if user and roster_members.filter(student_id=user.pk).exists():
            continue
        # Imports can contain extra spaces. Match exactly the same way as
        # the Attendance page: strip outer whitespace and ignore case.
        roster_ids = roster_members.values_list('id_number', flat=True)
        if any((value or '').strip().casefold() == normalized_id for value in roster_ids):
            continue
        flagged.append(session)
    return flagged


@receiver(post_save, sender=ActivityLog, dispatch_uid='compulab_not_in_session_pc_login')
def annotate_non_roster_pc_login(sender, instance, created, **kwargs):
    if not created or instance.action != 'pc_unlock' or not instance.pc_id:
        return
    try:
        matches = find_non_roster_sessions(instance)
        if not matches:
            return
        local = timezone.localtime(instance.created_at)
        from django.contrib.auth import get_user_model
        logged_user = get_user_model().objects.filter(
            id_number__iexact=(instance.target_identifier or '').strip()
        ).first()
        notes = []
        for session in matches:
            instructor = session.roster.instructor or session.instructor
            instructor_name = instructor.display_name if instructor else 'Unassigned instructor'
            subject = session.subject or session.roster.name or 'Class session'
            user_display = (
                logged_user.display_name if logged_user else
                (instance.pc.current_guest_name or instance.target_identifier)
            )
            # Prevent newlines in submitted names from mimicking an audit tag.
            instructor_name = instructor_name.replace('\n', ' ').replace('\r', ' ')
            subject = subject.replace('\n', ' ').replace('\r', ' ')
            user_display = user_display.replace('\n', ' ').replace('\r', ' ')
            notes.append(
                f'{AUDIT_TAG_PREFIX}{session.pk}] '
                f'Not in session | User: {user_display} | Instructor: {instructor_name} | '
                f'Session: {subject} | '
                f'Scheduled: {session.date:%Y-%m-%d} '
                f'{session.start_time:%H:%M}-{session.end_time:%H:%M} | '
                f'Login: {local:%Y-%m-%d %H:%M:%S %Z}'
            )
        # queryset.update() avoids sending another post_save signal. The
        # original access log is retained verbatim for historical auditing.
        new_details = (instance.details or '').rstrip() + '\n' + '\n'.join(notes)
        ActivityLog.objects.filter(pk=instance.pk).update(details=new_details)
    except Exception:
        # Audit failures must NEVER block a legitimate PC login. Report an
        # error on the Edge server so the operator can repair audit storage.
        logger.exception('Could not annotate PC unlock audit log id=%s', instance.pk)
