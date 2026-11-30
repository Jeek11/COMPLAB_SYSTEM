"""Numbers for the instructor dashboard's "Today's Attendance Summary" chart.

Uses the SAME calculation as the Attendance page (services), so the dashboard
can never disagree with it. Rules, per rostered session today:

* Not started yet  -> not counted at all (nobody is Absent or Late yet).
* Running          -> Present / Late as they log in; everyone else is
                      "Not yet logged in" (pending), never Absent.
* Ended            -> students with no login in the whole session are Absent.
"""
from accounts.attendance.policy import session_phase
from accounts.attendance.services import _instructor_session_attendance


def todays_attendance_summary(user, today):
    from scheduling.models import Session

    present = late = absent = pending = upcoming_students = 0
    sessions = Session.objects.filter(
        instructor=user, date=today, roster__isnull=False,
    ).select_related('roster', 'lab')
    for session in sessions:
        if session_phase(session) == 'upcoming':
            upcoming_students += session.roster.students.count()
            continue
        data = _instructor_session_attendance(session)
        present += data['present_count']
        late += data['late_count']
        absent += data['absent_count']
        pending += data.get('pending_count', 0)

    total = present + late + absent + pending
    return {
        'present': present, 'late': late, 'absent': absent, 'pending': pending,
        'total': total, 'upcoming_students': upcoming_students,
        'pct': round((present + late) / total * 100) if total else None,
    }


def session_class_attendance(session):
    """(attended, expected) attendance records for ONE class session.

    Per-class session attendance, the official definition (same rules as
    todays_attendance_summary above and the Attendance page):
      * only rostered class sessions have official attendance; a booking
        without a roster has no expected attendees -> (0, 0);
      * a class that has not started yet is not counted -> (0, 0);
      * expected = one record per enrolled student (present + late + absent
        + not-yet-logged-in), attended = present + late;
      * PC logins and manual marks are merged per student by normalised ID,
        and walk-ins/guests/overrides/non-members never count, so duplicates
        cannot inflate the figure and attended can never exceed expected.
    """
    if not session.roster_id or session_phase(session) == 'upcoming':
        return 0, 0
    data = _instructor_session_attendance(session)
    attended = data['present_count'] + data['late_count']
    expected = attended + data['absent_count'] + data.get('pending_count', 0)
    return attended, expected


def class_attendance_rate(per_session):
    """Attendance rate (%) from an iterable of (attended, expected) pairs:
    total attended records / total expected records x 100, rounded.
    0 when nothing is expected (no rostered class has started)."""
    attended = expected = 0
    for a, e in per_session:
        attended += a
        expected += e
    if not expected:
        return 0
    return min(round(attended / expected * 100), 100)
