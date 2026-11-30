"""Changing a class roster's instructor: the ONE code path for every way it happens.

Used by the roster edit form (RosterUpdateView) and by Admin's "Reassign
rosters" (before deleting an instructor). Whenever ClassRoster.instructor
really changes:

  * the roster's UPCOMING sessions (later today or after) follow the new
    instructor, so the 1-hour reservation-code reminder reaches the right
    person; past/started sessions and attendance are never touched;
  * an ActivityLog row records who changed it;
  * the previous and the new instructor are both notified (in-app + email),
    even when the person making the change is one of them.

Cloud/edge replication of a roster row is NOT a reassignment (the rule
already ran where the edit was made), so this is deliberately an explicit
call, not a model signal.
"""
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone


def current_instructor_id(roster_pk):
    """The instructor saved in the DB right now, with the roster row locked
    until the surrounding transaction ends. A second, simultaneous save of
    the same change waits here, then sees no change (so no duplicate)."""
    from scheduling.models import ClassRoster
    return ClassRoster.objects.select_for_update().values_list('instructor_id', flat=True).get(pk=roster_pk)


def upcoming_sessions(roster):
    """Sessions of this roster that haven't started yet."""
    from scheduling.models import Session
    now = timezone.localtime()
    return Session.objects.filter(roster=roster).filter(
        Q(date__gt=now.date()) | Q(date=now.date(), start_time__gt=now.time())
    )


def _move_upcoming_sessions(roster):
    """Point upcoming sessions at roster.instructor. The requester fields are
    filled from the instructor exactly as ClassRoster.generate_sessions() does,
    and the reminder flags are cleared so the NEW instructor gets the 1-hour
    code (students and the In-Charge never get a duplicate: their emails and
    notifications are already de-duplicated per person). Saved one by one so
    cloud-sync change tracking (post_save) still sees each session."""
    new = roster.instructor
    name = new.get_full_name() if new else ''
    id_number = ((getattr(new, 'id_number', '') or new.display_name) if new else '')
    moved = 0
    for session in upcoming_sessions(roster):
        session.instructor = new
        session.requester_name = name
        session.requester_id_number = id_number
        session.reminder_sent = False
        session.roster_code_reminder_sent = False
        session.save(update_fields=['instructor', 'requester_name', 'requester_id_number',
                                    'reminder_sent', 'roster_code_reminder_sent'])
        moved += 1
    return moved


def apply_reassignment(roster, old_instructor_id, actor):
    """Everything that follows a change of roster.instructor (already saved).
    Call inside the transaction that read old_instructor_id via
    current_instructor_id(). Returns the number of upcoming sessions moved,
    or None if the instructor didn't actually change."""
    from accounts.models import ActivityLog, User
    from notifications import email_content, services as notify_service

    new = roster.instructor
    if (new.pk if new else None) == old_instructor_id:
        return None
    old = User.objects.filter(pk=old_instructor_id).first() if old_instructor_id else None

    moved = _move_upcoming_sessions(roster)

    old_name = email_content.person(old) or 'no instructor'
    new_name = email_content.person(new) or 'no instructor'
    log = ActivityLog.objects.create(
        actor=actor, action='roster_reassign',
        target_identifier=(roster.name or f'Roster #{roster.pk}')[:150],
        details=f'{email_content.person(actor) or "System"} reassigned roster {roster.name}: {old_name} → {new_name}',
    )
    # Unique per save (the log row id), so a retry of THIS change can't
    # duplicate, while a later reassignment of the same roster notifies again.
    event_key = f'roster_reassigned:{roster.pk}:{old_instructor_id}->{new.pk if new else None}:{log.pk}'

    if old is not None:
        notify_service.notify(
            [old], 'Class roster reassigned', email_content.roster_reassigned_message(roster, new),
            'roster_reassigned', lab=roster.lab, event_key=event_key,
            target_url=reverse('roster_list'),  # they can no longer open the roster itself
            email_context=email_content.roster_reassigned(roster, new),
        )
    if new is not None:
        notify_service.notify(
            [new], 'Class roster assigned to you', email_content.roster_assigned_message(roster),
            'roster_reassigned', lab=roster.lab, event_key=event_key,
            target_url=reverse('roster_detail', args=[roster.pk]),
            email_context=email_content.roster_assigned_to_you(roster, roster.students.count()),
        )
    return moved


def reassign_roster(roster, new_instructor, actor):
    """Set roster.instructor = new_instructor through the shared path above.
    Returns the number of upcoming sessions moved, or None if nothing changed."""
    from scheduling.models import ClassRoster
    with transaction.atomic():
        old_id = current_instructor_id(roster.pk)
        if old_id == (new_instructor.pk if new_instructor else None):
            return None
        locked = ClassRoster.objects.get(pk=roster.pk)
        locked.instructor = new_instructor
        locked.save(update_fields=['instructor'])
        return apply_reassignment(locked, old_id, actor)


def instructor_conflicts(roster, instructor):
    """Schedule clashes for `instructor` taking over `roster` (Instructor kind
    only: the roster's lab and section don't change). Rejected or archived
    rosters hold no slot, so they never conflict (same rule as
    scheduling.utils.roster_schedule_conflicts)."""
    from scheduling.utils import roster_schedule_conflicts
    if roster.status != 'active' or roster.approval_status not in ('pending', 'approved'):
        return []
    conflicts = roster_schedule_conflicts(
        lab=None, instructor=instructor, section=None,
        schedule_days=roster.schedule_days, start_time=roster.schedule_start_time,
        end_time=roster.schedule_end_time, valid_from=roster.schedule_valid_from,
        valid_until=roster.schedule_valid_until, exclude_pk=roster.pk,
    )
    return [c for c in conflicts if c['kind'] == 'Instructor']
