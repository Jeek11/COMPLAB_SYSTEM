import random
import string

from django.db.models import Q

CODE_CHARS = string.ascii_uppercase.replace('O', '').replace('I', '') + string.digits.replace('0', '').replace('1', '')

# Requester types that reserve a specific NUMBER of PCs against the lab's
# remaining capacity, instead of exclusively blocking the whole lab for
# their time slot the way Instructor/Student/Group requests do.
CAPACITY_BASED_TYPES = ('walk_in', 'override')


def generate_reservation_code(length=6):
    """
    Generates a short, human-typeable reservation code (avoids ambiguous
    characters like O/0 and I/1) that's unique across both pending requests
    and the official schedule.
    """
    from scheduling.models import Session, SessionRequest

    while True:
        code = ''.join(random.choices(CODE_CHARS, k=length))
        if not SessionRequest.objects.filter(reservation_code=code).exists() and \
           not Session.objects.filter(reservation_code=code).exists():
            return code


def lab_pc_capacity(lab, date, start_time, end_time, exclude_pk=None):
    """(usable, reserved, available) in this slot, regardless of power/Agent.

    Maintenance/issue PCs do not count; powered-off/Agent-offline PCs do.
    Existing approved sessions are honored, including legacy non-allocated
    sessions, so only genuinely free PCs are offered to new bookings.
    """
    from scheduling.allocation import allocation_plan
    plan = allocation_plan(lab, date, start_time, end_time, 'walk_in',
                           exclude_session_pk=exclude_pk)
    return plan['total'], plan['total'] - plan['available'], plan['available']


def cap_student_count(lab, student_count, requester_type=None):
    """(headcount to store, note or None) against the lab's ACTIVE,
    reservable PCs (registered + serviceable; Offline / Agent-disconnected
    PCs count; Inactive / Retired / maintenance / blocking-issue PCs do not).

    A reservation is never limited by the number of PCs: the room is booked
    for the time slot (one class per lab per slot), every student stays on
    the class list and in attendance, and students share PCs one after
    another (any free PC at check-in; one ID = one PC at a time). The
    headcount is always kept as is — Class, Individual and Group alike; a
    Group's headcount is still its shared code's check-in limit (distinct
    IDs). When there are more students than PCs only an informational note
    is returned: "30 students, 20 PCs: some students will need to share PCs."
    """
    total_pcs = len(eligible_pc_ids_for(lab))
    if student_count <= total_pcs:
        return student_count, None
    return student_count, sharing_note(student_count, total_pcs)


def eligible_pc_ids_for(lab):
    from scheduling.allocation import eligible_pc_ids
    return eligible_pc_ids(lab)


def sharing_note(student_count, total_pcs):
    """The one info note shown when a class is bigger than the lab."""
    return (f'{student_count} student{"s" if student_count != 1 else ""}, {total_pcs} PC{"s" if total_pcs != 1 else ""}: '
            'some students will need to share PCs.')



def roster_schedule_conflicts(lab, instructor, section, schedule_days, start_time, end_time,
                               valid_from, valid_until, exclude_pk=None):
    """Checks a Class Roster's proposed weekly schedule (day(s) + time
    range, repeating over [valid_from, valid_until]) for conflicts against
    every OTHER active, still-relevant roster (approval_status is 'pending'
    or 'approved' — a Rejected or Archived roster's old schedule no longer
    holds a slot) on three fronts, per the roster approval rules:

      - the INSTRUCTOR's schedule (same instructor, another class at an
        overlapping day/time)
      - the CLASSROOM's schedule (same lab, another class at an
        overlapping day/time)
      - the SECTION's schedule (same section — a section can't be in two
        classes at once)

    Returns a list of dicts, one per conflicting roster/front:
      {'kind': 'Instructor' | 'Classroom' | 'Section', 'roster': <ClassRoster>,
       'shared_days': ['mon', ...]}
    Empty list means the slot is free on all three fronts.

    `schedule_days` is the stored form ('mon,wed') or any iterable of day
    keys; it is normalized with labs.operating_schedule.parse_days, so a
    value can never be mistaken for single characters. Two rosters clash
    only if they share at least one day AND their times overlap AND their
    validity periods overlap (all three; touching end/start times do not
    overlap).
    """
    from labs.operating_schedule import parse_days
    from scheduling.models import ClassRoster

    days = set(parse_days(schedule_days))
    if not (days and start_time and end_time and valid_from and valid_until):
        return []

    candidates = ClassRoster.objects.filter(
        status='active', approval_status__in=('pending', 'approved'),
    ).exclude(schedule_days='')
    if exclude_pk:
        candidates = candidates.exclude(pk=exclude_pk)

    lookups = [('Classroom', Q(lab_id=lab.pk) if lab else None)]
    if instructor is not None:
        lookups.append(('Instructor', Q(instructor_id=instructor.pk)))
    if section:
        lookups.append(('Section', Q(section=section)))

    conflicts = []
    for kind, filt in lookups:
        if filt is None:
            continue
        for other in candidates.filter(filt):
            other_days = set(parse_days(other.schedule_days))
            shared_days = days & other_days
            if not shared_days:
                continue
            if not (other.schedule_start_time and other.schedule_end_time and
                    other.schedule_valid_from and other.schedule_valid_until):
                continue
            time_overlap = start_time < other.schedule_end_time and end_time > other.schedule_start_time
            date_overlap = valid_from <= other.schedule_valid_until and valid_until >= other.schedule_valid_from
            if time_overlap and date_overlap:
                # week order (Mon→Sun), not alphabetical
                conflicts.append({'kind': kind, 'roster': other, 'shared_days': parse_days(shared_days)})
    return conflicts


def roster_conflict_message(conflict):
    """One readable line naming the clashing roster, the shared day(s), its
    time, its laboratory and its validity period."""
    from scheduling.models import ClassRoster

    other = conflict['roster']
    days = ', '.join(ClassRoster.DAY_LABELS.get(d, d) for d in conflict['shared_days'])
    start = other.schedule_start_time.strftime('%I:%M %p').lstrip('0')
    end = other.schedule_end_time.strftime('%I:%M %p').lstrip('0')
    lab = other.lab.name if other.lab_id else 'no laboratory'
    period = f'{other.schedule_valid_from:%b %d, %Y} – {other.schedule_valid_until:%b %d, %Y}'
    return (
        f'{conflict["kind"]} conflict: "{other.name}" already meets on {days}, {start}–{end} '
        f'in {lab} ({period}). Choose another available day or time.'
    )


def lock_roster_schedule(lab_id=None, instructor_id=None):
    """Row locks that serialize roster saves/approvals which could clash:
    the Lab row (the same lock every reservation path already takes) and the
    instructor's account row. Call inside transaction.atomic(), then
    re-run roster_schedule_conflicts: a roster another request committed in
    the meantime is visible by then (MySQL/MariaDB run READ COMMITTED under
    Django), so two simultaneous submissions can't both take the same slot."""
    from django.contrib.auth import get_user_model
    from labs.models import Lab

    if lab_id:
        list(Lab.objects.select_for_update().filter(pk=lab_id).values_list('pk', flat=True))
    if instructor_id:
        list(get_user_model().objects.select_for_update().filter(pk=instructor_id).values_list('pk', flat=True))


def capacity_error(requester_type, lab, date, start_time, end_time, pcs_requested, exclude_pk=None):
    """Fail only if NO reservable, uncommitted PC capacity exists in the slot.

    Requests above capacity are accepted as potentially partial. Approval
    grants at most the remaining quantity (no PC numbers are pinned), so an
    Override can never over-commit the slot. Manual unlock remains separate.
    """
    _total, _used, available = lab_pc_capacity(
        lab, date, start_time, end_time, exclude_pk=exclude_pk,
    )
    if available == 0:
        return f'No available PC in {lab.name} for this time slot.'
    return None
