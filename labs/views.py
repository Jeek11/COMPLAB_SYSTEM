import json
from urllib.parse import urlencode
from datetime import timedelta, datetime, timezone as dt_timezone
from django.views.generic import TemplateView, ListView, UpdateView, CreateView, DeleteView, FormView
from django.http import JsonResponse
from django.shortcuts import redirect, get_object_or_404, render
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.urls import reverse_lazy, reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.conf import settings
from accounts.mixins import RoleRequiredMixin, ModalFormMixin, ModalDetailMixin, modal_redirect, is_modal_request, bulk_delete
from labs.models import PC, Lab, InventoryItem, MaintenanceLog, EquipmentIssue, PCActivityLog
from labs.network import refresh_pc_statuses
from labs.privacy import resolve_site_label
from labs.operating_schedule import (
    capacity_hours, capacity_hours_on, closed_reason, hours_label, is_lab_open,
    operating_days_label, outside_schedule_note, utilization_pct,
)
from labs.forms import ReservationPCLoginForm, MaintenanceScheduleForm, LabForm, InventoryItemForm, PCForm, PCImportForm
from notifications import services as notify_service


def _local_day_bounds(day):
    """
    Returns (start, end) — timezone-aware datetime bounds [start, end) —
    for one local calendar day, in the project's active timezone
    (Asia/Manila). Accepts either a date object or a 'YYYY-MM-DD' string
    (e.g. straight from request.GET); returns (None, None) for anything
    that can't be parsed so callers can just skip filtering.

    Used INSTEAD OF Django's `__date=`/`__date__gte=` lookups (e.g.
    `captured_at__date=day`) wherever a query needs to match "everything
    on this local day". Those lookups ask the DATABASE to convert each
    stored UTC timestamp into the local timezone before comparing — on
    MySQL that means a `CONVERT_TZ(...)` call, which silently returns
    NULL (matching NOTHING, no error) if the server's named-timezone
    tables aren't loaded. That's the MySQL default on plain XAMPP/Laragon
    installs unless `mysql_tzinfo_to_sql` was run — a very easy thing to
    miss, and the likely cause behind "I filtered by today's date and
    nothing showed up" even though the data is right there.
    Computing the day's UTC boundaries here in Python and filtering with
    __gte/__lt sidesteps CONVERT_TZ entirely, so it works regardless of
    whatever timezone data the MySQL server does or doesn't have.
    """
    if day in (None, ''):
        return None, None
    if isinstance(day, str):
        from django.utils.dateparse import parse_date
        day = parse_date(day)
        if day is None:
            return None, None
    from datetime import datetime as _dt
    start = timezone.make_aware(_dt.combine(day, _dt.min.time()))
    return start, start + timedelta(days=1)


# Column sizes the PC check-in paths write into (no schema change: these
# just mirror the existing model field lengths).
ID_NUMBER_MAX_LENGTH = 50     # scheduling.SessionCheckIn.id_number / accounts.User.id_number
GUEST_NAME_MAX_LENGTH = 150   # scheduling.SessionCheckIn.guest_name / labs.PC.current_guest_name


from labs.agent_auth import is_valid_agent_secret  # noqa: E402  (timing-safe, rotation-aware)


# The lab rule (Admin: every lab; Lab In-Charge: only their own lab, nothing
# when no lab is assigned) is shared by every module: see labs/scope.py.
from labs.scope import NO_LAB_ASSIGNED, incharge_lab_id, scope_to_incharge_lab  # noqa: E402,F401


# admin main dashboard
class AdminDashboardView(RoleRequiredMixin, TemplateView):
    allowed_roles = ['admin']
    template_name = 'dashboard/admin.html'

    def get_context_data(self, **kwargs):
        from datetime import timedelta
        from django.contrib.auth import get_user_model
        from django.db.models import Q, Count
        from issues.models import Issue
        from scheduling.models import Session, SessionRequest
        from notifications.models import Notification
        from accounts.models import ActivityLog
        from labs.reports import _session_hours
        User = get_user_model()

        ctx = super().get_context_data(**kwargs)
        now = timezone.localtime(timezone.now())
        today = now.date()
        week_start = today - timedelta(days=today.weekday())  # Monday
        week_days = [week_start + timedelta(days=i) for i in range(7)]

        # --- top metric cards ---
        pcs = PC.objects.select_related('lab').active()     # inactive / retired PCs are not counted
        ctx['pcs'] = pcs
        # One conditional aggregate replaces 7 PC queries + 2 user queries.
        # Display state (labs.pc_state): the PC Condition if any, else the
        # automatic status, so the groups add up to the total.
        from labs.pc_state import state_counts
        pc_counts = state_counts(pcs)
        total_pcs = pc_counts['total']
        online_count = pc_counts['online']
        offline_count = pc_counts['offline']
        in_use_count = pc_counts['in_use']
        maintenance_count = pc_counts['maintenance']
        issue_count = pc_counts['issue']
        total_counts = User.objects.aggregate(
            students=Count('pk', filter=Q(role='student')),
            instructors=Count('pk', filter=Q(role='instructor')),
        )
        total_students = total_counts['students']
        total_instructors = total_counts['instructors']

        _week_start_bound, _ = _local_day_bounds(week_start)
        ctx['total_students'] = total_students
        ctx['new_students_this_week'] = User.objects.filter(
            role='student', date_joined__gte=_week_start_bound
        ).count()
        ctx['total_instructors'] = total_instructors
        ctx['new_instructors_this_week'] = User.objects.filter(
            role='instructor', date_joined__gte=_week_start_bound
        ).count()
        ctx['total_labs'] = Lab.objects.count()
        ctx['total_pcs'] = total_pcs
        ctx['online_count'] = online_count
        # Online PCs kept out of use (same rule as PC Power Status's Blocked);
        # here they already sit under Under Maintenance / Has Issue, never Available.
        from labs.pc_state import blocked_pc_ids
        ctx['blocked_count'] = len(blocked_pc_ids(pcs))
        ctx['offline_count'] = offline_count
        ctx['in_use_count'] = in_use_count
        ctx['maintenance_count'] = maintenance_count
        ctx['issue_count'] = issue_count
        ctx['open_issues_count'] = Issue.objects.filter(status='open').count()

        def pct(part):
            return round(part / total_pcs * 100) if total_pcs else 0

        ctx['in_use_pct'] = pct(in_use_count)
        ctx['online_pct'] = pct(online_count)
        ctx['maintenance_pct'] = pct(maintenance_count)
        ctx['issue_pct'] = pct(issue_count)
        ctx['offline_pct'] = pct(offline_count)

        # --- today's overview ---
        todays_sessions_qs = Session.objects.filter(date=today).select_related('instructor', 'lab')
        ctx['todays_sessions'] = todays_sessions_qs
        ctx['todays_sessions_count'] = todays_sessions_qs.count()
        ctx['active_sessions_count'] = todays_sessions_qs.filter(
            start_time__lte=now.time(), end_time__gte=now.time()
        ).count()
        ctx['pending_reservations_count'] = SessionRequest.objects.filter(status='pending').count()

        # --- class attendance: per-class session attendance (the official
        # definition shared with the In-Charge, Instructor and Analytics
        # dashboards): attended (present + late) / expected records over the
        # rostered classes that have started. Automatic PC logins verified
        # against the class plus authorized manual marks, one record per
        # student per class; guest and override unlocks never count.
        from accounts.attendance.dashboard import class_attendance_rate, session_class_attendance
        week_classes = Session.objects.filter(
            date__range=(week_days[0], week_days[-1]), roster__isnull=False,
        ).select_related('roster', 'lab')
        class_records = [(s.date, session_class_attendance(s)) for s in week_classes]
        todays_records = [pair for day, pair in class_records if day == today]
        ctx['todays_attendance'] = sum(attended for attended, _ in todays_records)
        ctx['todays_attendance_expected'] = sum(expected for _, expected in todays_records)
        ctx['todays_attendance_pct'] = class_attendance_rate(todays_records)

        # --- PC unlock activity (kept as its own metric; NOT attendance):
        # distinct identifiers with a pc_unlock entry today, as before ---
        _today_start, _today_end = _local_day_bounds(today)
        ctx['todays_pc_unlocks'] = ActivityLog.objects.filter(
            action='pc_unlock', created_at__gte=_today_start, created_at__lt=_today_end
        ).values('target_identifier').distinct().count()

        # --- daily attendance trend (this week, Mon-Sun): attended class records per day ---
        attendance_trend = [
            sum(attended for day, (attended, _) in class_records if day == d) for d in week_days
        ]
        ctx['attendance_trend_labels'] = json.dumps(['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'])
        ctx['attendance_trend_data'] = json.dumps(attendance_trend)

        # --- weekly lab usage (this week, % of total lab capacity booked) ---
        # Capacity counts each lab only on its own operating days
        # (labs.operating_schedule) — a lab closed on weekends adds nothing
        # to Saturday/Sunday capacity.
        labs_all = list(Lab.objects.all())
        # Load four weeks of schedule durations once, instead of issuing
        # a separate database query for each day and each week.
        from collections import defaultdict
        booked_hours_by_day = defaultdict(float)
        first_day = week_start - timedelta(days=21)
        last_day = week_start + timedelta(days=6)
        for sess in Session.objects.filter(date__range=(first_day, last_day)).only(
            'date', 'start_time', 'end_time'
        ):
            booked_hours_by_day[sess.date] += _session_hours(sess)

        lab_usage_trend = []
        for d in week_days:
            booked_hours = booked_hours_by_day[d]
            usage_pct = round(utilization_pct(booked_hours, capacity_hours_on(labs_all, d)))
            lab_usage_trend.append(min(usage_pct, 100))
        ctx['lab_usage_labels'] = json.dumps(['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'])
        ctx['lab_usage_data'] = json.dumps(lab_usage_trend)

        # --- monthly computer utilization (last 4 weeks, % avg) ---
        monthly_util = []
        for w in range(3, -1, -1):
            w_start = week_start - timedelta(days=7 * w)
            booked_hours = sum(
                booked_hours_by_day[w_start + timedelta(days=i)] for i in range(7)
            )
            week_capacity = sum(capacity_hours(lab, w_start, w_start + timedelta(days=6)) for lab in labs_all)
            util_pct = round(utilization_pct(booked_hours, week_capacity))
            monthly_util.append(min(util_pct, 100))
        ctx['monthly_util_labels'] = json.dumps(['Week 1', 'Week 2', 'Week 3', 'Week 4'])
        ctx['monthly_util_data'] = json.dumps(monthly_util)

        # --- recent activity (merged feed) ---
        activity = []
        for log in ActivityLog.objects.select_related('actor', 'pc').order_by('-created_at')[:8]:
            if log.action == 'pc_unlock':
                activity.append({
                    'icon': 'login', 'title': f'Student {log.target_identifier} logged in on {log.pc.pc_id if log.pc else "a PC"}',
                    'sub': log.pc.lab.name if log.pc else '', 'time': log.created_at,
                })
            elif log.action == 'register':
                activity.append({
                    'icon': 'user', 'title': f'New user registered: {log.target_identifier}',
                    'sub': '', 'time': log.created_at,
                })
        for req in SessionRequest.objects.filter(status='approved').select_related('lab').order_by('-created_at')[:5]:
            activity.append({
                'icon': 'calendar', 'title': f'Reservation approved for {req.lab.name}',
                'sub': req.requester_name, 'time': req.created_at,
            })
        for issue in Issue.objects.official().select_related('pc').order_by('-created_at')[:5]:
            activity.append({
                'icon': 'tool',
                'title': f'Maintenance request submitted for {issue.pc.pc_id if issue.pc else "equipment"}',
                'sub': issue.title, 'time': issue.created_at,
            })
        activity.sort(key=lambda a: a['time'], reverse=True)
        ctx['recent_activity'] = activity[:5]

        # --- notifications: this admin's own inbox ---
        # (Previously every user's system alerts, de-duplicated by title/
        # message/second. That still showed repeats whenever the per-recipient
        # copies straddled a second, and leaked other users' items.)
        ctx['recent_alerts'] = list(
            Notification.objects.filter(user=self.request.user).order_by('-created_at', '-pk')[:5]
        )

        # --- upcoming schedules (today, with ongoing/upcoming status) ---
        upcoming = []
        for s in todays_sessions_qs.order_by('start_time'):
            if s.start_time <= now.time() <= s.end_time:
                status = 'ongoing'
            elif s.start_time > now.time():
                status = 'upcoming'
            else:
                status = 'done'
            upcoming.append({'session': s, 'status': status})
        ctx['upcoming_schedules'] = upcoming

        return ctx


# Shared by ReservationPCLoginView (browser form, used when a student logs
# in from a separate reception/kiosk computer) and PCAgentLoginAPIView (JSON
# endpoint, used when the student types their ID/reservation code directly
# into the lock screen on the PC itself). Keeping this logic in one place
# means both entry points enforce identical rules — same reservation checks,
# same PC-unlock call, same activity log — they just differ in how the
# result gets back to the person (rendered form errors vs. a JSON reply).
def agent_pc(request, payload=None):
    """The PC an agent call is about.

    Agents send their registered lab name + PC id, which is the only thing that works
    from the cloud (every PC there shares the school's public IP). Old agents send
    nothing, so the source IP is used. On the lab server both exist, and if the source
    IP belongs to a DIFFERENT registered PC the call is refused (stops one PC speaking
    for another). Never creates a PC.
    """
    payload = payload or {}
    lab_name = (payload.get('lab_name') or request.GET.get('lab_name') or '').strip()
    pc_id = (payload.get('pc_id') or request.GET.get('pc_id') or '').strip()
    qs = PC.objects.select_related('lab', 'current_user')
    ip_pc = qs.filter(ip_address=request.META.get('REMOTE_ADDR')).first()
    if lab_name and pc_id:
        pc = qs.filter(lab__name=lab_name, pc_id=pc_id).first()
        if pc is not None and ip_pc is not None and ip_pc.pk != pc.pk:
            return None
        return pc
    return ip_pc


def verify_reservation_and_check_in(remote_addr, id_number, code, pc=None):
    """One ID = one PC at a time: logins for the same ID are serialised
    (labs.occupancy.id_login_lock), so two PCs submitting the same ID at the
    same moment cannot both get in. See _verify_reservation_and_check_in."""
    from labs.occupancy import BUSY_MESSAGE, id_login_lock
    with id_login_lock(id_number) as got:
        if not got:
            return {'ok': False, 'error': BUSY_MESSAGE}
        return _verify_reservation_and_check_in(remote_addr, id_number, code, pc=pc)


def _verify_reservation_and_check_in(remote_addr, id_number, code, pc=None):
    """
    Returns a dict:
      {'ok': True,  'pc': PC, 'session': Session, 'unlock_success': bool, 'unlock_detail': str}
      {'ok': False, 'error': str}
    Does NOT raise on "expected" failures (no PC, no matching reservation,
    etc.) — those come back as {'ok': False, 'error': ...} so callers can
    show them however fits their interface.
    """
    from accounts.models import ActivityLog
    from django.contrib.auth import get_user_model
    from labs.network import unlock_pc
    from scheduling.models import Session, SessionCheckIn

    id_number = (id_number or '').strip()
    code = (code or '').strip()

    # The lock-screen agent API has no form to cap these. Registered IDs
    # are at most 50 characters (User.id_number / SessionCheckIn.id_number),
    # so a longer value can never be valid; refuse it with a clear message
    # instead of letting the database truncate (or, in strict mode, reject) it.
    if len(id_number) > ID_NUMBER_MAX_LENGTH:
        return {'ok': False, 'error': f'That ID number is too long (maximum {ID_NUMBER_MAX_LENGTH} characters).'}

    if pc is None:
        pc = PC.objects.filter(ip_address=remote_addr).select_related('lab').first()
    if pc is None:
        # Including the detected remote_addr here (instead of just a generic
        # message) is deliberate: this is the ONE place a mismatched/changed
        # PC IP actually surfaces to a human, and it shows up right on the
        # lock screen the student/in-charge is already looking at — no need
        # to go dig through server console/logs on a separate machine to
        # find out what IP this PC is actually being seen as.
        return {'ok': False, 'error': f"This computer isn't registered in the system yet (server sees this PC's IP as {remote_addr}). Ask your Laboratory In-Charge to add it before it can be unlocked."}

    # A reservation code is shared by different sets of people depending on
    # how the booking was made:
    #  - Individual request (requester_type='student', no roster attached):
    #    only the requester's own ID works.
    #  - Instructor request with their class roster attached: any student on
    #    that roster can check in with the shared code — a whole-class booking.
    #  - Group-of-students request (requester_type='group'): the group isn't
    #    enumerated by name anywhere — ANY ID number works with the shared
    #    code, since one person filed it on behalf of the whole group.
    #  - Any request with a roster attached (regardless of type): roster
    #    members can also check in with the shared code, in addition to
    #    whatever the rule above allows.
    session = Session.objects.filter(
        reservation_code__iexact=code,
        lab=pc.lab,
    ).select_related('lab', 'instructor', 'roster').first()

    if session is None:
        return {'ok': False, 'error': 'No matching reservation for this lab. Check your ID and reservation code, or ask your Lab In-Charge.'}

    # Check-in IS the PC allocation (reservations hold a quantity, never PC
    # numbers — scheduling.allocation). Any PC in the reserved lab may be
    # taken if it is serviceable and connected; the per-reservation limit
    # (pcs_requested / student_count) is enforced further down. Pinned rows
    # written before quantity-based reservations are history only.
    from labs.pc_state import connection_block_reason, lifecycle_reason, unusable_reason
    if lifecycle_reason(pc):
        # Deactivated / retired (labs.pc_lifecycle): a clear reason on the lock screen.
        return {'ok': False, 'error': f'{lifecycle_reason(pc)} Please use another PC or ask the Lab In-Charge.'}
    if unusable_reason(pc):
        return {'ok': False, 'error': 'This computer is flagged for maintenance or an issue that blocks its use. '
                                      'Use another PC or ask the Lab In-Charge.'}
    from labs.pc_monitor import monitoring_enabled
    if monitoring_enabled() and connection_block_reason(pc):
        # Lab server only (it owns the heartbeat): an expired agent heartbeat
        # means the unlock cannot be delivered reliably. The cloud copy only
        # mirrors status, so it never refuses on this.
        return {'ok': False, 'error': (
            f'{pc.pc_id} is not connected to the lab server right now (no current PC agent heartbeat). '
            'Wait a moment and try again, use another PC, or ask the Lab In-Charge.'
        )}

    if not id_number:
        return {'ok': False, 'error': 'Please enter your Student/Instructor ID.'}

    # Concurrency guard: this ID number may already be actively logged in on
    # a DIFFERENT PC right now. SessionCheckIn.pc always reflects the last
    # machine that ID successfully checked into (see the update_or_create
    # below), so if that PC is still marked 'in_use', this same person is
    # currently occupying it — block a second, simultaneous login elsewhere
    # instead of silently letting them take over a second machine while the
    # first one stays live. Excludes THIS pc so re-submitting the login form
    # on the same machine (e.g. a double click, or refreshing after a
    # successful unlock) still works normally.
    # (labs.occupancy: the ID's OPEN check-in on a PC that is in use for
    # that reservation; a person who already left a PC that is now used by
    # someone else is not "on" it any more.)
    from labs.occupancy import active_pc_for_id, already_logged_in_message, log_blocked_login
    other_pc = active_pc_for_id(id_number, exclude_pc=pc)
    if other_pc is not None:
        log_blocked_login(id_number, pc, other_pc, via=f'reservation code {session.reservation_code}')
        return {'ok': False, 'error': already_logged_in_message(other_pc)}

    is_group_booking = session.requester_type == 'group'
    # Walk-in and Override reservations now book a specific NUMBER of PCs
    # in advance (see scheduling.utils.capacity_error) rather than a single
    # named person, so — just like Group bookings — their shared code
    # should work for any ID, capped at how many PCs were approved.
    is_capacity_booking = session.requester_type in ('walk_in', 'override')
    is_shared_code_booking = is_group_booking or is_capacity_booking
    is_primary_requester = id_number.lower() == (session.requester_id_number or '').strip().lower()
    roster_student = None
    if not is_primary_requester and session.roster_id:
        roster_student = session.roster.students.filter(id_number__iexact=id_number).first()

    User = get_user_model()
    walk_in_account = None
    if not is_shared_code_booking and not is_primary_requester and roster_student is None:
        # Not the requester, not a group/walk-in/override booking, not on
        # this session's roster — they have no claim on this specific
        # reservation. Only a Class (instructor) reservation has a WALK-IN
        # path: any other registered, active account may still use a PC
        # during that class's slot, but only if the laboratory currently
        # has an available (working, not-already-in-use) PC — a reservation
        # guarantees a slot for the people it was actually made for, not
        # for anyone who happens to be in the room. Individual bookings
        # don't get a walk-in path either: an Individual code is for
        # exactly one person. (Group/Walk-in/Override bookings already
        # accept any ID up to their own cap, handled above.)
        if session.requester_type != 'instructor':
            return {'ok': False, 'error': 'No matching reservation for this lab. Check your ID and reservation code, or ask your Lab In-Charge.'}

        walk_in_account = User.objects.filter(id_number__iexact=id_number).first()
        if walk_in_account is None:
            return {'ok': False, 'error': 'No matching reservation for this lab. Check your ID and reservation code, or ask your Lab In-Charge.'}
        if not walk_in_account.is_active:
            return {'ok': False, 'error': 'Your account has been deactivated. Ask your Admin or Lab In-Charge for assistance.'}

        from labs.pc_state import usable
        from labs.pc_monitor import power_q
        working_pcs = usable(PC.objects.filter(lab=pc.lab)).exclude(power_q('offline')).count()
        occupied_pcs = PC.objects.filter(power_q('in_use'), lab=pc.lab).count()
        if working_pcs <= 0 or occupied_pcs >= working_pcs:
            return {'ok': False, 'error': (
                'This laboratory is at full capacity right now — no available computers for walk-in access. '
                'Please try again later or ask your Lab In-Charge.'
            )}

    if is_shared_code_booking:
        cap = (session.pcs_requested if is_capacity_booking else session.student_count) or 0
        unit = 'PC' if is_capacity_booking else 'student'
        # Compare against everyone ELSE already checked in (not the raw
        # total), and do this on every attempt — not just a person's first
        # one. Previously this whole check was skipped for anyone with an
        # existing SessionCheckIn row, which meant lowering student_count/
        # pcs_requested after people had already checked in (e.g. editing a
        # reservation from 2 students down to 1) never actually revoked
        # anyone's access: whoever had already checked in could keep
        # re-entering indefinitely regardless of the new, lower cap.
        # Excluding "self" is still necessary so a legitimate repeat login
        # doesn't count its own earlier check-in against itself.
        others_checked_in = session.check_ins.exclude(id_number__iexact=id_number).count()
        if cap > 0 and others_checked_in >= cap:
            return {'ok': False, 'error': (
                f"This reservation's check-in limit ({cap} {unit}{'s' if cap != 1 else ''}) has already been "
                "reached. If that count is wrong, ask your Admin or Lab In-Charge to update the request."
            )}

    if session.instructor is None:
        return {'ok': False, 'error': (
            'Your reservation was found, but this ID isn\u2019t linked to a registered account yet. '
            'Ask your Admin or Lab In-Charge to register your account before you can log in here.'
        )}

    if not session.instructor.is_active:
        return {'ok': False, 'error': 'Your account has been deactivated. Ask your Admin or Lab In-Charge for assistance.'}

    now = timezone.localtime()
    if session.date != now.date():
        return {'ok': False, 'error': f"This reservation is for {session.date.strftime('%B %d, %Y')}, not today."}
    if not (session.start_time <= now.time() <= session.end_time):
        return {'ok': False, 'error': f"This reservation is only valid from {session.start_time.strftime('%H:%M')} to {session.end_time.strftime('%H:%M')}."}
    # Closed day (labs.operating_schedule): no normal self-service check-in,
    # whatever the reservation says — e.g. a booking made before an Admin
    # closed this day. Only the staff-only Override Check-In / Manual Unlock
    # (logged as authorized exceptions) can grant access on a closed day.
    from labs.operating_schedule import is_operating_day
    if not is_operating_day(pc.lab, now.date()):
        return {'ok': False, 'error': (
            f"{pc.lab.name} is closed today ({now.strftime('%A')}). It is open {pc.lab.schedule_label}. "
            "Ask your Lab In-Charge for assistance."
        )}

    from django.conf import settings as _settings
    if getattr(_settings, 'CLOUD_SYNC_ROLE', 'edge') == 'cloud':
        # The cloud cannot reach the PC from outside the school network. The agent unlocks
        # itself as soon as this call answers ok, so there is nothing to push.
        success, detail = True, 'Unlocked by the PC agent itself (the cloud cannot reach the PC).'
    else:
        success, detail = unlock_pc(pc)

    # Human-readable label + resolved account, worked out either way so it
    # can be used both in the success path below and in the ActivityLog
    # entry for a failed unlock.
    if is_primary_requester:
        checkin_type = 'requester'
        checked_in_user = session.instructor
        checked_in_name = session.requester_name
    elif roster_student and roster_student.student_id:
        checkin_type = 'roster'
        checked_in_user = roster_student.student
        checked_in_name = roster_student.full_name
    elif roster_student:
        checkin_type = 'roster'
        checked_in_user = None  # roster entry isn't linked to a registered account
        checked_in_name = roster_student.full_name
    elif is_group_booking:
        checkin_type = 'group'
        checked_in_user = User.objects.filter(id_number__iexact=id_number).first() or session.instructor
        checked_in_name = f'{session.requester_name} — group member'
    elif is_capacity_booking:
        checkin_type = session.requester_type  # 'walk_in' or 'override' — same labels used by the live check-in features
        checked_in_user = User.objects.filter(id_number__iexact=id_number).first() or session.instructor
        label = 'Walk-in' if session.requester_type == 'walk_in' else 'Override'
        checked_in_name = f'{id_number} — {label} reservation ({session.requester_name})'
    else:
        checkin_type = 'walk_in'
        checked_in_user = walk_in_account
        checked_in_name = f"{walk_in_account.display_name} — walk-in"

    if not success:
        # The unlock signal never actually reached this PC's agent — most
        # likely nobody has started the agent on that machine yet (or its
        # IP on file no longer matches). The person's ID/reservation WAS
        # verified, but nobody can be sitting at a screen that's still
        # locked, so don't record a check-in or mark the PC "in use" for a
        # session that doesn't really exist. Previously this recorded the
        # check-in and flipped the PC to "in use" regardless of `success`,
        # which is exactly how a PC could end up stuck showing "in use by
        # <name>" even though nobody ever actually got in — including from
        # this same machine's own browser, if its agent wasn't running.
        ActivityLog.objects.create(
            actor=None,
            action='pc_unlock',
            target_identifier=id_number,
            pc=pc,
            details=(
                f"{checked_in_name} ({id_number}) was verified for {pc.pc_id} ({pc.lab.name}) via "
                f"reservation {session.reservation_code}, but the unlock command didn't run: {detail}. "
                "No check-in was recorded and the PC was left as-is."
            ),
        )
        return {
            'ok': False,
            'error': (
                f"You were verified, but {pc.pc_id} couldn't be unlocked ({detail}). "
                "Ask your Lab In-Charge to check that the PC agent is running there, then try again."
            ),
        }

    # Every successful check-in — not just group bookings — is now recorded
    # as a SessionCheckIn, tagged with how they got in (requester/roster/
    # group/walk-in) and the actual resolved account. This is the canonical
    # "who really used a PC during this reservation" transaction log, used
    # by the Attendance Report to show walk-ins as their own section instead
    # of folding them into the requester's name.
    # One open check-in per PC: whoever used this PC before has left it.
    # This ID's own row is (re)opened on this PC.
    from labs.occupancy import close_open_checkins
    close_open_checkins(pc, keep_id=id_number)
    SessionCheckIn.objects.update_or_create(
        session=session, id_number=id_number,
        defaults={'checkin_type': checkin_type, 'student': checked_in_user, 'pc': pc,
                  'checked_out_at': None, 'ended_by': None},
    )

    pc.status = 'in_use'
    pc.last_active = timezone.now()
    pc.current_user = checked_in_user
    pc.current_session = session
    pc.current_login_via_override = False
    pc.manual_access_expires_at = None
    pc.current_guest_name = ''
    pc.save(update_fields=['status', 'last_active', 'current_user', 'current_session', 'current_guest_name', 'current_login_via_override', 'manual_access_expires_at'])

    ActivityLog.objects.create(
        actor=checked_in_user,
        action='pc_unlock',
        target_identifier=id_number,
        pc=pc,
        details=f"{checked_in_name} ({id_number}) checked in with reservation {session.reservation_code} — unlocked {pc.pc_id} ({pc.lab.name})."
    )

    return {
        'ok': True,
        'pc': pc,
        'session': session,
        'checked_in_name': checked_in_name,
        'checkin_type': checkin_type,
        'unlock_success': success,
        'unlock_detail': detail,
    }


# the lock screen shown on a lab computer itself — the person enters the
# Student/Instructor ID and reservation code that the Admin/Lab In-Charge
# gave them when their walk-in request was approved. This is deliberately
# NOT behind RoleRequiredMixin/LoginRequiredMixin: it's the page someone
# sees before they're identified at all, and it never grants access to the
# web management system, only to the physical PC it's running on.
#
# NOTE: this browser-based page is kept for labs that use a separate
# reception/kiosk computer for check-in. If students log in directly on the
# lock screen of the (currently locked) lab PC itself, see
# PCAgentLoginAPIView below instead — the lock screen can't show a normal
# browser page since it deliberately blocks all other access to the PC.
class ReservationPCLoginView(FormView):
    template_name = 'labs/pc_login.html'
    form_class = ReservationPCLoginForm

    def _resolve_pc(self):
        ip = self.request.META.get('REMOTE_ADDR')
        return PC.objects.filter(ip_address=ip).select_related('lab').first()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['pc'] = self._resolve_pc()
        return ctx

    def form_valid(self, form):
        result = verify_reservation_and_check_in(
            self.request.META.get('REMOTE_ADDR'),
            form.cleaned_data['id_number'],
            form.cleaned_data['reservation_code'],
        )

        if not result['ok']:
            form.add_error(None, result['error'])
            return self.form_invalid(form)

        pc = result['pc']
        session = result['session']
        messages.success(self.request, f"Welcome, {result['checked_in_name']}. Unlocking {pc.pc_id}...")

        return redirect('pc_login')


# JSON endpoint used by the lab_pc_agent running ON the lab PC itself, for
# labs where students type their ID/reservation code directly into the lock
# screen (instead of a separate reception/kiosk computer running the
# browser-based ReservationPCLoginView above). The request is expected to
# originate from the same machine's agent process, so REMOTE_ADDR here is
# that PC's own IP — the identical IP-based PC lookup used everywhere else,
# just reached over JSON instead of an HTML form. CSRF-exempt because this
# is a machine-to-machine call from a local agent process, not a browser
# session; PC_AGENT_SHARED_SECRET (checked the same way the agent checks
# incoming unlock/lock requests) is what stands in for a login here.
@csrf_exempt
def pc_agent_login_api(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST only'}, status=405)

    from django.conf import settings

    try:
        payload = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid JSON body'}, status=400)

    if not is_valid_agent_secret(payload.get('secret')):
        return JsonResponse({'ok': False, 'error': 'invalid secret'}, status=403)

    pc = agent_pc(request, payload)
    if pc is None and (payload.get('lab_name') or payload.get('pc_id')):
        return JsonResponse({'ok': False, 'error': 'This computer is not registered under that lab and PC name. Ask your Laboratory In-Charge to check it.'}, status=200)
    result = verify_reservation_and_check_in(
        request.META.get('REMOTE_ADDR'),
        payload.get('id_number', ''),
        payload.get('reservation_code', ''),
        pc=pc,
    )

    if not result['ok']:
        return JsonResponse({'ok': False, 'error': result['error']}, status=200)

    return JsonResponse({
        'ok': True,
        'pc_id': result['pc'].pc_id,
        'student_name': result['checked_in_name'],
        'unlock_success': result['unlock_success'],
        'unlock_detail': result['unlock_detail'],
        # HH:MM:SS the reservation ends — the agent uses this to schedule an
        # automatic re-lock locally, without needing to keep polling the
        # server. Combined with today's date since Session.date is always
        # "today" by the time verify_reservation_and_check_in accepts it.
        'session_end_time': result['session'].end_time.strftime('%H:%M:%S'),
        # The server's own current wall-clock time (Asia/Manila), sent so the
        # agent can measure its OWN clock's drift/offset against the server
        # instead of trusting the lab PC's local Windows clock outright.
        # Without this, a lab PC with a wrong/drifted system clock schedules
        # the warning + auto-relock against the wrong moment in real time.
        'server_time': timezone.localtime().strftime('%H:%M:%S'),
    })


# JSON endpoint the lab_pc_agent calls (typically once at startup, and
# whenever it shows the lock screen) to find out its OWN registered name —
# the "PC 01"-style label shown on the lock screen BEFORE anyone has logged
# in, so it never has to be hand-typed into agent_config.json and drift out
# of sync with what's actually set for this PC in the admin panel (Manage
# PCs -> Edit). Same shared-secret + IP-based PC lookup as the other
# pc-agent-* endpoints; GET is fine since this is a read-only lookup, but
# the secret is still required so a random device on the network can't
# fish for lab PC names.
@csrf_exempt
def pc_agent_info_api(request):
    from django.conf import settings

    payload = {}
    secret = request.GET.get('secret') if request.method == 'GET' else None
    if secret is None:
        try:
            payload = json.loads(request.body or b'{}')
        except (ValueError, TypeError):
            payload = {}
        secret = payload.get('secret')

    if not is_valid_agent_secret(secret):
        return JsonResponse({'ok': False, 'error': 'invalid secret'}, status=403)

    pc = agent_pc(request, payload)
    if pc is None:
        return JsonResponse({'ok': False, 'error': 'PC not registered'}, status=200)

    lab = pc.lab
    now = timezone.localtime()
    lab_is_open = is_lab_open(lab, now)

    return JsonResponse({
        'ok': True,
        'pc_id': pc.pc_id,
        'lab_name': lab.name,
        # Used by the lock screen to show a "Laboratory Closed" badge and
        # disable the ID/Reservation Code fields for normal self-service
        # login outside the lab's operating hours (Manage Labs). This is
        # informational/UI-only on the agent side — it does NOT affect
        # Override Check-In or Manual Unlock, which the server sends
        # straight to this same PC's /unlock endpoint regardless of what
        # this lock screen shows or has disabled (see labs/network.py
        # unlock_pc()/lock_pc() and scheduling._slot_error's matching
        # exemption for those two flows on the booking side).
        # Day-aware since operating days became configurable: False on a
        # closed day as well as outside opening–closing time. Normal
        # check-in on a closed day is also refused server-side
        # (_verify_reservation_and_check_in), whatever the screen shows.
        'lab_is_open': lab_is_open,
        'lab_hours': hours_label(lab),
        'lab_days': operating_days_label(lab),
        'lab_closed_reason': closed_reason(lab, now),
    })


# JSON endpoint used by the lab_pc_agent while a PC is UNLOCKED — it calls
# this every `activity_report_interval_seconds` (agent_config.json) with
# the current foreground window's title bar text. This is the closest
# thing this system does to "what is the student doing" tracking: no
# keystrokes, no screenshots, no page HTML/URLs — just whatever text
# Windows itself puts in the active window's title bar (for a browser
# that's normally "Page Title - Browser Name"). Same shared-secret auth
# and same IP-based PC lookup as the other pc-agent-* endpoints.
@csrf_exempt
def pc_agent_activity_api(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST only'}, status=405)

    from django.conf import settings

    try:
        payload = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid JSON body'}, status=400)

    if not is_valid_agent_secret(payload.get('secret')):
        return JsonResponse({'ok': False, 'error': 'invalid secret'}, status=403)

    pc = agent_pc(request, payload)
    if pc is None:
        return JsonResponse({'ok': False, 'error': 'PC not registered'}, status=200)

    # Log activity for a PC the server thinks is actually in active use —
    # either by an authenticated account (pc.current_user), or by a Manual
    # Unlock / offline-tool walk-in guest (pc.current_guest_name, typed and
    # unverified — see manual_unlock_log_api). Both are blank/None for a PC
    # that isn't currently unlocked for anyone (e.g. a stray call landing
    # right as a session just ended) — skip in that case, there's no one to
    # attribute the sample to.
    if pc.current_user is None and not pc.current_guest_name:
        return JsonResponse({'ok': True, 'skipped': 'no active session for this PC'})

    window_title = (payload.get('window_title') or '').strip()[:500]
    page_url = (payload.get('page_url') or '').strip()[:500]

    PCActivityLog.objects.create(
        pc=pc,
        student=pc.current_user,
        guest_name=pc.current_guest_name or '',
        session=pc.current_session,
        window_title=window_title,
        page_url=page_url,
        via_override=pc.current_login_via_override,
    )

    # Bump last_active on every real activity ping, not just at
    # login/unlock time. Without this, last_active only ever reflects when
    # the session STARTED — so a PC still being genuinely used could get
    # wrongly swept up by release_expired_pc_sessions()'s fallback check
    # (last_active + STALE_PC_FALLBACK_HOURS) for guest/no-session PCs,
    # even while someone is actively on it. update_fields keeps this a
    # cheap single-column write, safe to do on every ping.
    pc.last_active = timezone.now()
    pc.save(update_fields=['last_active'])

    return JsonResponse({'ok': True})


# Called by the agent whenever it re-locks a PC — either because the
# reservation's end_time was reached (automatic) or because the student
# clicked "Lock Now" on the little always-on-visible mini panel (manual,
# for when they're done early). Either way this just clears the PC's
# "currently in use" tracking server-side so status pages/admin reflect
# reality; the actual re-locking of the screen happens locally in the
# agent regardless of whether this call succeeds.
@csrf_exempt
def pc_agent_end_session_api(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST only'}, status=405)

    from django.conf import settings
    from accounts.models import ActivityLog

    try:
        payload = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid JSON body'}, status=400)

    if not is_valid_agent_secret(payload.get('secret')):
        return JsonResponse({'ok': False, 'error': 'invalid secret'}, status=403)

    pc = agent_pc(request, payload)
    if pc is None:
        return JsonResponse({'ok': False, 'error': 'PC not registered'}, status=200)

    reason = payload.get('reason', 'manual')  # 'manual', 'expired', 'remote_lock', or 'override'
    session = pc.current_session
    user = pc.current_user

    if session is not None or user is not None:
        if reason == 'expired':
            detail_msg = f"{pc.pc_id} ({pc.lab.name}) re-locked — reservation time ended."
        elif reason == 'remote_lock':
            detail_msg = (
                f"{pc.pc_id} ({pc.lab.name}) locked remotely by a Lab In-Charge "
                f"(Manual PC Control tool)."
            )
        elif reason == 'override':
            detail_msg = (
                f"{pc.pc_id} ({pc.lab.name}) session ended — Admin/In-Charge Override "
                f"took over this PC after the on-screen warning countdown."
            )
        else:
            detail_msg = f"{pc.pc_id} ({pc.lab.name}) locked by the student (session ended early)."

        ActivityLog.objects.create(
            actor=user,
            action='pc_lock',
            target_identifier=session.requester_id_number if session else '',
            pc=pc,
            details=detail_msg,
        )

    from labs.occupancy import close_open_checkins
    close_open_checkins(pc)
    pc.status = 'online'
    pc.current_user = None
    pc.current_session = None
    pc.current_guest_name = ''
    pc.manual_access_expires_at = None
    pc.current_login_via_override = False
    pc.save(update_fields=['status', 'current_user', 'current_session', 'current_guest_name', 'manual_access_expires_at', 'current_login_via_override'])

    return JsonResponse({'ok': True})


# Called by the agent when a student clicks "Log Out" on the PC itself, or
# when the agent's own scheduled auto-relock timer fires because the
# reservation's end_time passed. Either way, this just marks the PC as no
# longer in use server-side — the actual re-locking of the screen is a
# purely local decision the agent already made before calling this; this
# endpoint exists so the admin dashboard / PC status view reflects reality.
@csrf_exempt
def pc_agent_logout_api(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST only'}, status=405)

    from django.conf import settings
    from accounts.models import ActivityLog

    try:
        payload = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid JSON body'}, status=400)

    if not is_valid_agent_secret(payload.get('secret')):
        return JsonResponse({'ok': False, 'error': 'invalid secret'}, status=403)

    pc = agent_pc(request, payload)
    if pc is None:
        return JsonResponse({'ok': False, 'error': 'PC not registered'}, status=200)

    previous_user = pc.current_user
    reason = payload.get('reason', 'manual')  # 'manual' or 'expired'

    # 'locked' is not one of PC.STATUS's choices (only online/offline/in_use/
    # maintenance/issue exist) — using it here left the PC uncounted in every
    # status metric and unstyled on the status pill. 'online' ("Available")
    # is what every sibling endpoint (pc_agent_end_session_api, force-release,
    # the stale-session sweeper) already uses for "screen locked, nobody on
    # it, ready for the next person" — so match that here too.
    from labs.occupancy import close_open_checkins
    close_open_checkins(pc)
    pc.status = 'online'
    pc.current_user = None
    pc.current_session = None
    pc.current_guest_name = ''
    pc.manual_access_expires_at = None
    pc.current_login_via_override = False
    pc.last_active = timezone.now()
    pc.save(update_fields=['status', 'current_user', 'current_session', 'current_guest_name', 'manual_access_expires_at', 'current_login_via_override', 'last_active'])

    ActivityLog.objects.create(
        actor=previous_user,
        action='pc_lock',
        target_identifier=previous_user.display_name if previous_user else '',
        pc=pc,
        details=(
            f"{pc.pc_id} ({pc.lab.name}) re-locked — reservation time ended."
            if reason == 'expired' else
            f"{pc.pc_id} ({pc.lab.name}) locked by student (logged out)."
        )
    )

    return JsonResponse({'ok': True})


# Called by lab_pc_agent/manual_unlock.html — the standalone, no-login HTML
# tool that Lab In-Charges open to unlock a PC *directly* through its agent
# (IP + shared secret) when the CompuLab server itself is unreachable. That
# tool's own "Unlock PC" button already talks straight to the agent and
# does not depend on this endpoint at all — a PC can still be unlocked for
# a guest even while the server is down. This endpoint's only job is the
# separate, best-effort step of recording that guest access in the system's
# access log, tried right after the direct unlock and again whenever the
# tool is later able to reach the server. Because there is no login on that
# offline tool, the "Lab In-Charge name" here is a typed, unverified string
# (not tied to an authenticated account) — logged as such rather than
# attributed to a real actor, so the audit trail stays honest about what it
# actually knows.
@csrf_exempt
def manual_unlock_log_api(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST only'}, status=405)

    from django.conf import settings
    from accounts.models import ActivityLog
    from scheduling.models import Session, SessionCheckIn

    try:
        payload = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid JSON body'}, status=400)

    if not is_valid_agent_secret(payload.get('secret')):
        return JsonResponse({'ok': False, 'error': 'invalid secret'}, status=403)

    claimed_ip = (payload.get('pc_ip') or '').strip()
    guest_name = (payload.get('guest_name') or '').strip()
    incharge_name = (payload.get('incharge_name') or '').strip()

    if not guest_name or not incharge_name:
        return JsonResponse({'ok': False, 'error': 'guest_name and incharge_name are both required'}, status=400)
    # This reports an unlock that ALREADY happened offline, so it is never
    # refused for length (that would lose the audit record). The stored name
    # is cut to the column size, exactly what MariaDB does today.
    typed_guest_name = guest_name  # full text kept in the audit details below
    guest_name = guest_name[:GUEST_NAME_MAX_LENGTH]

    # Identify the PC the same way every other agent endpoint does
    # (agent_pc): by its registered lab/PC name when sent, otherwise by the
    # address the request actually came from. A `pc_ip` in the body is only
    # a legacy hint and must agree; it is never proof of identity on its
    # own, so one PC (or any other device) cannot file a report for another.
    pc = agent_pc(request, payload)
    if pc is None:
        return JsonResponse({
            'ok': False,
            'error': 'This report could not be matched to the computer that sent it. Send it from the '
                     'unlocked PC itself, or include its registered lab_name and pc_id.',
        }, status=200)
    if claimed_ip and claimed_ip != (pc.ip_address or ''):
        return JsonResponse({'ok': False, 'error': 'pc_ip does not match the reporting computer'}, status=403)

    now = timezone.localtime()
    active_session = Session.objects.filter(
        lab=pc.lab, date=now.date(), start_time__lte=now.time(), end_time__gte=now.time(),
    ).order_by('start_time').first()

    guest_id_number = f"GUEST-{pc.pc_id}-{int(timezone.now().timestamp())}"
    from labs.occupancy import close_open_checkins
    close_open_checkins(pc)
    SessionCheckIn.objects.update_or_create(
        session=active_session, id_number=guest_id_number,
        defaults={'checkin_type': 'guest', 'student': None, 'guest_name': guest_name, 'pc': pc},
    )

    pc.status = 'in_use'
    pc.last_active = timezone.now()
    pc.current_user = None
    pc.current_guest_name = guest_name
    pc.current_session = active_session
    pc.current_login_via_override = False
    pc.manual_access_expires_at = None  # stand-alone emergency unlock has its own control
    pc.save(update_fields=['status', 'last_active', 'current_user', 'current_guest_name', 'current_session', 'current_login_via_override', 'manual_access_expires_at'])

    ActivityLog.objects.create(
        actor=None,
        action='pc_unlock',
        target_identifier=guest_id_number,
        pc=pc,
        details=(
            f'Emergency Manual Unlock (offline tool — used because the CompuLab server could not be reached '
            f'at the time of unlock): walk-in guest "{typed_guest_name}" was granted access to {pc.pc_id} ({pc.lab.name}). '
            f'Lab In-Charge name entered on the offline tool (typed, not verified via login): "{incharge_name}". '
            + (f'Overlapping reservation {active_session.reservation_code}.' if active_session else 'No active reservation.')
        )
    )

    return JsonResponse({'ok': True})


# How often PC Power Status re-reads pc_status_api (static/js/dashboard.js
# reads it from the page, the Live Lab Usage card shows it: "Live · 10s").
PC_STATUS_LIVE_REFRESH_SECONDS = 10


class PCStatusView(RoleRequiredMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/pc_status.html'

    def get_context_data(self, **kwargs):
        from django.conf import settings
        from django.db.models import Q
        from accounts.models import ActivityLog
        ctx = super().get_context_data(**kwargs)
        from cloud_sync import agents
        agents.expire_stale_on_cloud()

        user = self.request.user
        lab_id = self.request.GET.get('lab', '')
        status_filter = self.request.GET.get('status', '')
        day = self.request.GET.get('day', '')
        q = self.request.GET.get('q', '').strip()

        labs_qs = Lab.objects.order_by('name')
        pcs_qs = PC.objects.select_related('lab', 'current_user', 'current_session', 'agent_state')

        # Lab In-charge only ever sees their own assigned lab — same scoping
        # rule used by refresh_pc_status_view.
        if user.role == 'incharge':
            own = incharge_lab_id(user)
            labs_qs = labs_qs.filter(pk=own)
            pcs_qs = pcs_qs.filter(lab_id=own)
            # a tampered ?lab= is ignored; with no lab assigned this is an id
            # that matches no lab, so every part of the page (cards, Live Lab
            # Usage, distribution, PC list, day lookup, recent activity) is
            # empty instead of falling back to every lab
            lab_id = str(own)
        elif not str(lab_id).isdigit():
            lab_id = ''  # ?lab=abc is ignored, not a 500
        ctx['no_lab_assigned'] = user.role == 'incharge' and not user.assigned_lab_id

        # Inactive / Retired PCs (labs.pc_lifecycle) are never counted: the
        # cards, donut and Live Lab Usage use active PCs only. The PC list
        # shows them only with "Show inactive" (?inactive=1), badged.
        all_scoped_pcs = pcs_qs
        pcs_qs = pcs_qs.active()
        show_inactive = self.request.GET.get('inactive') == '1'
        ctx['show_inactive'] = show_inactive
        ctx['inactive_pc_count'] = all_scoped_pcs.not_active().filter(
            **({'lab_id': lab_id} if lab_id else {})).count()

        ctx['all_labs'] = labs_qs
        ctx['status_choices'] = [("online", "Available"), ("blocked", "Blocked"), ("offline", "Offline"), ("in_use", "In Use")]
        # the In-Charge dashboard's cards add two list filters (not dropdown states)
        ctx['card_filter_label'] = {'available': 'Available for use (not restricted)',
                                    'restricted': 'Restricted PCs'}.get(status_filter, '')
        ctx['selected_lab'] = lab_id
        ctx['selected_status'] = status_filter
        ctx['selected_day'] = day
        ctx['search_query'] = q
        ctx['filtered'] = bool(lab_id or status_filter or day or q or show_inactive)
        ctx['day_mode'] = bool(day)
        ctx['auto_check_interval_seconds'] = getattr(settings, 'PC_STATUS_CHECK_INTERVAL_SECONDS', 60)

        # ---- top summary metrics — scoped by lab (if chosen) but not by the
        # status filter, so the cards stay meaningful while the table below
        # is narrowed down to one status. ----
        metric_base = pcs_qs
        if lab_id:
            metric_base = metric_base.filter(lab_id=lab_id)
        # This page shows connectivity/session status only. Inventory, issues,
        # maintenance, and PC.condition remain managed by their own workflows.
        # Same connectivity counting as Manage Labs (labs.pc_state): each
        # registered PC once, by its automatic status — a PC with an issue
        # or with no agent data still counts as Offline when it is offline.
        from labs.pc_state import connectivity_counts
        counts = connectivity_counts(metric_base)
        total_pcs = counts['total']
        # An online PC kept out of use is Blocked, not Available; the four
        # buckets add up to every PC (labs.pc_state.connectivity_counts).
        available_count = counts['available']
        blocked_count = counts['blocked']
        in_use_count = counts['in_use']
        offline_count = counts['offline']
        online_pcs_count = counts['online'] + in_use_count
        maintenance_count = issue_count = 0

        def pct(part):
            return round(part / total_pcs * 100) if total_pcs else 0

        ctx.update({
            'total_pcs': total_pcs,
            'online_pcs_count': online_pcs_count, 'online_pcs_pct': pct(online_pcs_count),
            'available_count': available_count, 'available_pct': pct(available_count),
            'blocked_count': blocked_count, 'blocked_pct': pct(blocked_count),
            'in_use_count': in_use_count, 'in_use_pct': pct(in_use_count),
            'offline_count': offline_count, 'offline_pct': pct(offline_count),
            'maintenance_count': maintenance_count, 'maintenance_pct': pct(maintenance_count),
            'issue_count': issue_count, 'issue_pct': pct(issue_count),
        })

        # ---- Closed-lab indicator — which labs are currently outside their
        # opening_time–closing_time (see Lab, set on Manage Labs). Purely
        # informational here (a PC can still be "Available"/"In Use" after
        # hours via Override/Manual Unlock, which are exempt — see
        # scheduling._slot_error) — this just flags it in the PC list/table
        # so an Admin/In-Charge notices at a glance that any activity on a
        # "closed" lab right now is happening outside the normal schedule.
        # Same rule everywhere (labs.operating_schedule): a lab is open only on
        # one of its operating days AND within its opening–closing time.
        _now = timezone.localtime()
        closed_lab_reasons = {
            lab.pk: closed_reason(lab, _now) for lab in labs_qs
            if not is_lab_open(lab, _now)
        }
        ctx['closed_lab_ids'] = set(closed_lab_reasons)

        # ---- "Day" lookup mode — which PCs were actually checked in to
        # (unlocked) on a past date, from the login history. PC.last_active
        # gets overwritten by later checks, so it can't answer this. ----
        if day:
            _day_start, _day_end = _local_day_bounds(day)
            logs = ActivityLog.objects.filter(
                action='pc_unlock', pc__isnull=False, created_at__gte=_day_start, created_at__lt=_day_end
            ).select_related('pc', 'pc__lab', 'actor').order_by('pc__lab__name', 'pc__pc_id', 'created_at')
            if lab_id:
                logs = logs.filter(pc__lab_id=lab_id)
            if q:
                logs = logs.filter(
                    Q(pc__pc_id__icontains=q) |
                    Q(target_identifier__icontains=q) |
                    Q(actor__first_name__icontains=q) |
                    Q(actor__last_name__icontains=q) |
                    Q(actor__email__icontains=q)
                )
            labs_usage = {}
            for log in logs:
                labs_usage.setdefault(log.pc.lab, []).append(log)
            ctx['labs_usage'] = [{'lab': lab, 'logs': entries} for lab, entries in labs_usage.items()]
            ctx['total_filtered'] = logs.count()
            return ctx

        # ---- live PC list — filterable. Every filtered row is rendered;
        # the page shows them a page at a time in the browser
        # (static/js/pc_list_pager.js), so live polling and bulk selection
        # cover all of them. An old ?page= link is simply ignored. ----
        list_qs = all_scoped_pcs if show_inactive else pcs_qs
        if lab_id:
            list_qs = list_qs.filter(lab_id=lab_id)
        if status_filter in ('online', 'offline', 'in_use'):
            from labs.pc_monitor import power_q
            list_qs = list_qs.filter(power_q(status_filter))    # same rule as the cards
            if status_filter == 'online':
                # Available excludes Blocked (online but kept out of use), like the card.
                from labs.pc_state import blocked_pc_ids
                list_qs = list_qs.exclude(pk__in=blocked_pc_ids(list_qs))
        elif status_filter == 'blocked':
            from labs.pc_state import blocked_pc_ids
            list_qs = list_qs.filter(pk__in=blocked_pc_ids(list_qs))
        elif status_filter in ('available', 'restricted'):
            # Same rule as the In-Charge dashboard cards (labs.incharge_dashboard):
            # restricted = at least one blocker (labs.pc_restrictions.blockers_for);
            # available = online, not in use and not restricted.
            from labs.incharge_dashboard import filter_power_list
            list_qs = filter_power_list(list_qs, status_filter)
        if q:
            list_qs = list_qs.filter(
                Q(pc_id__icontains=q) |
                Q(current_user__first_name__icontains=q) |
                Q(current_user__last_name__icontains=q) |
                Q(current_user__id_number__icontains=q) |
                Q(current_user__email__icontains=q)
            )
        list_qs = list_qs.order_by('lab__name', 'pc_id')
        ctx['total_filtered'] = list_qs.count()

        from labs.pc_state import annotate_rows
        from labs.network import stuck_session_reason
        # Per-row data below is looked up in batches for the whole list, so
        # the number of queries does not grow with the number of PCs.
        pc_rows = annotate_rows(agents.annotate(list(list_qs)))
        ctx['pc_rows'] = pc_rows
        # Force Release is offered only for a confirmed stuck session (the
        # same rule the automatic safety net uses); re-checked on POST.
        _stuck_now = timezone.localtime()
        for pc in pc_rows:
            pc.stuck_reason = stuck_session_reason(pc, _stuck_now)
        # Deactivate / Retire / Reactivate / Delete buttons (labs.pc_lifecycle),
        # history counted for the whole list at once.
        from labs.pc_lifecycle import history_counts_for
        _history = history_counts_for([pc.pk for pc in pc_rows])
        for pc in pc_rows:
            pc.lifecycle_buttons = _lifecycle_buttons(pc, _history[pc.pk])

        # Real "login time" per in-use PC — taken from its most recent
        # pc_unlock activity log entry (PC.last_active alone doesn't tell us
        # when the *current* session started).
        in_use_ids = [pc.pk for pc in pc_rows if pc.status == 'in_use']
        latest_unlocks = {}
        if in_use_ids:
            for log in ActivityLog.objects.filter(action='pc_unlock', pc_id__in=in_use_ids).order_by('pc_id', '-created_at'):
                latest_unlocks.setdefault(log.pc_id, log.created_at)

        # Reservation Type per PC — prefer the actual SessionCheckIn record
        # over pc.current_session. pc.current_session only gets set when
        # there happens to be a Session covering the current lab/time, which
        # an Admin/In-Charge Override often has none of (or, worse, could
        # coincidentally overlap an unrelated Session), so relying on it
        # alone left the Override Check-in row's Reservation Type blank.
        from scheduling.models import SessionCheckIn
        CHECKIN_TYPE_LABELS = {'walk_in': 'Walk-in', 'override': 'Override', 'guest': 'Guest / Walk-in'}
        latest_checkin_types = {}
        if in_use_ids:
            for ci in SessionCheckIn.objects.filter(
                pc_id__in=in_use_ids, checked_out_at__isnull=True
            ).order_by('pc_id', '-checked_in_at'):
                latest_checkin_types.setdefault(ci.pc_id, ci.checkin_type)

        for pc in pc_rows:
            pc.login_time = latest_unlocks.get(pc.pk)
            label = CHECKIN_TYPE_LABELS.get(latest_checkin_types.get(pc.pk))
            if label:
                pc.reservation_type_label = label
            elif pc.current_guest_name:
                pc.reservation_type_label = 'Guest / Walk-in'
            elif pc.current_session:
                pc.reservation_type_label = pc.current_session.get_requester_type_display()
            else:
                pc.reservation_type_label = None

        # ---- Live Lab Usage card (labs.live_usage; the refresh API returns
        # the same rows) ----
        from labs.live_usage import live_lab_usage
        ctx['lab_usage'] = live_lab_usage(labs_qs.filter(pk=lab_id) if lab_id else labs_qs, pcs_qs)
        ctx['live_refresh_seconds'] = PC_STATUS_LIVE_REFRESH_SECONDS

        # ---- recent activity feed ----
        recent_qs = ActivityLog.objects.filter(action='pc_unlock', pc__isnull=False).select_related('pc', 'actor')
        if lab_id:
            recent_qs = recent_qs.filter(pc__lab_id=lab_id)
        ctx['recent_activities'] = recent_qs.order_by('-created_at')[:8]

        # ---- lab information side panel (only meaningful for one lab) ----
        if lab_id:
            selected_lab_obj = labs_qs.filter(pk=lab_id).first()
            if selected_lab_obj:
                ctx['selected_lab_obj'] = selected_lab_obj
                ctx['selected_lab_total_pcs'] = pcs_qs.filter(lab=selected_lab_obj).count()

        return ctx


# Admin/Lab In-Charge action: manually check a registered account into a
# specific, currently-available PC — the "Override" counterpart to the
# self-service walk-in path in verify_reservation_and_check_in. Used for
# cases the self-service kiosk can't handle on its own (no reservation code
# on hand, PC agent lock-screen unreachable, etc.), while still respecting
# the same "only if the lab has room" rule and leaving the same kind of
# transaction trail (SessionCheckIn + ActivityLog) walk-ins do.
def _modal_aware_lab_redirect(request, view_name, lab_id):
    """Same idea as modal_redirect() in accounts/mixins.py, but for these
    two views' GET target which always carries a `?lab=` query param —
    modal_redirect() itself only supports reverse()'s args/kwargs, not a
    query string. When opened via the app-wide modal (js-modal-link), the
    error/success message set with messages.error()/messages.success()
    just before this is called still gets shown: the JS response handler
    closes the modal and does a real window.location.reload(), and that
    real navigation is what flushes the Django message onto the page."""
    url = f"{reverse(view_name)}?lab={lab_id}"
    if is_modal_request(request):
        return JsonResponse({'success': True, 'redirect': url})
    return redirect(url)


def _finish_override_grant(pc_pk, account_pk, outgoing_session_pk, admin_pk, duration_minutes):
    """One ID = one PC: runs the grant below while holding the account's
    login lock (labs.occupancy.id_login_lock)."""
    from django.contrib.auth import get_user_model
    from labs.occupancy import id_login_lock
    account = get_user_model().objects.filter(pk=account_pk).first()
    key = (account.id_number or account.display_name) if account else ''
    with id_login_lock(key) as got:
        if got:
            _finish_override_grant_locked(pc_pk, account_pk, outgoing_session_pk, admin_pk, duration_minutes)


def _finish_override_grant_locked(pc_pk, account_pk, outgoing_session_pk, admin_pk, duration_minutes):
    """
    Runs on a daemon background thread a couple seconds after an
    Admin/In-Charge confirmed an Override on a PC that was in use by
    someone else — timed to fire just after the agent's own local
    countdown (see WarningBanner / start_override_countdown in
    lab_pc_agent/agent.py) finishes and the agent re-locks + reports the
    outgoing user's session ended (clearing pc.current_user/
    current_session server-side via pc_agent_end_session_api).

    This is what actually grants the new student/instructor access —
    same mechanics as the immediate-grant path for a free PC, just
    delayed so the outgoing user's warning has time to play out first.
    """
    from django.contrib.auth import get_user_model
    from accounts.models import ActivityLog
    from scheduling.models import Session, SessionCheckIn
    from labs.network import unlock_pc

    User = get_user_model()
    try:
        pc = PC.objects.select_related('lab').get(pk=pc_pk)
        account = User.objects.get(pk=account_pk)
    except (PC.DoesNotExist, User.DoesNotExist):
        return
    admin = User.objects.filter(pk=admin_pk).first()

    # Safety net: if the agent never checked in (offline, unreachable,
    # crashed) the PC may still show the outgoing user here. Don't leave
    # the new student locked out indefinitely just because the on-screen
    # warning/relock didn't complete — proceed with the switch anyway.
    pc.refresh_from_db()

    now = timezone.localtime()
    active_session = Session.objects.filter(
        lab=pc.lab, date=now.date(), start_time__lte=now.time(), end_time__gte=now.time(),
    ).order_by('start_time').first()

    from labs.access_expiry import grant_expiry
    from labs.occupancy import active_pc_for_id, close_open_checkins, log_blocked_login
    # One ID = one PC: the account may have logged in somewhere else during
    # the warning countdown; then the switch does not happen.
    other_pc = active_pc_for_id(account.id_number or account.display_name, exclude_pc=pc)
    if other_pc is not None:
        log_blocked_login(account.id_number or account.display_name, pc, other_pc, actor=admin,
                          via='Override check-in')
        return
    success, detail = unlock_pc(pc, duration_minutes=duration_minutes)
    if not success:
        ActivityLog.objects.create(
            actor=admin, action='pc_unlock', pc=pc,
            target_identifier=account.id_number or account.display_name,
            details=f'Timed override to {account.display_name} failed: {detail}',
        )
        return

    id_number = account.id_number or account.display_name
    close_open_checkins(pc, keep_id=id_number)
    SessionCheckIn.objects.update_or_create(
        session=active_session, id_number=id_number,
        defaults={'checkin_type': 'override', 'student': account, 'pc': pc,
                  'checked_out_at': None, 'ended_by': None},
    )

    pc.status = 'in_use'
    pc.last_active = timezone.now()
    pc.current_user = account
    pc.current_session = active_session
    pc.current_login_via_override = True
    pc.manual_access_expires_at = grant_expiry(duration_minutes)
    pc.current_guest_name = ''
    pc.save(update_fields=['status', 'last_active', 'current_user', 'current_session', 'current_guest_name', 'current_login_via_override', 'manual_access_expires_at'])

    ActivityLog.objects.create(
        actor=admin,
        action='pc_unlock',
        target_identifier=id_number,
        pc=pc,
        details=(
            f"Override by {admin.display_name if admin else 'an admin'}: granted {account.display_name} "
            f"({id_number}) access to {pc.pc_id} ({pc.lab.name}) after the warning countdown finished"
            + (f", overlapping reservation {active_session.reservation_code}" if active_session else ", no active reservation")
            + f'; timed access {duration_minutes} min (expires {timezone.localtime(pc.manual_access_expires_at):%Y-%m-%d %H:%M}).'
            + outside_schedule_note(pc.lab)
        )
    )


class OverrideCheckInView(RoleRequiredMixin, ModalFormMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/override_checkin.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        labs_qs = scope_to_incharge_lab(Lab.objects.order_by('name'), user, 'pk')
        ctx['all_labs'] = labs_qs
        selected = self.request.GET.get('lab', '')
        if user.role == 'incharge':
            selected = str(user.assigned_lab_id or '')  # always their own lab
        ctx['selected_lab'] = selected if str(selected).isdigit() else ''
        from labs.access_expiry import DURATION_CHOICES
        ctx['duration_choices'] = DURATION_CHOICES
        if ctx['selected_lab']:
            # Another lab's id in ?lab= yields no PCs for a lab-limited In-Charge.
            # Check-in assignment (labs.pc_state.checkin_ready): serviceable
            # AND Online with a current agent heartbeat — an expired
            # heartbeat never offers a PC, even if its stored status is stale.
            from labs.pc_monitor import power_q
            from labs.pc_state import checkin_ready, usable
            ctx['available_pcs'] = checkin_ready(scope_to_incharge_lab(
                PC.objects.filter(lab_id=ctx['selected_lab']), user, 'lab_id',
            )).order_by('pc_id')
            # Occupied PCs can ALSO be overridden — the admin/in-charge just
            # gets an extra confirmation step and the current user gets an
            # on-screen warning before the switch happens (see post()).
            ctx['busy_pcs'] = usable(scope_to_incharge_lab(
                PC.objects.filter(power_q('in_use'), lab_id=ctx['selected_lab']), user, 'lab_id',
            )).select_related('current_user').order_by('pc_id')
            ctx['override_warning_seconds'] = getattr(settings, 'OVERRIDE_WARNING_SECONDS', 15)
        return ctx

    def post(self, request, *args, **kwargs):
        """One ID = one PC: the chosen account's logins are serialised while
        this runs (labs.occupancy.id_login_lock); see _post_locked."""
        from django.contrib.auth import get_user_model
        from labs.occupancy import BUSY_MESSAGE, id_login_lock
        student_pk = request.POST.get('student_id', '')
        chosen = get_user_model().objects.filter(pk=student_pk).first() if student_pk.isdigit() else None
        with id_login_lock((chosen.id_number or chosen.display_name) if chosen else '') as got:
            if not got:
                messages.error(request, BUSY_MESSAGE)
                return _modal_aware_lab_redirect(request, 'override_checkin', request.POST.get('lab', ''))
            return self._post_locked(request, *args, **kwargs)

    def _post_locked(self, request, *args, **kwargs):
        from accounts.models import ActivityLog
        from django.contrib.auth import get_user_model
        from labs.network import unlock_pc, send_override_warning
        from scheduling.models import Session, SessionCheckIn
        import threading

        pc_id = request.POST.get('pc', '')
        student_pk = request.POST.get('student_id', '')
        confirmed = request.POST.get('confirm_override') == '1'
        from labs.access_expiry import get_duration_minutes
        try:
            duration_minutes = get_duration_minutes(request.POST.get('duration_minutes'))
        except ValueError as exc:
            messages.error(request, str(exc))
            return _modal_aware_lab_redirect(request, 'override_checkin', request.POST.get('lab', ''))

        # Server-side gate: a lab-limited In-Charge can only target their own lab's PCs.
        pc = scope_to_incharge_lab(
            PC.objects.select_related('lab', 'current_user'), request.user, 'lab_id',
        ).filter(pk=pc_id).first() if pc_id.isdigit() else None
        if pc is None:
            messages.error(request, 'Select a computer to override into.')
            return _modal_aware_lab_redirect(request, 'override_checkin', request.POST.get('lab', ''))

        User = get_user_model()
        account = User.objects.filter(pk=student_pk, role__in=('student', 'instructor'), is_active=True).first() if student_pk.isdigit() else None
        if account is None:
            messages.error(request, 'Select a registered, active student or instructor account.')
            return _modal_aware_lab_redirect(request, 'override_checkin', pc.lab_id)

        # Re-check occupancy/availability at submit time too — the picker
        # above is just a convenience, this is the real gate (protects
        # against the PC's state changing between page load and submit,
        # or against a stale/forged pc id in the POST body).
        pc.refresh_from_db()
        from labs.pc_state import unusable_reason
        blocked = unusable_reason(pc)
        if blocked:
            messages.error(request, f'{blocked} It can\'t be used for an override.')
            return _modal_aware_lab_redirect(request, 'override_checkin', pc.lab_id)
        from labs.pc_state import connection_block_reason
        disconnected = connection_block_reason(pc)
        if disconnected:
            messages.error(request, f'{disconnected} Choose another PC.')
            return _modal_aware_lab_redirect(request, 'override_checkin', pc.lab_id)

        # One ID = one PC: refuse an account that is logged in on another PC
        # (checked before any warning is sent to this PC's current user).
        from labs.occupancy import active_pc_for_id, close_open_checkins, log_blocked_login
        rule_id = account.id_number or account.display_name
        other_pc = active_pc_for_id(rule_id, exclude_pc=pc)
        if other_pc is not None:
            log_blocked_login(rule_id, pc, other_pc, actor=request.user, via='Override check-in')
            messages.error(
                request,
                f'{account.display_name} is already logged in on {other_pc.pc_id} ({other_pc.lab.name}). '
                'Log them out there first (or use Force release if that session is stuck), then try again.'
            )
            return _modal_aware_lab_redirect(request, 'override_checkin', pc.lab_id)

        # OCCUPIED PC: taking it from whoever is currently using it needs an
        # explicit confirmation, a countdown warning shown on that PC's own
        # screen, and only THEN does access actually switch to the new
        # student/instructor — handled by _finish_override_grant() on a
        # delayed background thread, timed to run just after the agent's
        # own local countdown finishes and it re-locks/clears itself.
        if pc.status == 'in_use':
            if not confirmed:
                current_name = pc.current_user.display_name if pc.current_user else (pc.current_guest_name or 'someone')
                messages.error(
                    request,
                    f'{pc.pc_id} is currently in use by {current_name}. Confirm the override to continue — '
                    f'they will see a warning on screen before their session ends.'
                )
                return _modal_aware_lab_redirect(request, 'override_checkin', pc.lab_id)

            from labs.network import supports_timed_unlock
            if not supports_timed_unlock(pc):
                messages.error(
                    request,
                    'This PC Agent is offline or needs an update for timed access. '
                    'Existing user was NOT interrupted. Update the Agent before overriding.'
                )
                return _modal_aware_lab_redirect(request, 'override_checkin', pc.lab_id)

            seconds = getattr(settings, 'OVERRIDE_WARNING_SECONDS', 15)
            outgoing_user = pc.current_user
            outgoing_session = pc.current_session

            # Record the outgoing user's session as force-ended right now —
            # this is the permanent record of who was using the PC and when
            # their session ended, independent of whether the on-screen
            # warning or the agent's own auto-lock succeeds.
            # (Every open check-in on this PC: also a guest or a roster
            # student with no account, not only a registered outgoing user.)
            close_open_checkins(pc, ended_by=request.user)

            ActivityLog.objects.create(
                actor=request.user,
                action='pc_unlock',
                target_identifier=account.id_number or account.display_name,
                pc=pc,
                details=(
                    f"Override by {request.user.display_name}: {pc.pc_id} ({pc.lab.name}) taken from "
                    f"{outgoing_user.display_name if outgoing_user else (pc.current_guest_name or 'a walk-in guest')} "
                    f"— {seconds}s warning, then access will switch to {account.display_name} for {duration_minutes} minutes."
                )
            )

            warned, warn_detail = send_override_warning(pc, request.user.display_name, seconds)

            def _delayed_grant(pc_pk, account_pk, session_pk, admin_pk, wait_seconds, duration_minutes):
                import time
                from django.db import connections
                time.sleep(wait_seconds + 2)  # +2s buffer past the agent's own local countdown
                try:
                    _finish_override_grant(pc_pk, account_pk, session_pk, admin_pk, duration_minutes)
                finally:
                    connections.close_all()

            threading.Thread(
                target=_delayed_grant,
                args=(pc.pk, account.pk, outgoing_session.pk if outgoing_session else None, request.user.pk, seconds, duration_minutes),
                daemon=True,
            ).start()

            if warned:
                messages.success(
                    request,
                    f'Override started — {pc.pc_id} will switch to {account.display_name} in {seconds} seconds, '
                    f'after the warning; access lasts {duration_minutes} minutes.'
                )
            else:
                messages.warning(
                    request,
                    f'Override scheduled, but the on-screen warning could not be sent ({warn_detail}). '
                    f'{pc.pc_id} will still switch to {account.display_name} in {seconds} seconds for {duration_minutes} minutes.'
                )
            return _modal_aware_lab_redirect(request, 'override_checkin', pc.lab_id)

        if pc.status != 'online':
            messages.error(request, f'{pc.pc_id} is no longer available — someone else may have just taken it.')
            return _modal_aware_lab_redirect(request, 'override_checkin', pc.lab_id)

        now = timezone.localtime()
        active_session = Session.objects.filter(
            lab=pc.lab, date=now.date(), start_time__lte=now.time(), end_time__gte=now.time(),
        ).order_by('start_time').first()

        from labs.access_expiry import grant_expiry
        success, detail = unlock_pc(pc, duration_minutes=duration_minutes)
        if not success:
            messages.error(request, f'Agent did not accept timed override: {detail}')
            return _modal_aware_lab_redirect(request, 'override_checkin', pc.lab_id)

        id_number = account.id_number or account.display_name
        close_open_checkins(pc, keep_id=id_number)
        SessionCheckIn.objects.update_or_create(
            session=active_session, id_number=id_number,
            defaults={'checkin_type': 'override', 'student': account, 'pc': pc,
                      'checked_out_at': None, 'ended_by': None},
        )

        pc.status = 'in_use'
        pc.last_active = timezone.now()
        pc.current_user = account
        pc.current_session = active_session
        pc.current_login_via_override = True
        pc.manual_access_expires_at = grant_expiry(duration_minutes)
        pc.current_guest_name = ''
        pc.save(update_fields=['status', 'last_active', 'current_user', 'current_session', 'current_guest_name', 'current_login_via_override', 'manual_access_expires_at'])

        account_name = account.display_name
        ActivityLog.objects.create(
            actor=request.user,
            action='pc_unlock',
            target_identifier=id_number,
            pc=pc,
            details=(
                f"Override by {request.user.display_name}: granted {account_name} "
                f"({id_number}) access to {pc.pc_id} ({pc.lab.name})"
                + (f", overlapping reservation {active_session.reservation_code}" if active_session else ", no active reservation")
                + f'; timed access {duration_minutes} min (expires {timezone.localtime(pc.manual_access_expires_at):%Y-%m-%d %H:%M}).'
                + outside_schedule_note(pc.lab)
            )
        )

        if success:
            messages.success(request, f'{account_name} was checked into {pc.pc_id} for {duration_minutes} minutes (auto-lock enabled).')
        else:
            messages.warning(request, f'{account_name} was recorded as checked into {pc.pc_id}, but the unlock command did not run: {detail}')
        return _modal_aware_lab_redirect(request, 'override_checkin', pc.lab_id)


# Lab In-Charge / Admin action: unlock a PC for a first-time walk-in Guest —
# someone with NO registered account in the system at all (as opposed to
# Override Check-in above, which is only for already-registered student/
# instructor accounts). Since there's no account to identify the person by,
# the Lab In-Charge must type in the guest's Full Name before the unlock is
# allowed to go through; that name is what gets recorded in the access log
# (SessionCheckIn + ActivityLog) instead of a student ID.
class ManualUnlockView(RoleRequiredMixin, ModalFormMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/manual_unlock.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        labs_qs = scope_to_incharge_lab(Lab.objects.order_by('name'), user, 'pk')
        ctx['all_labs'] = labs_qs
        selected = self.request.GET.get('lab', '')
        if user.role == 'incharge':
            selected = str(user.assigned_lab_id or '')  # always their own lab
        ctx['selected_lab'] = selected if str(selected).isdigit() else ''
        from labs.access_expiry import DURATION_CHOICES
        ctx['duration_choices'] = DURATION_CHOICES
        if ctx['selected_lab']:
            # Another lab's id in ?lab= yields no PCs for a lab-limited In-Charge.
            # Same check-in rule as Override (labs.pc_state.checkin_ready).
            from labs.pc_state import checkin_ready
            ctx['available_pcs'] = checkin_ready(scope_to_incharge_lab(
                PC.objects.filter(lab_id=ctx['selected_lab']), user, 'lab_id',
            )).order_by('pc_id')
        return ctx

    def post(self, request, *args, **kwargs):
        from accounts.models import ActivityLog
        from labs.network import unlock_pc
        from scheduling.models import Session, SessionCheckIn

        pc_id = request.POST.get('pc', '')
        guest_name = (request.POST.get('guest_name') or '').strip()
        from labs.access_expiry import get_duration_minutes
        try:
            duration_minutes = get_duration_minutes(request.POST.get('duration_minutes'))
        except ValueError as exc:
            messages.error(request, str(exc))
            return _modal_aware_lab_redirect(request, 'manual_unlock', request.POST.get('lab', ''))

        # Server-side gate: a lab-limited In-Charge can only unlock their own lab's PCs.
        pc = scope_to_incharge_lab(
            PC.objects.select_related('lab'), request.user, 'lab_id',
        ).filter(pk=pc_id).first() if pc_id.isdigit() else None
        if pc is None:
            messages.error(request, 'Select a computer to unlock.')
            return _modal_aware_lab_redirect(request, 'manual_unlock', request.POST.get('lab', ''))

        if not guest_name:
            messages.error(
                request,
                "Enter the guest's Full Name before unlocking — this is required so the access log can identify who used the computer."
            )
            return _modal_aware_lab_redirect(request, 'manual_unlock', pc.lab_id)
        if len(guest_name) > GUEST_NAME_MAX_LENGTH:
            messages.error(request, f"The guest's name is too long (maximum {GUEST_NAME_MAX_LENGTH} characters).")
            return _modal_aware_lab_redirect(request, 'manual_unlock', pc.lab_id)

        # Re-check occupancy at submit time too, same reasoning as Override
        # Check-in — the picker above is just a convenience.
        pc.refresh_from_db()
        from labs.pc_state import unusable_reason
        blocked = unusable_reason(pc)
        if blocked:
            messages.error(request, f'{blocked} It can\'t be unlocked for a guest.')
            return _modal_aware_lab_redirect(request, 'manual_unlock', pc.lab_id)
        from labs.pc_state import connection_block_reason
        disconnected = connection_block_reason(pc)
        if disconnected:
            messages.error(request, f'{disconnected} Choose another PC.')
            return _modal_aware_lab_redirect(request, 'manual_unlock', pc.lab_id)
        if pc.status != 'online':
            messages.error(request, f'{pc.pc_id} is no longer available — someone else may have just taken it.')
            return _modal_aware_lab_redirect(request, 'manual_unlock', pc.lab_id)

        now = timezone.localtime()
        active_session = Session.objects.filter(
            lab=pc.lab, date=now.date(), start_time__lte=now.time(), end_time__gte=now.time(),
        ).order_by('start_time').first()

        from labs.access_expiry import grant_expiry
        success, detail = unlock_pc(pc, duration_minutes=duration_minutes)
        if not success:
            messages.error(request, f'Agent did not accept timed guest unlock: {detail}')
            return _modal_aware_lab_redirect(request, 'manual_unlock', pc.lab_id)

        # Guests have no account/ID number, so a stable synthetic one is
        # generated for the SessionCheckIn transaction record — the real,
        # human-readable identifier is guest_name.
        guest_id_number = f"GUEST-{pc.pc_id}-{int(timezone.now().timestamp())}"
        from labs.occupancy import close_open_checkins
        close_open_checkins(pc)
        SessionCheckIn.objects.update_or_create(
            session=active_session, id_number=guest_id_number,
            defaults={'checkin_type': 'guest', 'student': None, 'guest_name': guest_name, 'pc': pc},
        )

        pc.status = 'in_use'
        pc.last_active = timezone.now()
        pc.current_user = None
        pc.current_guest_name = guest_name
        pc.current_session = active_session
        pc.current_login_via_override = False
        pc.manual_access_expires_at = grant_expiry(duration_minutes)
        pc.save(update_fields=['status', 'last_active', 'current_user', 'current_guest_name', 'current_session', 'current_login_via_override', 'manual_access_expires_at'])

        ActivityLog.objects.create(
            actor=request.user,
            action='pc_unlock',
            target_identifier=guest_id_number,
            pc=pc,
            details=(
                f"Manual Unlock by {request.user.display_name}: "
                f"walk-in guest \"{guest_name}\" (no registered account) granted access to {pc.pc_id} ({pc.lab.name})"
                + (f", overlapping reservation {active_session.reservation_code}" if active_session else ", no active reservation")
                + f'; timed access {duration_minutes} min (expires {timezone.localtime(pc.manual_access_expires_at):%Y-%m-%d %H:%M}).'
                + outside_schedule_note(pc.lab)
            )
        )

        if success:
            messages.success(request, f'{guest_name} was checked into {pc.pc_id} for {duration_minutes} minutes as a guest (auto-lock enabled).')
        else:
            messages.warning(request, f'{guest_name} was recorded as checked into {pc.pc_id}, but the unlock command did not run: {detail}')
        return _modal_aware_lab_redirect(request, 'manual_unlock', pc.lab_id)


def _pc_activity_app_name(title):
    """Collapses a raw window-title sample down to just the application name,
    e.g. 'index.html - Visual Studio Code' -> 'Visual Studio Code'. Titles
    that don't follow the '<page> - <app>' convention are used as-is.
    Only a fallback for non-browser windows — for browsers, prefer
    _pc_activity_site_label() below, which can use the captured URL."""
    title = (title or '').strip()
    if not title:
        return 'Unknown'
    if ' - ' in title:
        return title.rsplit(' - ', 1)[-1].strip() or title
    return title


def _pc_activity_site_label(title, url):
    """Best label for a raw activity sample: the resolved site ('Chrome —
    ChatGPT') when it's a browser window, otherwise the plain app name."""
    return resolve_site_label(title, url) or _pc_activity_app_name(title)


def _pc_activity_fmt_duration(td, long_form=False):
    """Formats a timedelta as '1h 29m 37s' (default) or, for the session
    detail panel, '1 Hour 29 Minutes 37 Seconds'."""
    if td is None:
        return '—'
    total_seconds = int(td.total_seconds())
    if total_seconds < 0:
        total_seconds = 0
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    if long_form:
        parts = []
        if hours:
            parts.append(f"{hours} Hour{'s' if hours != 1 else ''}")
        if minutes or hours:
            parts.append(f"{minutes} Minute{'s' if minutes != 1 else ''}")
        parts.append(f"{seconds} Second{'s' if seconds != 1 else ''}")
        return ' '.join(parts)
    if hours:
        return f"{hours}h {minutes}m {seconds}s"
    if minutes:
        return f"{minutes} min" if seconds == 0 else f"{minutes}m {seconds}s"
    return f"{seconds} sec"


def _build_pc_sessions(logs, now, gap):
    """Reconstructs login -> app-switch -> logout 'sessions' out of the raw
    window-title samples the lab_pc_agent reports every few seconds. There's
    no explicit login/logout event in this data — a session is inferred as a
    run of consecutive samples for the same PC/student with no gap larger
    than `gap` between them. `logs` must already be ordered by
    ('pc_id', 'captured_at').
    """
    sessions = []
    run = []
    prev_pc_id = prev_student_id = prev_guest_name = prev_time = None

    def flush(run):
        if not run:
            return
        first, last = run[0], run[-1]
        pc, student = first.pc, first.student
        guest_name = first.guest_name

        blocks = []
        bstart = btitle = bend = burl = None
        for log in run:
            if btitle is None:
                bstart = bend = log.captured_at
                btitle = log.window_title
                burl = log.page_url
                continue
            if log.window_title != btitle:
                blocks.append({
                    'title': btitle, 'start': bstart, 'end': bend, 'url': burl,
                    'site_label': _pc_activity_site_label(btitle, burl),
                })
                bstart = log.captured_at
                btitle = log.window_title
                burl = log.page_url
            bend = log.captured_at
        if btitle is not None:
            blocks.append({
                'title': btitle, 'start': bstart, 'end': bend, 'url': burl,
                'site_label': _pc_activity_site_label(btitle, burl),
            })

        is_ongoing = (now - last.captured_at) <= gap
        status = 'active' if is_ongoing else 'completed'
        duration = (now - first.captured_at) if is_ongoing else (last.captured_at - first.captured_at)
        key = f'{pc.pk}-{int(first.captured_at.timestamp())}'

        rows = [{
            'time': first.captured_at, 'student': student, 'guest_name': guest_name, 'pc': pc,
            'activity': 'Logged In', 'application': 'Windows Login',
            'duration': None, 'duration_display': '—', 'status': status, 'session_key': key,
        }]
        for i, b in enumerate(blocks):
            is_last = (i == len(blocks) - 1)
            block_dur = b['end'] - b['start']
            has_dur = block_dur.total_seconds() > 0
            rows.append({
                'time': b['start'], 'student': student, 'guest_name': guest_name, 'pc': pc,
                'activity': 'Opened Application',
                'application': b['title'] or '(Untitled window)',
                'duration': block_dur if has_dur else None,
                'duration_display': _pc_activity_fmt_duration(block_dur) if has_dur else '—',
                'status': 'active' if (is_ongoing and is_last) else 'completed',
                'session_key': key,
            })
        if not is_ongoing:
            rows.append({
                'time': last.captured_at, 'student': student, 'guest_name': guest_name, 'pc': pc,
                'activity': 'Logged Out', 'application': 'Windows Logout',
                'duration': duration, 'duration_display': _pc_activity_fmt_duration(duration),
                'status': 'completed', 'session_key': key,
            })

        sessions.append({
            'key': key, 'pc': pc, 'student': student, 'guest_name': guest_name,
            'login_time': first.captured_at,
            'logout_time': None if is_ongoing else last.captured_at,
            'duration': duration, 'status': status,
            'blocks': blocks, 'rows': rows, 'sample_count': len(run),
            'scheduling_session': first.session,
            'via_override': first.via_override,
            # Raw PCActivityLog rows that make up this one session — kept
            # around so export_pc_activity_log() can build a report scoped
            # to exactly this session (not the whole PC/day) when a
            # 'session' key is passed in. See "View Full Session Report".
            'logs': run,
        })

    for log in logs:
        starts_new_run = (
            prev_pc_id is not None and (
                log.pc_id != prev_pc_id
                or log.student_id != prev_student_id
                or log.guest_name != prev_guest_name
                or (log.captured_at - prev_time) > gap
            )
        )
        if starts_new_run:
            flush(run)
            run = []
        run.append(log)
        prev_pc_id, prev_student_id, prev_guest_name, prev_time = log.pc_id, log.student_id, log.guest_name, log.captured_at
    flush(run)

    return sessions


def _load_complete_pc_activity_session(session_key, now, gap, lab_id=None):
    """Load ALL stored samples for one inferred login session.

    The PC-list dashboard deliberately loads only recent samples to stay
    responsive, but that preview limit must never truncate a selected
    session or its Excel/PDF export. Walk forward in small database batches
    and stop at the first user change or inactivity gap. The stable key is
    PC primary key plus the first sample's epoch second.

    Only samples actually received by the server can be reconstructed:
    samples lost while the Agent/Edge connection was unavailable are not
    recoverable by this display/export code.
    """
    from django.db.models import Q

    try:
        pc_pk_text, start_text = session_key.rsplit('-', 1)
        pc_pk, first_second = int(pc_pk_text), int(start_text)
        if pc_pk < 1 or first_second < 1:
            return None
        first_at = datetime.fromtimestamp(first_second, tz=dt_timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError, AttributeError):
        return None

    qs = PCActivityLog.objects.select_related(
        'pc', 'pc__lab', 'student', 'session',
    ).filter(pc_id=pc_pk)
    if lab_id:
        qs = qs.filter(pc__lab_id=lab_id)
    first = (qs.filter(
        captured_at__gte=first_at,
        captured_at__lt=first_at + timedelta(seconds=1),
    ).order_by('captured_at', 'pk').first())
    if first is None:
        return None

    # Prevent a guessed timestamp partway through an existing session from
    # being treated as its login time.
    preceding = (qs.filter(
        Q(captured_at__lt=first.captured_at) |
        Q(captured_at=first.captured_at, pk__lt=first.pk)
    ).order_by('-captured_at', '-pk').first())
    if (preceding is not None
            and preceding.student_id == first.student_id
            and preceding.guest_name == first.guest_name
            and first.captured_at - preceding.captured_at <= gap):
        return None

    samples = []
    previous = None
    cursor_at, cursor_pk = first.captured_at, first.pk - 1
    while True:
        batch = list(qs.filter(
            Q(captured_at__gt=cursor_at) |
            Q(captured_at=cursor_at, pk__gt=cursor_pk)
        ).order_by('captured_at', 'pk')[:1000])
        if not batch:
            break
        ended = False
        for log in batch:
            if previous is not None and (
                log.student_id != first.student_id
                or log.guest_name != first.guest_name
                or log.captured_at - previous.captured_at > gap
            ):
                ended = True
                break
            samples.append(log)
            previous = log
            cursor_at, cursor_pk = log.captured_at, log.pk
        if ended or len(batch) < 1000:
            break

    sessions = _build_pc_sessions(samples, now, gap)
    if len(sessions) == 1 and sessions[0]['key'] == session_key:
        return sessions[0]
    return None


def _pc_activity_filter_logs(request, base_qs):
    """Applies the shared lab/pc/student/day/time_range/search filters used
    across the PC activity log page, its export, and its delete action."""
    from django.db.models import Q

    # Lab In-Charge: only their assigned lab's PCs, whatever the filters say.
    base_qs = scope_to_incharge_lab(base_qs, request.user, 'pc__lab_id')

    lab_id = request.GET.get('lab') or request.POST.get('lab', '')
    pc_id = request.GET.get('pc') or request.POST.get('pc', '')
    student_id = request.GET.get('student') or request.POST.get('student', '')
    # Hand-edited ids (?lab=abc) are ignored instead of crashing the query.
    lab_id = lab_id if str(lab_id).isdigit() else ''
    pc_id = pc_id if str(pc_id).isdigit() else ''
    if student_id not in ('guest', 'override') and not str(student_id).isdigit():
        student_id = ''
    day = request.GET.get('day') or request.POST.get('day', '')
    time_range = request.GET.get('time_range') or request.POST.get('time_range', '')
    q = (request.GET.get('q') or request.POST.get('q', '')).strip()

    logs = base_qs
    if lab_id:
        logs = logs.filter(pc__lab_id=lab_id)
    if pc_id:
        logs = logs.filter(pc_id=pc_id)
    if student_id == 'guest':
        logs = logs.filter(student__isnull=True, guest_name__gt='')
    elif student_id == 'override':
        logs = logs.filter(via_override=True)
    elif student_id:
        logs = logs.filter(student_id=student_id)
    if day:
        _day_start, _day_end = _local_day_bounds(day)
        if _day_start:
            logs = logs.filter(captured_at__gte=_day_start, captured_at__lt=_day_end)
    if time_range in ('morning', 'afternoon', 'evening'):
        from django.db.models import F, ExpressionWrapper, DateTimeField
        from django.db.models.functions import ExtractHour
        lo, hi = {'morning': (6, 12), 'afternoon': (12, 18), 'evening': (18, 24)}[time_range]
        # Asia/Manila is a fixed UTC+8 all year (no DST), so instead of
        # asking MySQL to CONVERT_TZ captured_at (stored in UTC) to local
        # time before extracting the hour — which silently returns
        # NULL/matches nothing if the server's named-timezone tables
        # aren't loaded, see _local_day_bounds() above for the same issue
        # on the Date filter — we shift the raw UTC value by the fixed
        # +8h offset ourselves, then extract the hour with tzinfo pinned
        # to UTC so Django does NOT also try to convert it again.
        logs = logs.annotate(
            _local_dt=ExpressionWrapper(F('captured_at') + timedelta(hours=8), output_field=DateTimeField())
        ).annotate(
            _local_hour=ExtractHour('_local_dt', tzinfo=dt_timezone.utc)
        ).filter(_local_hour__gte=lo, _local_hour__lt=hi)
    if q:
        logs = logs.filter(
            Q(window_title__icontains=q) |
            Q(student__first_name__icontains=q) |
            Q(student__last_name__icontains=q) |
            Q(student__id_number__icontains=q) |
            Q(guest_name__icontains=q) |
            Q(pc__pc_id__icontains=q)
        )
    filters = {
        'lab': lab_id, 'pc': pc_id, 'student': student_id,
        'day': day, 'time_range': time_range, 'q': q,
    }
    return logs, filters


def _pc_activity_overview_groups(logs, now, gap):
    """Build exactly the grouped PC rows displayed in the overview.

    The preview is intentionally capped at 8,000 newest samples for loading
    speed. Both the Overview screen and its exports MUST use this same helper
    so exporting a date/page never produces hidden PCs or raw session rows.
    """
    recent_logs = list(logs.order_by('-captured_at', '-pk')[:8000])
    recent_logs.sort(key=lambda log: (log.pc_id, log.captured_at, log.pk))
    sessions = _build_pc_sessions(recent_logs, now, gap)
    sessions.sort(key=lambda session: session['login_time'], reverse=True)

    grouped = {}
    for session in sessions:
        pc = session['pc']
        group = grouped.get(pc.pk)
        if group is None:
            group = grouped[pc.pk] = {
                'pc': pc,
                'session_count': 0,
                'active_count': 0,
                'total_duration': timedelta(),
                'last_activity': session['login_time'],
                'last_user': session['student'],
                'last_guest': session['guest_name'],
                'sessions': [],
            }
        group['sessions'].append(session)
        group['session_count'] += 1
        group['active_count'] += (session['status'] == 'active')
        group['total_duration'] += session['duration'] or timedelta()

    pc_groups = sorted(grouped.values(), key=lambda item: item['last_activity'], reverse=True)
    for group in pc_groups:
        group['duration_display'] = _pc_activity_fmt_duration(group['total_duration'])
    return sessions, grouped, pc_groups


# Dashboard page listing the window-title samples collected by
# pc_agent_activity_api — lets admins/in-charges trace what a student was
# doing (per the window titles reported) on a given PC/session. Raw samples
# are reconstructed into login -> app-switch -> logout "sessions" (see
# _build_pc_sessions) to drive the activity timeline, session detail panel,
# and the Most Used Applications / Most Active PCs summaries.
class PCActivityLogView(RoleRequiredMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/pc_activity_log.html'

    # A gap this long between two samples on the same PC/student means the
    # PC was locked (or the student switched) in between — used to split
    # the raw sample stream into distinct sessions.
    SESSION_GAP = timedelta(minutes=2)
    PAGE_SIZE = 10

    def get_context_data(self, **kwargs):
        from collections import defaultdict
        from django.contrib.auth import get_user_model

        ctx = super().get_context_data(**kwargs)
        request = self.request
        now = timezone.localtime()
        today = now.date()

        logs, filters = _pc_activity_filter_logs(
            request,
            PCActivityLog.objects.select_related('pc', 'pc__lab', 'student', 'session'),
        )
        # A View Activity link identifies the PC by its database primary key,
        # not by the displayed name (which may repeat across laboratories).
        # Scope the database query BEFORE the overview's sample cap. Otherwise
        # other PCs can consume the cap and truncate this PC's history.
        detail_pc_id = None
        raw_detail_pc = request.GET.get('detail_pc', '')
        if str(raw_detail_pc).isdigit():
            detail_pc_id = int(raw_detail_pc)
        if detail_pc_id is not None:
            # Only narrow to the requested PC when it still passes the
            # active Lab/PC filters; a PC outside them must not be opened
            # and must not blank the filtered overview either.
            pc_in_scope = scope_to_incharge_lab(PC.objects.filter(pk=detail_pc_id), request.user, 'lab_id')
            if str(filters['lab']).isdigit():
                pc_in_scope = pc_in_scope.filter(lab_id=int(filters['lab']))
            if str(filters['pc']).isdigit():
                pc_in_scope = pc_in_scope.filter(pk=int(filters['pc']))
            if pc_in_scope.exists():
                logs = logs.filter(pc_id=detail_pc_id)

        sessions, grouped, pc_groups = _pc_activity_overview_groups(
            logs, now, self.SESSION_GAP,
        )

        opened_group = grouped.get(detail_pc_id)
        if opened_group is None and detail_pc_id is not None:
            # Keep the selected PC visible even when the chosen date has no
            # sessions. Do not fall through to the global overview or show
            # another PC's sessions in this situation.
            pc_record = scope_to_incharge_lab(
                PC.objects.select_related('lab').filter(pk=detail_pc_id), request.user, 'lab_id',
            ).first()
            if pc_record is not None:
                matching_lab = not filters['lab'] or str(pc_record.lab_id) == str(filters['lab'])
                matching_pc = not filters['pc'] or str(pc_record.pk) == str(filters['pc'])
                if matching_lab and matching_pc:
                    opened_group = {
                        'pc': pc_record, 'session_count': 0, 'active_count': 0,
                        'total_duration': timedelta(), 'duration_display': '—',
                        'last_activity': None, 'last_user': None,
                        'last_guest': None, 'sessions': [],
                    }
        # When a PC is opened, show its own session history, not a second
        # copy of every PC's sessions. Without selection show just PCs.
        shown_sessions = opened_group['sessions'] if opened_group else []
        timeline = [{
            'time': s['login_time'],
            'student': s['student'],
            'guest_name': s['guest_name'],
            'pc': s['pc'],
            'duration_display': _pc_activity_fmt_duration(s['duration']) if s['duration'] else '—',
            'status': s['status'],
            'session_key': s['key'],
        } for s in shown_sessions]

        try:
            page = int(request.GET.get('page', '1'))
        except (ValueError, TypeError):
            page = 1
        total_entries = len(timeline) if opened_group else len(pc_groups)
        total_pages = max(1, -(-total_entries // self.PAGE_SIZE))
        page = min(max(page, 1), total_pages)
        start = (page - 1) * self.PAGE_SIZE
        page_rows = timeline[start:start + self.PAGE_SIZE]
        pc_page_rows = pc_groups[start:start + self.PAGE_SIZE] if not opened_group else []

        selected_key = request.GET.get('session', '')
        selected = (next((s for s in shown_sessions if s['key'] == selected_key), None)
                    or (shown_sessions[0] if shown_sessions else None))
        if selected is not None:
            full = _load_complete_pc_activity_session(
                selected['key'], now, self.SESSION_GAP,
                lab_id=incharge_lab_id(request.user),
            )
            if full is not None:
                selected = full

        # Reuse the same filters in PC links, session links, paging, export,
        # and delete actions. detail_pc is deliberately NOT one of these
        # filters: it is a navigation state, not a database filter.
        filter_qs = urlencode({k: v for k, v in filters.items() if v})
        detail_filters = dict(filters)
        if opened_group:
            detail_filters['pc'] = opened_group['pc'].pk
        detail_filter_qs = urlencode({k: v for k, v in detail_filters.items() if v})

        # ---- Stat cards: read straight off live system state / today's
        # totals rather than the current filter, so they read like a
        # steady dashboard summary instead of jumping around as filters
        # are applied to the table below. ----
        _today_start, _today_end = _local_day_bounds(today)
        scoped_logs = scope_to_incharge_lab(PCActivityLog.objects.all(), request.user, 'pc__lab_id')
        scoped_pcs = scope_to_incharge_lab(PC.objects.all(), request.user, 'lab_id')
        today_sessions = _build_pc_sessions(
            list(scoped_logs.select_related('pc', 'student')
                 .filter(captured_at__gte=_today_start, captured_at__lt=_today_end).order_by('pc_id', 'captured_at')),
            now, self.SESSION_GAP,
        )
        durations_today = [s['duration'] for s in today_sessions if s['duration']]
        avg_duration = (sum(durations_today, timedelta()) / len(durations_today)) if durations_today else None

        total_pcs = scoped_pcs.count()
        active_pcs_now = scoped_pcs.filter(status='in_use').count()
        active_students_now = scoped_pcs.filter(
            status='in_use', current_user__isnull=False
        ).values('current_user').distinct().count()

        ctx['stats'] = {
            'total_sessions_today': len(today_sessions),
            'active_students_now': active_students_now,
            'total_logs_today': scoped_logs.filter(captured_at__gte=_today_start, captured_at__lt=_today_end).count(),
            'avg_session_duration': _pc_activity_fmt_duration(avg_duration) if avg_duration else '—',
            'active_pcs_now': active_pcs_now,
            'pc_utilization_pct': round(active_pcs_now / total_pcs * 100) if total_pcs else 0,
        }

        # ---- Most Used Applications: selected PC/date in drilldown;
        # otherwise today's overview. Never blend other PCs into a PC detail.
        chart_sessions = shown_sessions if opened_group else today_sessions
        app_totals = defaultdict(timedelta)
        for s in chart_sessions:
            for b in s['blocks']:
                dur = b['end'] - b['start']
                if dur.total_seconds() == 0:
                    dur = timedelta(seconds=8)  # ~ one report interval
                app_totals[b['site_label']] += dur
        ranked_apps = sorted(app_totals.items(), key=lambda kv: kv[1], reverse=True)
        total_app_time = sum(app_totals.values(), timedelta()) or timedelta(seconds=1)
        palette = ['#a78bfa', '#f2a93b', '#3ed6c4', '#5b9dff', '#ff5d5d']
        most_used_apps = []
        for i, (name, dur) in enumerate(ranked_apps[:5]):
            most_used_apps.append({
                'name': name, 'duration': _pc_activity_fmt_duration(dur),
                'pct': round(dur / total_app_time * 100), 'color': palette[i % len(palette)],
                'raw_seconds': dur.total_seconds(),
            })
        others = sum((d for _, d in ranked_apps[5:]), timedelta())
        if others.total_seconds() > 0:
            most_used_apps.append({
                'name': 'Others', 'duration': _pc_activity_fmt_duration(others),
                'pct': round(others / total_app_time * 100), 'color': '#4d5761',
                'raw_seconds': others.total_seconds(),
            })
        ctx['most_used_apps'] = most_used_apps

        # ---- Most Active PCs (today) ----
        pc_totals = defaultdict(timedelta)
        for s in today_sessions:
            pc_totals[s['pc']] += s['duration'] or timedelta()
        ranked_pcs = sorted(pc_totals.items(), key=lambda kv: kv[1], reverse=True)[:5]
        max_pc_dur = ranked_pcs[0][1] if ranked_pcs else timedelta(seconds=1)
        ctx['most_active_pcs'] = [
            {'pc': pc, 'duration': _pc_activity_fmt_duration(dur),
             'pct': round(dur / max_pc_dur * 100) if max_pc_dur else 0}
            for pc, dur in ranked_pcs
        ]

        ctx['timeline'] = page_rows
        ctx['pc_groups'] = pc_page_rows
        ctx['opened_pc'] = opened_group
        ctx['filter_qs'] = filter_qs
        ctx['detail_filter_qs'] = detail_filter_qs
        ctx['selected_session'] = selected
        # Paginate activity rows for a responsive detail panel even when
        # the selected session has hundreds or thousands of window changes.
        # All source samples stay in the database and in session exports.
        activity_count = len(selected['blocks']) if selected else 0
        activity_page_size = 50
        try:
            activity_page = max(1, int(request.GET.get('activity_page', '1')))
        except (ValueError, TypeError):
            activity_page = 1
        activity_pages = max(1, (activity_count + activity_page_size - 1) // activity_page_size)
        activity_page = min(activity_page, activity_pages)
        activity_start = (activity_page - 1) * activity_page_size
        ctx['selected_session_blocks_recent_first'] = (
            list(reversed(selected['blocks']))[activity_start:activity_start + activity_page_size]
            if selected else []
        )
        ctx['activity_count'] = activity_count
        ctx['activity_page'] = activity_page
        ctx['activity_pages'] = activity_pages
        ctx['activity_start'] = (activity_start + 1) if activity_count else 0
        ctx['activity_end'] = min(activity_start + activity_page_size, activity_count)
        ctx['selected_session_duration_long'] = (
            _pc_activity_fmt_duration(selected['duration'], long_form=True) if selected else None
        )
        ctx['page'] = page
        ctx['total_pages'] = total_pages
        ctx['total_entries'] = total_entries
        ctx['page_start'] = 0 if not total_entries else (page - 1) * self.PAGE_SIZE + 1
        ctx['page_end'] = min(page * self.PAGE_SIZE, total_entries)
        ctx['page_range'] = range(1, total_pages + 1)

        ctx['all_labs'] = scope_to_incharge_lab(Lab.objects.order_by('name'), request.user, 'pk')
        ctx['all_pcs'] = scoped_pcs.select_related('lab').order_by('lab__name', 'pc_id')
        ctx['all_students'] = get_user_model().objects.order_by('first_name', 'last_name')
        ctx['selected_lab'] = filters['lab']
        ctx['selected_pc'] = filters['pc']
        ctx['selected_student'] = filters['student']
        ctx['selected_day'] = filters['day']
        ctx['selected_time_range'] = filters['time_range']
        ctx['search_query'] = filters['q']
        ctx['filtered'] = any(filters.values())
        ctx['total_count'] = scoped_logs.count()
        # Session History empty state / Delete PC Logs: does this PC have any
        # saved activity at all (any date), and the chosen date as a date.
        if opened_group:
            ctx['opened_pc_has_logs'] = scope_to_incharge_lab(
                PCActivityLog.objects.filter(pc_id=opened_group['pc'].pk), request.user, 'pc__lab_id').exists()
        from django.utils.dateparse import parse_date
        try:
            ctx['selected_day_date'] = parse_date(filters['day']) if filters['day'] else None
        except ValueError:
            ctx['selected_day_date'] = None
        return ctx



def delete_pc_activity_log(request):
    """Manually deletes PCActivityLog rows — same filters (lab/pc/student/
    day/time_range/q) as the on-screen view, so 'delete filtered' matches
    what's actually shown. Leaving every filter blank deletes EVERYTHING
    (confirmed client-side via compulabConfirmSubmit before this is ever
    hit)."""
    from labs.reports import _require_report_access

    _require_report_access(request)

    if request.method != 'POST':
        return redirect('pc_activity_log')

    logs, _filters = _pc_activity_filter_logs(request, PCActivityLog.objects.all())

    count, _ = logs.delete()
    messages.success(request, f'Deleted {count} activity log sample{"s" if count != 1 else ""}.')

    # Bounce back to the same filtered view the delete was triggered from,
    # preserving view=grouped/flat too.
    params = request.POST.get('return_qs', '')
    url = reverse('pc_activity_log')
    return redirect(f'{url}?{params}' if params else url)


def export_pc_activity_log(request):
    """Exports PC activity as PDF or Excel. Three modes:

    - Session-scoped (?session=<key>): used by the Session Details panel's
      "View Full Session Report"/"Export Session" buttons. Rebuilds that
      ONE login->logout session (same grouping _build_pc_sessions uses for
      the on-screen panel) and exports only its rows — matches exactly
      what's shown in Session Details / Window & Application Activity,
      not the whole PC's whole day.
    - Overview-scoped (?scope=overview): one PC per row from the currently
      visible overview page and applied Date filter; no session details.
    - Filtered (neither 'scope' nor 'session'): legacy raw-activity behavior — exports
      the currently filtered PCActivityLog view (lab/pc/student/day/
      time_range/q), same filters as PCActivityLogView but the full
      filtered set rather than just the on-screen page. Handy for keeping
      a copy before the daily auto-wipe deletes everything.
    """
    from labs.reports import _require_report_access, _export_pdf, _export_excel, _with_lab

    _require_report_access(request)

    fmt = request.GET.get('format', 'pdf')
    session_key = request.GET.get('session', '').strip()

    if session_key:
        session = _load_complete_pc_activity_session(
            session_key, timezone.localtime(), PCActivityLogView.SESSION_GAP,
            lab_id=incharge_lab_id(request.user),
        )
        if session is None:
            messages.error(request, "That session couldn't be found — it may have been auto-wiped already.")
            return redirect('pc_activity_log')

        headers = ['Time', 'PC', 'User', 'Role', 'Session', 'Active window title']
        rows = [
            [
                log.captured_at.strftime('%Y-%m-%d %H:%M:%S'),
                f'{log.pc.lab.name} — {log.pc.pc_id}',
                log.student.display_name if log.student else (log.guest_name or '—'),
                log.student.get_role_display() if log.student else ('Guest' if log.guest_name else '—'),
                f'{log.session.requester_name} ({log.session.date} {log.session.start_time}-{log.session.end_time})' if log.session else '—',
                log.window_title or '—',
            ]
            for log in session['logs']
        ]

        who = session['student'].display_name if session['student'] else (session['guest_name'] or 'Guest')
        period = f"{who} — {session['pc'].pc_id} — {timezone.localtime(session['login_time']).strftime('%Y-%m-%d %H:%M')}"
        if fmt == 'excel':
            return _export_excel('PC Session Report', _with_lab(request, period), headers, rows, 'pc_session_report.xlsx')
        return _export_pdf('PC Session Report', _with_lab(request, period), headers, rows, 'pc_session_report.pdf')

    if request.GET.get('scope') == 'overview':
        # Download only the rows shown in PC Activity Overview on the
        # CURRENT page. One row per PC, never the raw application samples
        # or the complete individual session history.
        logs, filters = _pc_activity_filter_logs(
            request,
            PCActivityLog.objects.select_related('pc', 'pc__lab', 'student', 'session'),
        )
        _sessions, _groups, pc_groups = _pc_activity_overview_groups(
            logs, timezone.localtime(), PCActivityLogView.SESSION_GAP,
        )
        total_pages = max(1, -(-len(pc_groups) // PCActivityLogView.PAGE_SIZE))
        try:
            page = int(request.GET.get('page', '1'))
        except (ValueError, TypeError):
            page = 1
        page = min(max(page, 1), total_pages)
        start = (page - 1) * PCActivityLogView.PAGE_SIZE
        visible_groups = pc_groups[start:start + PCActivityLogView.PAGE_SIZE]

        headers = ['Computer', 'Laboratory', 'User', 'Sessions', 'Total Usage', 'Last Activity', 'Status']
        rows = [
            [
                group['pc'].pc_id,
                group['pc'].lab.name,
                (group['last_user'].display_name if group['last_user'] else (group['last_guest'] or 'Unknown user')),
                group['session_count'],
                group['duration_display'],
                timezone.localtime(group['last_activity']).strftime('%Y-%m-%d %I:%M %p'),
                'Active' if group['active_count'] else 'Completed',
            ]
            for group in visible_groups
        ]
        period = f"Date: {filters['day']}" if filters['day'] else 'All dates'
        period += f' | Page {page} of {total_pages} | {len(rows)} PCs'
        if fmt == 'excel':
            return _export_excel('PC Activity Overview', _with_lab(request, period), headers, rows, 'pc_activity_overview.xlsx')
        return _export_pdf('PC Activity Overview', _with_lab(request, period), headers, rows, 'pc_activity_overview.pdf')

    logs, filters = _pc_activity_filter_logs(
        request,
        PCActivityLog.objects.select_related('pc', 'pc__lab', 'student', 'session'),
    )
    logs = logs.order_by('-captured_at')

    headers = ['Time', 'PC', 'User', 'Role', 'Session', 'Active window title']
    rows = [
        [
            log.captured_at.strftime('%Y-%m-%d %H:%M:%S'),
            f'{log.pc.lab.name} — {log.pc.pc_id}',
            log.student.display_name if log.student else (log.guest_name or '—'),
            log.student.get_role_display() if log.student else ('Guest' if log.guest_name else '—'),
            f'{log.session.requester_name} ({log.session.date} {log.session.start_time}-{log.session.end_time})' if log.session else '—',
            log.window_title or '—',
        ]
        for log in logs
    ]

    day = filters['day']
    period = day if day else ('All time' if not filters['pc'] and not filters['q'] else 'Filtered')
    if fmt == 'excel':
        return _export_excel('PC Activity Log', _with_lab(request, period), headers, rows, 'pc_activity_log.xlsx')
    return _export_pdf('PC Activity Log', _with_lab(request, period), headers, rows, 'pc_activity_log.pdf')


def _agent_request(request):
    """Shared checks for the heartbeat / events endpoints. Returns (payload, pc, error_response)."""
    from django.conf import settings

    if request.method != 'POST':
        return None, None, JsonResponse({'ok': False, 'error': 'POST only'}, status=405)
    try:
        payload = json.loads(request.body or b'{}')
        if not isinstance(payload, dict):
            raise ValueError
    except (ValueError, TypeError):
        return None, None, JsonResponse({'ok': False, 'error': 'invalid JSON body'}, status=400)
    if not is_valid_agent_secret(payload.get('secret')):
        return None, None, JsonResponse({'ok': False, 'error': 'invalid secret'}, status=403)
    pc = agent_pc(request, payload)
    if pc is None:
        return None, None, JsonResponse({'ok': False, 'error': 'PC not registered'}, status=200)
    return payload, pc, None


# Heartbeat from a lab PC's agent: works on the lab server AND directly on the cloud,
# so a PC keeps reporting when the lab server is off. See cloud_sync/agents.py.
@csrf_exempt
def pc_agent_heartbeat_api(request):
    from cloud_sync import agents

    payload, pc, error = _agent_request(request)
    if error is not None:
        return error
    status, body = agents.apply_heartbeat(pc, payload)
    return JsonResponse(body, status=status)


# Events the agent could not deliver earlier (logout / end of session), replayed from its
# offline queue. Each carries a unique event_id, so replays never apply twice.
@csrf_exempt
def pc_agent_events_api(request):
    from cloud_sync import agents

    payload, pc, error = _agent_request(request)
    if error is not None:
        return error
    results = {}
    for ev in (payload.get('events') or [])[:200]:
        try:
            results[str(ev['event_id'])] = agents.apply_event(pc, ev)
        except (KeyError, ValueError, TypeError):
            continue
    return JsonResponse({'ok': True, 'accepted': list(results), 'results': results})


# API endpoint — returns live PC status as JSON for auto-refresh
@login_required
def pc_status_api(request):
    # Same audience as the PC Status / PC Activity pages that poll it
    # (static/js/dashboard.js): it exposes who is signed in on each PC.
    if request.user.role not in ('admin', 'incharge'):
        return JsonResponse({'ok': False, 'error': 'forbidden'}, status=403)
    from cloud_sync import agents

    agents.expire_stale_on_cloud()
    pcs = agents.annotate(scope_to_incharge_lab(
        PC.objects.select_related('lab', 'current_user', 'current_session'), request.user, 'lab_id',
    ))
    from labs.pc_state import annotate_rows
    from labs.network import stuck_session_reason
    from labs.pc_monitor import heartbeat_timeout, seen_ago
    pcs = annotate_rows(list(pcs))
    now = timezone.localtime()
    for pc in pcs:
        pc.stuck_reason = stuck_session_reason(pc, now)
    rows = [{
        'pc_id': pc.pc_id, 'status': pc.status, 'lab__name': pc.lab.name, 'last_active': pc.last_active,
        'lifecycle': pc.lifecycle,
        'condition': pc.condition, 'condition_label': pc.get_condition_display() if pc.condition else '',
        'blocks_use': pc.blocks_use, 'block_reason': pc.block_reason,
        # Same indicators and Force Release visibility as the first render.
        'has_issue': pc.has_issue, 'issue_title': pc.issue_title, 'issue_count': pc.issue_count,
        'has_maintenance': pc.has_maintenance, 'maintenance_title': pc.maintenance_title,
        'maintenance_count': pc.maintenance_count,
        'stuck': bool(pc.stuck_reason), 'stuck_reason': pc.stuck_reason,
        # Required-component badges (e.g. "Missing required keyboard"); each
        # opens the PC's Linked equipment modal, like on the first render.
        'restrictions': pc.restriction_badges,
        'equipment_url': reverse('pc_linked_equipment', args=[pc.pk]),
        'current_user__id_number': pc.current_user.id_number if pc.current_user else None,
        'current_user__first_name': pc.current_user.first_name if pc.current_user else None,
        'current_user__last_name': pc.current_user.last_name if pc.current_user else None,
        'current_guest_name': pc.current_guest_name,
        'connectivity': pc.connectivity['code'], 'connectivity_label': pc.connectivity['label'],
        'connectivity_detail': pc.connectivity['detail'],
        # connection (agent heartbeat) and availability, kept separate (labs.pc_monitor)
        'connection': pc.connection, 'availability': pc.availability, 'availability_label': pc.availability_label,
        'last_seen': pc.last_seen.isoformat() if pc.last_seen else None,
        'last_seen_label': seen_ago(pc.last_seen, now),
    } for pc in pcs]
    # The page's cards, distribution and Live Lab Usage, from these same rows
    # (so they can never disagree with them); ?lab= narrows them like the page.
    lab_filter = request.GET.get('lab', '')
    if request.user.role == 'incharge' or not str(lab_filter).isdigit():
        lab_filter = ''
    # Inactive / Retired PCs keep their rows (a "Show inactive" list still
    # refreshes) but are never counted (labs.pc_lifecycle).
    shown = [pc for pc in pcs if pc.lifecycle == 'active' and (not lab_filter or str(pc.lab_id) == lab_filter)]
    total = len(shown)
    in_use = sum(pc.status == 'in_use' for pc in shown)
    offline = sum(pc.status == 'offline' for pc in shown)
    from labs.pc_state import blocked_pc_ids
    blocked = len(blocked_pc_ids(PC.objects.filter(pk__in=[pc.pk for pc in shown])))
    available = total - in_use - offline - blocked     # Blocked is not Available
    pct = lambda part: round(part / total * 100) if total else 0
    # Live Lab Usage: the very rows the page renders (labs.live_usage), same
    # lab scoping as the page (In-Charge: own lab only; ?lab= for an Admin).
    from labs.live_usage import as_json, live_lab_usage
    usage_labs = scope_to_incharge_lab(Lab.objects.order_by('name'), request.user, 'pk')
    if lab_filter:
        usage_labs = usage_labs.filter(pk=lab_filter)
    usage_pcs = scope_to_incharge_lab(PC.objects.active(), request.user, 'lab_id')
    summary = {
        'total': total, 'online': available + blocked + in_use, 'available': available, 'blocked': blocked,
        'in_use': in_use, 'offline': offline,
        'online_pct': pct(available + blocked + in_use), 'available_pct': pct(available), 'blocked_pct': pct(blocked),
        'in_use_pct': pct(in_use), 'offline_pct': pct(offline),
        'labs': as_json(live_lab_usage(usage_labs, usage_pcs)),
    }
    return JsonResponse({'pcs': rows, 'summary': summary,
                         'heartbeat_timeout_seconds': heartbeat_timeout()})


# actually pings every PC that has an IP address on file and updates their
# real status — this is the "talk to the PCs" action
@login_required
def refresh_pc_status_view(request):
    if request.user.role not in ['admin', 'incharge']:
        raise PermissionDenied
    # Check now / Check All PCs: an In-Charge checks only their own lab's PCs
    # (none at all when no lab is assigned), whatever the request says.
    pcs = scope_to_incharge_lab(PC.objects.select_related('lab'), request.user, 'lab_id')
    summary = refresh_pc_statuses(pcs)
    if summary['checked'] == 0:
        note = "No PCs are registered here yet."
        if is_modal_request(request):
            return JsonResponse({'ok': True, 'checked': 0, 'online': 0, 'offline': 0, 'message': note, 'level': 'warning'})
        messages.warning(request, note)
    else:
        note = f"Checked {summary['checked']} PC(s): {summary['online']} online, {summary['offline']} offline."
        if is_modal_request(request):
            return JsonResponse({
                'ok': True, 'checked': summary['checked'], 'online': summary['online'],
                'offline': summary['offline'], 'message': note, 'level': 'success',
            })
        messages.success(request, note)
    return redirect(request.META.get('HTTP_REFERER', 'pc_status'))


@login_required
def pc_linked_equipment(request, pk):
    """View Linked Equipment (PC Power Status, Actions column): everything
    assigned to one workstation, read straight from the Inventory, Issue and
    Maintenance records — so it always matches the Inventory module.

    Shows every linked item (affected or not) with its condition, status,
    each unresolved issue and active maintenance; issues / maintenance of
    the workstation itself separately; and the service restrictions still
    in force (labs.pc_restrictions.blockers — the same check the automatic
    return to service uses). Read-only; Admin and the lab's In-Charge."""
    if request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied
    from django.db.models import Prefetch, Q
    from issues.models import Issue
    from labs.pc_restrictions import blockers

    pc = get_object_or_404(PC.objects.select_related('lab'), pk=pk)
    if request.user.role == 'incharge' and request.user.assigned_lab_id != pc.lab_id:
        raise PermissionDenied

    open_issues = Issue.objects.active().order_by('pk')
    active_logs = MaintenanceLog.objects.filter(completed=False, started_on__isnull=False).order_by('pk')
    items = list(
        InventoryItem.objects.filter(assigned_pc=pc)
        .prefetch_related(Prefetch('linked_issues', queryset=open_issues, to_attr='open_issues'),
                          Prefetch('maintenance_logs', queryset=active_logs, to_attr='active_logs'),
                          Prefetch('maintenance_logs', queryset=MaintenanceLog.objects.filter(completed=False)
                                   .order_by('-started_on', 'pk'), to_attr='open_logs'))
        .order_by('asset_type', 'name', 'pk')
    )
    item_ids = {item.pk for item in items}
    workstation_issues = [i for i in open_issues.filter(pc=pc).select_related('asset')
                          if i.asset_id not in item_ids]
    workstation_logs = list(active_logs.filter(pc=pc, equipment__isnull=True))
    for item in items:
        item.affected_issue = bool(item.open_issues) or item.status == 'has_issue'
        item.affected_maintenance = bool(item.active_logs) or item.status == 'under_maintenance'
        # Row Actions: the same availability rules as the item's Inventory page
        # (Report issue / Schedule maintenance / status form). An item with an
        # open maintenance record offers "View maintenance" for that record.
        item.open_log = item.open_logs[0] if item.open_logs else None
        item.can_report = item.is_active
        item.can_maintain = (item.is_active and item.status not in ('missing', 'for_disposal')
                             and item.open_log is None)
        item.can_retire = item.status not in ('retired', 'disposed', 'missing')
    restrictions = [text for _, text in blockers(pc.pk)]
    return render(request, 'labs/pc_linked_equipment.html', {
        'pc': pc, 'items': items,
        'issue_item_count': sum(1 for i in items if i.affected_issue),
        'maintenance_item_count': sum(1 for i in items if i.affected_maintenance),
        'workstation_issues': workstation_issues, 'workstation_logs': workstation_logs,
        'restrictions': restrictions,
        'return_to': request.path,   # every row action comes back to this PC's list
        'base_template': 'partials/bare.html' if is_modal_request(request) else 'base.html',
        'is_modal': is_modal_request(request),
    })


@login_required
def pc_force_release(request, pk):
    """Force Release: clear a CONFIRMED stuck session's server-side
    references (agent crashed, PC lost power, a reservation long over),
    using the same rules and release as the automatic safety net
    (labs.network.stuck_session_reason / release_session_references).

    GET  -> the confirmation modal (PC, lab, session details, why it is
            stuck) carrying a token for that exact session.
    POST -> re-validated under a row lock: same lab permission, the token
            still matches (no newer session / already released), and the
            session is still stuck (a normal or recovered session is
            refused). Only session references and open check-ins are
            closed; attendance, reservation, activity history, PC
            Condition and equipment restrictions are untouched, and no
            signal is sent to the PC (this is server-side bookkeeping).
    """
    if request.user.role not in ['admin', 'incharge']:
        raise PermissionDenied
    from django.db import transaction
    from accounts.models import ActivityLog
    from labs.network import stuck_session_reason, stuck_session_token

    pc = get_object_or_404(PC.objects.select_related('lab', 'current_user', 'current_session'), pk=pk)
    if request.user.role == 'incharge' and request.user.assigned_lab_id != pc.lab_id:
        raise PermissionDenied

    if request.method == 'GET':
        reason = stuck_session_reason(pc)
        started = None
        if pc.current_user_id or pc.current_guest_name:
            started = (ActivityLog.objects.filter(action='pc_unlock', pc=pc)
                       .order_by('-created_at').values_list('created_at', flat=True).first())
        return render(request, 'labs/pc_force_release_confirm.html', {
            'pc': pc, 'reason': reason, 'token': stuck_session_token(pc) if reason else '',
            'occupant': (pc.current_user.display_name if pc.current_user else pc.current_guest_name) or '',
            'session_started': started,
            'base_template': 'partials/bare.html' if is_modal_request(request) else 'base.html',
            'is_modal': is_modal_request(request),
        })
    if request.method != 'POST':
        raise PermissionDenied

    def reply(ok, text):
        if is_modal_request(request):
            if ok:
                messages.success(request, text)
                return JsonResponse({'success': True})
            return JsonResponse({'success': False, 'error': text})
        (messages.success if ok else messages.error)(request, text)
        return redirect('pc_status')

    with transaction.atomic():
        locked = PC.objects.select_for_update().select_related('lab', 'current_user', 'current_session').get(pk=pc.pk)
        token = request.POST.get('token', '')
        if not (locked.status == 'in_use' or locked.current_user_id or locked.current_session_id
                or locked.current_guest_name):
            return reply(False, f'{locked.pc_id} has no session to release — it may already have been released.')
        if not token or token != stuck_session_token(locked):
            return reply(False, f'The session on {locked.pc_id} changed since this confirmation was opened '
                                f'(someone logged in, or it was already released). Nothing was released.')
        reason = stuck_session_reason(locked)
        if not reason:
            return reply(False, f'{locked.pc_id} does not have a confirmed stuck session (it is a normal or '
                                f'recovered session). Nothing was released.')
        from labs.network import release_session_references
        from labs.occupancy import last_activity_or_now
        outgoing_name = locked.current_user.display_name if locked.current_user else (
            locked.current_guest_name or 'someone')
        ended_at = last_activity_or_now(locked)
        ActivityLog.objects.create(
            actor=request.user,
            action='pc_lock',
            target_identifier=locked.current_user.id_number if locked.current_user else '',
            pc=locked,
            details=(
                f"{locked.pc_id} ({locked.lab.name}) force-released by {request.user.display_name}: "
                f"stuck session of {outgoing_name} ({reason}). Server-side session references cleared; "
                f"logout recorded at {timezone.localtime(ended_at):%H:%M:%S}. No signal was sent to the PC."
            ),
        )
        release_session_references(locked, ended_at, ended_by=request.user)
    return reply(True, f'{locked.pc_id}: stuck session of {outgoing_name} released. Its status will '
                       f'update from the next automatic check; issue and maintenance restrictions are unchanged.')


def _pc_power_action(request, pk, action):
    """
    Shared handler for pc_shutdown()/pc_restart()/pc_lock() — sends a
    remote power/lock signal to the PC's agent (see labs/network.py) and
    logs it, same permission/lab-scoping rules as pc_force_release above.
    Fire-and-forget from the server's point of view: for shutdown/restart
    the PC still takes ~30s to actually act after the agent gets the
    signal; lock is near-instant.
    """
    if request.method != 'POST':
        raise PermissionDenied
    if request.user.role not in ['admin', 'incharge']:
        raise PermissionDenied

    from accounts.models import ActivityLog
    from labs.network import shutdown_pc, restart_pc, lock_pc

    pc = get_object_or_404(PC.objects.select_related('lab', 'current_user'), pk=pk)
    if request.user.role == 'incharge' and request.user.assigned_lab_id != pc.lab_id:
        raise PermissionDenied

    send_signal = {'shutdown': shutdown_pc, 'restart': restart_pc, 'lock': lock_pc}[action]
    action_log_name = {'shutdown': 'pc_shutdown', 'restart': 'pc_restart', 'lock': 'pc_lock'}[action]
    success, detail = send_signal(pc)

    ActivityLog.objects.create(
        actor=request.user,
        action=action_log_name,
        target_identifier=pc.current_user.id_number if pc.current_user else (pc.current_guest_name or ''),
        pc=pc,
        details=(
            f"{pc.pc_id} ({pc.lab.name}) remote {action} triggered by {request.user.display_name}."
            + ('' if success else f' Signal did not go through: {detail}')
        ),
    )

    if success:
        if action == 'lock':
            messages.success(request, f'{pc.pc_id} was locked.')
        else:
            verb = 'shut down' if action == 'shutdown' else 'restart'
            messages.success(request, f'{pc.pc_id} will {verb} in about 30 seconds.')
    else:
        messages.error(request, f"Couldn't {action} {pc.pc_id}: {detail}")

    return redirect(request.META.get('HTTP_REFERER', 'pc_status'))


@login_required
def pc_bulk_power_action(request):
    """
    Bulk version of pc_shutdown/pc_restart/lock — runs the same per-PC
    signal across every PC id submitted from the checkboxes on the PC
    Status page (see the pc-select-checkbox / "Select All" JS in
    pc_status.html), so Admin/In-Charge can shut down, restart, or lock a
    whole lab — or any hand-picked subset — in one action instead of
    clicking each PC one at a time. Skips any PC without an IP address on
    file (nothing to send the signal to) and, for In-Charge, any PC
    outside their assigned lab.
    """
    if request.method != 'POST':
        raise PermissionDenied
    if request.user.role not in ['admin', 'incharge']:
        raise PermissionDenied

    from accounts.models import ActivityLog
    from labs.network import shutdown_pc, restart_pc, lock_pc

    action = request.POST.get('action', '')
    if action not in ('shutdown', 'restart', 'lock'):
        messages.error(request, 'Unknown bulk power action.')
        return redirect(request.META.get('HTTP_REFERER', 'pc_status'))

    raw_ids = request.POST.get('pc_ids', '')
    pc_ids = [int(x) for x in raw_ids.split(',') if x.strip().isdigit()]
    if not pc_ids:
        messages.error(request, 'No PCs were selected.')
        return redirect(request.META.get('HTTP_REFERER', 'pc_status'))

    pcs = scope_to_incharge_lab(PC.objects.select_related('lab', 'current_user').filter(pk__in=pc_ids),
                                request.user, 'lab_id')

    send_signal = {'shutdown': shutdown_pc, 'restart': restart_pc, 'lock': lock_pc}[action]
    action_log_name = {'shutdown': 'pc_shutdown', 'restart': 'pc_restart', 'lock': 'pc_lock'}[action]
    verb = {'shutdown': 'shut down', 'restart': 'restart', 'lock': 'lock'}[action]

    ok_count = 0
    skipped_count = 0
    for pc in pcs:
        if not pc.ip_address:
            skipped_count += 1
            continue
        success, detail = send_signal(pc)
        ActivityLog.objects.create(
            actor=request.user,
            action=action_log_name,
            target_identifier=pc.current_user.id_number if pc.current_user else (pc.current_guest_name or ''),
            pc=pc,
            details=(
                f"{pc.pc_id} ({pc.lab.name}) bulk {action} triggered by {request.user.display_name}."
                + ('' if success else f' Signal did not go through: {detail}')
            ),
        )
        if success:
            ok_count += 1
        else:
            skipped_count += 1

    if ok_count:
        messages.success(request, f'Sent {verb} signal to {ok_count} PC(s).')
    if skipped_count:
        messages.warning(request, f'{skipped_count} PC(s) were skipped (no IP on file, offline, or agent unreachable).')

    return redirect(request.META.get('HTTP_REFERER', 'pc_status'))


@login_required
def pc_shutdown(request, pk):
    return _pc_power_action(request, pk, 'shutdown')


@login_required
def pc_restart(request, pk):
    return _pc_power_action(request, pk, 'restart')


@login_required
def pc_lock(request, pk):
    return _pc_power_action(request, pk, 'lock')


# ---- Lab management (create/edit/delete — no more hardcoded/admin-only setup) ----
class LabListView(RoleRequiredMixin, ListView):
    allowed_roles = ['admin']
    template_name = 'labs/lab_list.html'
    context_object_name = 'labs'

    def _lab_queryset(self):
        from django.db.models import Prefetch
        qs = Lab.objects.prefetch_related(Prefetch('pcs', queryset=PC.objects.active().select_related('agent_state')),
                                          'assigned_users').order_by('name')
        lab_id = self.request.GET.get('lab', '')
        status = self.request.GET.get('status', '')
        q = self.request.GET.get('q', '').strip()

        if lab_id:
            qs = qs.filter(pk=lab_id)
        if status:
            from labs.pc_state import state_q
            q = state_q(status)
            if q is not None:
                qs = qs.filter(pk__in=PC.objects.active().filter(q).values('lab_id'))
        if q:
            from django.db.models import Q
            qs = qs.filter(
                Q(name__icontains=q) | Q(location__icontains=q) |
                Q(assigned_users__first_name__icontains=q) |
                Q(assigned_users__last_name__icontains=q)
            ).distinct()
        return qs

    def get_queryset(self):
        # Same reference point as PC Power Status: on the cloud, PCs whose
        # direct heartbeats stopped are marked offline before anything is
        # counted (a no-op on the lab server). Runs before the lab queryset
        # (and its prefetched PCs) is evaluated.
        from cloud_sync import agents
        agents.expire_stale_on_cloud()
        return self._lab_queryset()

    def get_context_data(self, **kwargs):
        from accounts.models import ActivityLog
        ctx = super().get_context_data(**kwargs)

        ctx['selected_lab'] = self.request.GET.get('lab', '')
        ctx['selected_status'] = self.request.GET.get('status', '')
        ctx['search_query'] = self.request.GET.get('q', '').strip()
        ctx['filtered'] = bool(ctx['selected_lab'] or ctx['selected_status'] or ctx['search_query'])
        ctx['all_labs'] = Lab.objects.order_by('name')
        ctx['status_choices'] = PC.DISPLAY_STATES

        # ---- per-lab breakdown used by each card ----
        # Connectivity is counted exactly like PC Power Status
        # (labs.pc_state.connectivity_state / connectivity_counts): by the
        # automatic status of each registered PC, so a PC that has an issue
        # (PC Condition) or no agent data is still counted as Offline when
        # it is offline. Under Maintenance stays a separate condition count.
        from labs.pc_state import connectivity_counts, connectivity_state
        lab_cards = []
        for lab in ctx['labs']:
            pcs = list(lab.pcs.all())
            total = len(pcs)
            states = [connectivity_state(p) for p in pcs]
            available = states.count('online')
            in_use = states.count('in_use')
            offline = states.count('offline')
            maintenance = sum(1 for p in pcs if p.condition == 'maintenance')
            online = available + in_use
            incharge = next((u for u in lab.assigned_users.all() if u.role == 'incharge'), None)
            lab_cards.append({
                'lab': lab, 'total': total, 'online': online, 'available': available,
                'in_use': in_use, 'offline': offline, 'maintenance': maintenance,
                'incharge': incharge, 'is_open': is_lab_open(lab),
                'utilization_pct': round(in_use / total * 100) if total else 0,
            })
        ctx['lab_cards'] = lab_cards

        # ---- system-wide top metric cards (unfiltered, across every lab) ----
        all_pcs = PC.objects.active()          # inactive / retired PCs are not counted
        ctx['total_labs'] = Lab.objects.count()
        counts = connectivity_counts(all_pcs)
        ctx['total_computers'] = counts['total']
        ctx['available_count'] = counts['available']        # Blocked (online but restricted) is not Available
        ctx['blocked_count'] = counts['blocked']
        ctx['in_use_count'] = counts['in_use']
        ctx['maintenance_count'] = all_pcs.filter(condition='maintenance').count()
        ctx['offline_count'] = counts['offline']

        def pct(part):
            return round(part / ctx['total_computers'] * 100, 2) if ctx['total_computers'] else 0
        ctx['available_pct'] = pct(ctx['available_count'])
        ctx['in_use_pct'] = pct(ctx['in_use_count'])
        ctx['maintenance_pct'] = pct(ctx['maintenance_count'])
        ctx['offline_pct'] = pct(ctx['offline_count'])

        # ---- today's lab overview — utilization bars, same metric as the
        # per-card one but for every lab regardless of the current filter ----
        overview = []
        for lab in ctx['all_labs']:
            lab_total = lab.pcs.active().count()
            lab_in_use = lab.pcs.active().filter(status='in_use').count()
            overview.append({
                'lab': lab, 'pct': round(lab_in_use / lab_total * 100) if lab_total else 0,
            })
        ctx['lab_overview'] = overview

        ctx['recent_activities'] = ActivityLog.objects.select_related('actor', 'pc', 'pc__lab').order_by('-created_at')[:6]

        # ---- flag PCs sharing one IP address ----
        # Every pc-agent-* endpoint identifies "which PC is this?" by
        # matching the request's IP against PC.ip_address and taking the
        # first row found. If two PC records share an IP, the same one of
        # them always wins that lookup — from the other PC's point of
        # view, the lock screen ends up showing the wrong pc_id.
        from django.db.models import Count
        dupe_ips = (
            PC.objects.exclude(ip_address__isnull=True).exclude(ip_address='')
            .values('ip_address').annotate(n=Count('id')).filter(n__gt=1)
            .values_list('ip_address', flat=True)
        )
        ctx['duplicate_ip_pcs'] = (
            PC.objects.filter(ip_address__in=list(dupe_ips)).select_related('lab').order_by('ip_address', 'pc_id')
            if dupe_ips else []
        )

        return ctx


class LabCreateView(RoleRequiredMixin, ModalFormMixin, CreateView):
    allowed_roles = ['admin']
    model = Lab
    form_class = LabForm
    template_name = 'labs/lab_form.html'
    success_url = reverse_lazy('lab_list')

    def form_valid(self, form):
        messages.success(self.request, f'Lab "{form.instance.name}" created.')
        return super().form_valid(form)


class LabUpdateView(RoleRequiredMixin, ModalFormMixin, UpdateView):
    allowed_roles = ['admin']
    model = Lab
    form_class = LabForm
    template_name = 'labs/lab_form.html'
    success_url = reverse_lazy('lab_list')

    def form_valid(self, form):
        from labs.operating_schedule import parse_days
        old_days = set(parse_days(Lab.objects.filter(pk=self.object.pk).values_list('operating_days', flat=True).first()))
        response = super().form_valid(form)
        messages.success(self.request, f'Lab "{form.instance.name}" updated.')
        newly_closed = old_days - set(parse_days(self.object.operating_days))
        if newly_closed:
            _warn_closed_day_conflicts(self.request, self.object)
        return response


def _warn_closed_day_conflicts(request, lab):
    """After an Admin closes one or more days for `lab`: find upcoming
    approved reservations and active Class Rosters that now fall on a closed
    day. Nothing is deleted or cancelled (no automatic policy is safe
    here) — the Admin is warned on screen, and the lab's Admins/In-Charge
    get a reservation-conflict notification so it isn't lost. Until the
    day is re-opened or the reservation is moved, normal PC check-in for
    those reservations is refused (see _verify_reservation_and_check_in)."""
    from labs.operating_schedule import rosters_meeting_on_closed_days, sessions_on_closed_days

    sessions = sessions_on_closed_days(lab)
    rosters = rosters_meeting_on_closed_days(lab)
    if not sessions and not rosters:
        return
    parts = []
    if sessions:
        dates = sorted({s.date for s in sessions})
        shown = ', '.join(d.strftime('%b %d, %Y') for d in dates[:5])
        more = f' and {len(dates) - 5} more date(s)' if len(dates) > 5 else ''
        parts.append(
            f'{len(sessions)} upcoming approved reservation(s) now fall on a closed day ({shown}{more})'
        )
    if rosters:
        names = ', '.join(r.name for r in rosters[:5])
        more = f' and {len(rosters) - 5} more' if len(rosters) > 5 else ''
        parts.append(f'{len(rosters)} class roster(s) meet on a now-closed day ({names}{more})')
    text = (
        f'{lab.name} is now open {operating_days_label(lab)}. ' + '; '.join(parts) + '. '
        'They were NOT cancelled. Move or remove them on the schedule, or re-open the day — '
        'normal PC check-in is refused on closed days.'
    )
    messages.warning(request, text)
    try:
        notify_service.notify_reservation_conflict(lab, text)
    except Exception:
        # A notification/e-mail problem must never undo the saved schedule;
        # the on-screen warning above has already been shown.
        pass


class LabDeleteView(RoleRequiredMixin, DeleteView):
    allowed_roles = ['admin']
    model = Lab
    template_name = 'labs/lab_confirm_delete.html'
    success_url = reverse_lazy('lab_list')
    context_object_name = 'lab'

    def form_valid(self, form):
        name = self.object.name
        response = super().form_valid(form)
        messages.success(self.request, f'Lab "{name}" deleted.')
        return response


# ---- PC management (create/edit/delete, including the IP address used for real status checks) ----
class PCCreateView(RoleRequiredMixin, ModalFormMixin, CreateView):
    allowed_roles = ['admin']
    model = PC
    form_class = PCForm
    template_name = 'labs/pc_edit_form.html'
    success_url = reverse_lazy('lab_list')

    def get_initial(self):
        initial = super().get_initial()
        lab_id = self.request.GET.get('lab')
        if lab_id:
            initial['lab'] = lab_id
        return initial

    def form_valid(self, form):
        messages.success(self.request, f'PC "{form.instance.pc_id}" added.')
        return super().form_valid(form)


def pc_import_template(request):
    """Downloadable starter CSV for PCImportView — matches the exact
    headers/order that import expects (see PCImportView.form_valid's
    row.get('lab')/row.get('pc id')/row.get('ip address')/row.get('status')
    lookups), pre-filled with a couple of example rows so it's obvious
    what belongs in each column without having to read the rules list."""
    from django.http import HttpResponse
    import csv

    if not request.user.is_authenticated or request.user.role != 'admin':
        raise PermissionDenied

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="pc_import_template.csv"'
    writer = csv.writer(response)
    # Condition (optional): Under maintenance / Has issue. The status itself
    # is automatic (pings, the PC agent, sessions) and can't be imported.
    writer.writerow(['Lab', 'PC ID', 'IP Address', 'Condition'])
    writer.writerow(['Lab 01', 'PC01', '192.168.1.11', ''])
    writer.writerow(['Lab 01', 'PC02', '192.168.1.12', 'Under maintenance'])
    return response


class PCImportView(RoleRequiredMixin, FormView):
    """
    Bulk-add PCs from an uploaded CSV or Excel file instead of the one-by-one
    'Add PC' form. Expected columns (header row, any order): Lab, PC ID,
    IP Address, Condition (optional: Under maintenance or Has issue; the
    status itself is automatic, so a Status column may only carry one of
    those two values, anything else is a row error).
    Rows are validated the same way the single PCForm would validate them
    (IP Address required, loopback IP rejected, lab must already exist,
    duplicate PC ID within the same lab is skipped) and the whole thing
    runs in one DB transaction so a bad file never leaves a half-imported
    mess behind.
    """
    allowed_roles = ['admin']
    form_class = PCImportForm
    template_name = 'labs/pc_import.html'

    def form_valid(self, form):
        import csv
        import io
        import ipaddress as ipaddress_mod
        from django.db import transaction

        uploaded = form.cleaned_data['file']
        condition_values = {'maintenance': 'maintenance', 'under maintenance': 'maintenance',
                            'issue': 'issue', 'has issue': 'issue'}

        rows = []
        if uploaded.name.lower().endswith('.csv'):
            text = uploaded.read().decode('utf-8-sig', errors='replace')
            reader = csv.DictReader(io.StringIO(text))
            for row in reader:
                rows.append({(k or '').strip().lower(): (v or '').strip() for k, v in row.items()})
        else:
            import openpyxl
            wb = openpyxl.load_workbook(uploaded, data_only=True)
            ws = wb.active
            rows_iter = ws.iter_rows(values_only=True)
            headers = [str(h or '').strip().lower() for h in next(rows_iter, [])]
            for raw in rows_iter:
                if not any(raw):
                    continue
                rows.append({headers[i]: ('' if raw[i] is None else str(raw[i]).strip())
                             for i in range(len(headers)) if i < len(raw)})

        labs_by_name = {lab.name.strip().lower(): lab for lab in Lab.objects.all()}
        existing_pairs = {(pc.lab_id, pc.pc_id.strip().lower()) for pc in PC.objects.all()}

        created, errors = [], []
        to_create = []
        seen_in_file = set()

        for i, row in enumerate(rows, start=2):  # row 1 is the header
            lab_name = row.get('lab', '')
            pc_id = row.get('pc id') or row.get('pc_id') or row.get('id', '')
            ip_address = row.get('ip address') or row.get('ip_address') or row.get('ip', '')
            condition_raw = (row.get('condition', '') or row.get('status', '') or '').strip()

            if not lab_name or not pc_id:
                errors.append(f'Row {i}: missing Lab or PC ID — skipped.')
                continue

            # Checked before any write. The database would otherwise cut a
            # long ID silently (two long IDs could then collide) or, with
            # strict mode, fail the whole import.
            pc_id_limit = PC._meta.get_field('pc_id').max_length
            if len(pc_id) > pc_id_limit:
                errors.append(f'Row {i}: PC ID "{pc_id}" is longer than {pc_id_limit} characters — skipped.')
                continue

            if not ip_address:
                errors.append(f'Row {i}: missing IP Address — skipped. (Required for Shutdown/Restart/Lock and automatic online/offline checks.)')
                continue

            lab = labs_by_name.get(lab_name.strip().lower())
            if not lab:
                errors.append(f'Row {i}: lab "{lab_name}" does not exist — skipped.')
                continue

            key = (lab.pk, pc_id.strip().lower())
            if key in existing_pairs or key in seen_in_file:
                errors.append(f'Row {i}: "{pc_id}" already exists in {lab.name} — skipped.')
                continue

            try:
                if ipaddress_mod.ip_address(ip_address).is_loopback:
                    errors.append(f'Row {i}: "{ip_address}" is a loopback address — skipped.')
                    continue
            except ValueError:
                errors.append(f'Row {i}: "{ip_address}" is not a valid IP address — skipped.')
                continue

            condition = ''
            if condition_raw:
                condition = condition_values.get(condition_raw.lower())
                if condition is None:
                    errors.append(
                        f'Row {i}: "{condition_raw}" is not a PC Condition — use "Under maintenance", '
                        '"Has issue" or leave it empty. Online / Offline / In use are set automatically. Skipped.')
                    continue

            to_create.append(PC(
                lab=lab, pc_id=pc_id, ip_address=ip_address, status='offline', condition=condition,
                condition_reason='Set by PC import' if condition else '',
                condition_set_at=timezone.now() if condition else None,
                condition_set_by=self.request.user if condition else None))
            seen_in_file.add(key)
            created.append(f'{pc_id} → {lab.name}')

        with transaction.atomic():
            PC.objects.bulk_create(to_create)

        if created:
            messages.success(self.request, f'Imported {len(created)} PC{"s" if len(created) != 1 else ""}.')
        if errors:
            messages.warning(self.request, f'{len(errors)} row{"s had" if len(errors) != 1 else " had"} issues — see details below.')

        return self.render_to_response(self.get_context_data(form=self.form_class(), results={'created': created, 'errors': errors}))


class PCEditView(RoleRequiredMixin, ModalFormMixin, UpdateView):
    allowed_roles = ['admin']
    model = PC
    form_class = PCForm
    template_name = 'labs/pc_edit_form.html'
    success_url = reverse_lazy('lab_list')

    def form_valid(self, form):
        # Monitoring and sessions control the PC power status.
        messages.success(self.request, f'PC "{form.instance.pc_id}" updated.')
        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        from labs import pc_lifecycle
        ctx = super().get_context_data(**kwargs)
        # Deactivate / Retire / Reactivate / Delete (labs.pc_lifecycle): each
        # button opens its own confirm modal; Delete is enabled only when the
        # PC has no history.
        ctx['lifecycle_actions'] = _lifecycle_buttons(self.object)
        return ctx


def _lifecycle_buttons(pc, counts=None):
    """[{action, label, enabled, title}] for one PC's lifecycle buttons."""
    from labs import pc_lifecycle
    if counts is None:
        counts = pc_lifecycle.history_counts(pc)
    shown = {'active': ('deactivate', 'retire', 'delete'),
             'inactive': ('reactivate', 'retire', 'delete'),
             'retired': ('reactivate', 'delete')}[pc.lifecycle]
    buttons = []
    for action in shown:
        error = pc_lifecycle.action_error(pc, action, counts)
        # Delete with history still opens its modal: it explains why and
        # offers Deactivate / Retire instead. Only "in use" truly disables.
        enabled = not error or (action == 'delete' and not pc_lifecycle.in_use_reason(pc))
        buttons.append({
            'action': action, 'label': pc_lifecycle.ACTION_LABELS[action],
            'enabled': enabled, 'allowed': not error, 'title': error or f'{pc_lifecycle.ACTION_LABELS[action]} {pc.pc_id}',
            'url': reverse('pc_lifecycle', args=[pc.pk, action]),
        })
    return buttons


ACTION_TEXT = {
    'deactivate': 'Deactivate',
    'retire': 'Retire',
    'reactivate': 'Reactivate',
    'delete': 'Delete',
}


@login_required
def pc_lifecycle_action(request, pk, action):
    """One confirm modal per action (labs.pc_lifecycle).

    GET  -> the confirmation: one sentence, the equipment that will be
            unlinked (Retire / Delete), and Confirm / Cancel. A Delete that
            is not allowed explains why (history counts) and offers
            Deactivate / Retire instead.
    POST -> re-checked under a row lock by labs.pc_lifecycle.perform.
    Admin: any lab. Lab In-Charge: own lab only. Everyone else: 403."""
    from django.core.exceptions import ValidationError
    from labs import pc_lifecycle
    if request.user.role not in ('admin', 'incharge') or action not in pc_lifecycle.ACTIONS:
        raise PermissionDenied
    pc = get_object_or_404(PC.objects.select_related('lab', 'lifecycle_changed_by'), pk=pk)
    pc_lifecycle.check_permission(request.user, pc)
    modal = is_modal_request(request)

    if request.method == 'POST':
        try:
            _label, text, _items = pc_lifecycle.perform(pc.pk, action, request.user, request.POST.get('reason', ''))
        except ValidationError as exc:
            error = ' '.join(exc.messages)
            if modal:
                return JsonResponse({'success': False, 'error': error})
            messages.error(request, error)
            return redirect('pc_status')
        messages.success(request, text)
        if modal:
            return JsonResponse({'success': True})
        return redirect('pc_status')
    if request.method != 'GET':
        raise PermissionDenied

    counts = pc_lifecycle.history_counts(pc)
    error = pc_lifecycle.action_error(pc, action, counts)
    equipment = pc_lifecycle.linked_equipment(pc)
    return render(request, 'labs/pc_lifecycle_confirm.html', {
        'pc': pc, 'action': action, 'action_label': ACTION_TEXT[action],
        'error': error, 'busy': pc_lifecycle.in_use_reason(pc),
        'counts': counts, 'history_phrase': pc_lifecycle.history_phrase(counts),
        'delete_blocked': action == 'delete' and pc_lifecycle.has_history(counts),
        'equipment': equipment,
        'alternatives': [b for b in _lifecycle_buttons(pc, counts)
                         if b['action'] in ('deactivate', 'retire') and b['allowed']],
        'base_template': 'partials/bare.html' if modal else 'base.html',
        'is_modal': modal,
    })


@login_required
def pc_bulk_lifecycle(request):
    """Deactivate / Retire / Reactivate / Delete several PCs from PC Power
    Status. Same rules as one PC; each PC is handled on its own and the ones
    that can't be changed are skipped with the reason."""
    from labs import pc_lifecycle
    if request.user.role not in ('admin', 'incharge') or request.method != 'POST':
        raise PermissionDenied
    action = request.POST.get('action', '')
    if action not in pc_lifecycle.ACTIONS:
        messages.error(request, 'Unknown action.')
        return redirect('pc_status')
    ids = [int(x) for x in request.POST.get('pc_ids', '').split(',') if x.strip().isdigit()]
    done, skipped = pc_lifecycle.perform_bulk(ids, action, request.user, request.POST.get('reason', ''))
    if done:
        messages.success(request, f'{ACTION_TEXT[action]}: {len(done)} PC{"s" if len(done) != 1 else ""} done. '
                                  + ' '.join(done))
    if skipped:
        messages.warning(request, f'Skipped {len(skipped)} PC{"s" if len(skipped) != 1 else ""}: '
                                  + '; '.join(f'{label} ({why})' for label, why in skipped))
    if not done and not skipped:
        messages.info(request, 'No PCs selected.')
    # Back to the same filtered list (lab / status / search / Show inactive).
    back = {
        'inactive': '1' if request.POST.get('inactive') == '1' else '',
        'lab': request.POST.get('lab', '') if str(request.POST.get('lab', '')).isdigit() else '',
        'status': request.POST.get('status', '') if request.POST.get('status', '') in PC_LIST_STATUS_FILTERS else '',
        'q': request.POST.get('q', '').strip()[:100],
    }
    query = urlencode({k: v for k, v in back.items() if v})
    return redirect(reverse('pc_status') + (f'?{query}' if query else ''))


# The PC Power Status list's ?status= values (see PCStatusView).
PC_LIST_STATUS_FILTERS = ('online', 'offline', 'in_use', 'blocked', 'available', 'restricted')


# ---- Inventory management (create/edit/delete) ----
def _warn_same_name(request, form):
    """Warn (don't block) when this lab already has an item with the same name."""
    twin = form.same_name_in_lab()
    if twin:
        messages.warning(request, f'Note: {twin.lab.name} already has an item named "{twin.name}". '
                                  'Edit that one instead if this is the same equipment.')


class InventoryCreateView(RoleRequiredMixin, ModalFormMixin, CreateView):
    allowed_roles = ['admin']
    model = InventoryItem
    # Only Add Equipment offers a retired-item replacement reference.
    from labs.replacement_registration import ReplacementRegistrationForm
    form_class = ReplacementRegistrationForm
    template_name = 'labs/inventory_form.html'
    success_url = reverse_lazy('inventory')

    def get_initial(self):
        initial = super().get_initial()
        from labs.reports import _clean_id
        lab_id = _clean_id(self.request.GET.get('lab', ''))
        if lab_id:
            initial['lab'] = lab_id
        return initial

    def get_success_url(self):
        return reverse('inventory') + '?' + urlencode({'type': self.object.asset_type})

    def get_context_data(self, **kwargs):
        from uuid import uuid4
        from labs.equipment_registration import RegistrationMaintenanceForm, RegistrationIssueForm
        ctx = super().get_context_data(**kwargs)
        token = self.request.POST.get('registration_token') if self.request.method == 'POST' else None
        if not token:
            token = uuid4().hex
        ctx['registration_token'] = token
        lab = None
        lab_id = self.request.POST.get('lab') if self.request.method == 'POST' else ctx['form'].initial.get('lab')
        if str(lab_id or '').isdigit():
            lab = Lab.objects.filter(pk=lab_id).first()
        ctx['maintenance_step'] = getattr(self, '_maintenance_step', None) or RegistrationMaintenanceForm(
            self.request.POST if self.request.method == 'POST' and self.request.POST.get('condition') == 'fair' else None,
            lab=lab)
        ctx['issue_step'] = getattr(self, '_issue_step', None) or RegistrationIssueForm(
            self.request.POST if self.request.method == 'POST' and self.request.POST.get('condition') == 'damaged' else None,
            lab=lab)
        return ctx

    def form_invalid(self, form):
        # Rebuild Replacement For from the database on every re-display, so a
        # retired asset replaced meanwhile is no longer offered.
        from labs.replacement_registration import awaiting_replacement, candidate_label
        if 'replacement_for' in form.fields:
            field = form.fields['replacement_for']
            fresh = list(awaiting_replacement(form.data.get('lab'), form.data.get('asset_type')))
            form.replacement_candidates = fresh
            field.widget.choices = [('', field.empty_label)] + [(a.pk, candidate_label(a)) for a in fresh]
            form.no_replacement_candidates = bool(form.data.get('lab') and form.data.get('asset_type')) and not fresh
        return super().form_invalid(form)

    def form_valid(self, form):
        from django.db import transaction
        from django.core.exceptions import ValidationError
        from labs.inventory_log import log_inventory
        from labs.equipment_registration import RegistrationMaintenanceForm, RegistrationIssueForm
        from labs.maintenance_workflows import start_maintenance
        from issues.models import Issue
        from notifications import services as notifications

        condition = form.cleaned_data['condition']
        lab = form.cleaned_data['lab']
        self._maintenance_step = RegistrationMaintenanceForm(self.request.POST, lab=lab) if condition == 'fair' else None
        self._issue_step = RegistrationIssueForm(self.request.POST, lab=lab) if condition == 'damaged' else None
        step = self._maintenance_step or self._issue_step
        if step is not None and not step.is_valid():
            form.add_error(None, 'Complete the required maintenance or issue details before registering the equipment.')
            return self.form_invalid(form)

        # Form token identifies a browser registration. A repeat final POST must
        # not duplicate records even for bulk items with blank asset tags.
        token = self.request.POST.get('registration_token', '').strip()
        if token and token in self.request.session.get('finished_equipment_registrations', []):
            form.add_error(None, 'This registration was already saved. Open Inventory to view it.')
            return self.form_invalid(form)

        _warn_same_name(self.request, form)
        try:
            with transaction.atomic():
                # Override the old generic Damaged -> maintenance fallback: a
                # newly reported damaged asset is Has Issue, not maintenance.
                if condition == 'damaged':
                    form.instance.status = 'has_issue'
                elif condition == 'fair':
                    form.instance.status = 'under_maintenance' if step.cleaned_data['maintenance_start_now'] else 'in_service'
                else:
                    form.instance.status = 'in_service'
                response = super().form_valid(form)
                asset = self.object
                from labs.replacement_registration import record_replacement_registration
                record_replacement_registration(asset, form.cleaned_data.get('replacement_for'), self.request.user)
                if condition == 'fair':
                    d = step.cleaned_data
                    maintenance = MaintenanceLog.objects.create(
                        equipment=asset, pc=asset.assigned_pc,
                        maintenance_date=d['maintenance_date'], problem=d['maintenance_problem'],
                        assigned_technician=d['maintenance_technician'], notes=d['maintenance_notes'])
                    if d['maintenance_start_now']:
                        start_maintenance(maintenance, self.request.user)
                    transaction.on_commit(lambda: notifications.notify_maintenance_submitted(maintenance))
                elif condition == 'damaged':
                    d = step.cleaned_data
                    issue = Issue.objects.create(
                        asset=asset, lab=asset.lab, pc=asset.assigned_pc,
                        reported_by=self.request.user, assigned_technician=d['issue_assigned_to'],
                        title=d['issue_title'], description=d['issue_description'],
                        issue_type=d['issue_type'], priority=d['issue_priority'],
                        status=d['issue_status'], blocks_pc_use=False)
                    transaction.on_commit(lambda: notifications.notify_issue_reported(issue))
                log_inventory(self.request.user, 'inventory_add', asset)
                # INVENTORY_PC_SYNC_PATCH_V1: reflect newly assigned equipment.
                from labs.inventory_pc_sync import sync_pc_for_equipment
                sync_pc_for_equipment(asset, self.request.user)
        except ValidationError as error:
            # e.g. the retired asset was linked to another replacement by
            # someone else while this form was open (re-checked under a row
            # lock): the message lands on Replacement For, the choices are
            # rebuilt without it, and every other entry is kept.
            form.add_error(None, error)
            self.object = None
            return self.form_invalid(form)
        except Exception as error:
            # Don't leave a partly registered asset or linked record behind.
            # Show an actionable validation message without losing form input.
            form.add_error(None, f'Registration could not be saved: {error}')
            self.object = None
            return self.form_invalid(form)

        if token:
            completed = self.request.session.get('finished_equipment_registrations', [])
            self.request.session['finished_equipment_registrations'] = (completed + [token])[-50:]
        messages.success(self.request, f'"{form.instance.name}" added to inventory with linked workflow details.')
        return response


@login_required
def inventory_replacement_candidates(request):
    """Add Equipment -> Replacement For: the retired assets of ?lab= and
    ?asset_type= that still have no recorded replacement (fresh from the
    database), so the dropdown can refresh when the form opens and when the
    laboratory or type changes. Admin only, like Add Equipment itself."""
    if request.user.role != 'admin':
        raise PermissionDenied
    from labs.replacement_registration import NO_CANDIDATES_MESSAGE, awaiting_replacement, candidate_label
    lab_id, asset_type = request.GET.get('lab', ''), request.GET.get('asset_type', '')
    items = awaiting_replacement(lab_id, asset_type)
    return JsonResponse({
        'ready': bool(str(lab_id).isdigit() and asset_type),
        'options': [{'id': a.pk, 'label': candidate_label(a)} for a in items],
        'empty_message': NO_CANDIDATES_MESSAGE,
    })


class InventoryUpdateView(RoleRequiredMixin, ModalFormMixin, UpdateView):
    allowed_roles = ['admin']
    model = InventoryItem
    form_class = InventoryItemForm
    template_name = 'labs/inventory_form.html'
    success_url = reverse_lazy('inventory')

    def get_object(self, queryset=None):
        # A retired asset is a permanent, read-only audit record.
        obj = super().get_object(queryset)
        if obj.status == 'retired':
            raise PermissionDenied('Retired equipment records are read-only.')
        return obj

    def get_success_url(self):
        return reverse('inventory') + '?' + urlencode({'type': self.object.asset_type})

    def form_valid(self, form):
        from django.db import transaction
        from labs.inventory_log import log_inventory
        _warn_same_name(self.request, form)
        changed = [form.fields[n].label or n for n in form.changed_data if n in form.fields]
        previous_pc_id = self.get_object().assigned_pc_id
        with transaction.atomic():
            response = super().form_valid(form)
            log_inventory(self.request.user, 'inventory_edit', self.object,
                          ('changed: ' + ', '.join(str(c) for c in changed)) if changed else 'no field changed')
            from labs.inventory_pc_sync import sync_pc_for_equipment
            sync_pc_for_equipment(self.object, self.request.user, previous_pc_id=previous_pc_id)
        messages.success(self.request, f'"{form.instance.name}" updated.')
        return response


class InventoryDeleteView(RoleRequiredMixin, DeleteView):
    allowed_roles = ['admin']
    model = InventoryItem
    template_name = 'labs/inventory_confirm_delete.html'
    success_url = reverse_lazy('inventory')
    context_object_name = 'item'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        # Deleting also removes these (on_delete=CASCADE): say so, and suggest Retire.
        ctx['maint_count'] = self.object.maintenance_logs.count()
        ctx['issue_count'] = self.object.issues.count()
        return ctx

    def form_valid(self, form):
        from django.db import transaction
        from labs.inventory_log import log_inventory
        from labs.pc_restrictions import awaiting_replacement_pc_id, refresh_pcs, workstation_ids_of
        name = self.object.name
        waiting = awaiting_replacement_pc_id(self.object)
        if waiting:
            # Deleting it would silently lift that PC's restriction and erase
            # the retirement history the replacement is checked against.
            pc_id = PC.objects.filter(pk=waiting).values_list('pc_id', flat=True).first()
            messages.error(self.request, f'"{name}" cannot be deleted: {pc_id} is still waiting for its replacement. '
                                         'Register and assign the replacement first.')
            return modal_redirect(self.request, 'inventory')
        affected = workstation_ids_of([self.object])
        with transaction.atomic():
            log_inventory(self.request.user, 'inventory_delete', self.object, _deleted_with(self.object))
            response = super().form_valid(form)
            refresh_pcs(affected, self.request.user)
        messages.success(self.request, f'"{name}" removed from inventory.')
        return response


def _deleted_with(item):
    """What a delete also removes (on_delete=CASCADE), for the activity log."""
    parts = []
    for label, count in (('maintenance record', item.maintenance_logs.count()),
                         ('earlier equipment report', item.issues.count()),
                         ('inspection', item.inspections.count()),
                         ('movement', item.movements.count())):
        if count:
            parts.append(f'{count} {label}{"s" if count != 1 else ""}')
    return ('also removed: ' + ', '.join(parts)) if parts else ''


# admin bulk-removes one or more checked items from the Inventory
# dashboard's "Delete Selected" toolbar — same admin-only rule as
# InventoryDeleteView above, just applied to however many rows were checked.
def inventory_bulk_delete(request):
    if not request.user.is_authenticated or request.user.role != 'admin':
        raise PermissionDenied
    from labs.inventory_log import log_inventory

    def log_each(item):
        extra = _deleted_with(item)
        log_inventory(request.user, 'inventory_delete', item, 'bulk delete' + (f'; {extra}' if extra else ''))

    from django.db import transaction
    from labs.pc_restrictions import awaiting_replacement_pc_id, refresh_pcs, workstation_ids_of
    selected = InventoryItem.objects.filter(pk__in=[v for v in request.POST.getlist('selected_ids') if str(v).isdigit()])
    held = [item for item in selected if awaiting_replacement_pc_id(item)]
    if held and request.method == 'POST':
        messages.error(request, 'Not deleted (a PC is still waiting for its replacement): '
                                + ', '.join(str(item) for item in held) + '.')
    affected = workstation_ids_of(selected)
    response = bulk_delete(request, InventoryItem.objects.exclude(pk__in=[item.pk for item in held]), 'inventory',
                           item_label='inventory item', before_delete=log_each)
    with transaction.atomic():
        refresh_pcs(affected, request.user)
    return response


# inventory list — stat cards, search/filter bar, table, and the bottom
# category/condition breakdown + low stock + recent activity panels.
class InventoryListPaginationMixin:
    """Keep list pages usable when an old bookmark points past the last page.

    ``Paginator.get_page`` handles deleted rows / invalid numbers gracefully,
    unlike ListView's default pagination, which raises a 404 in that case.
    """

    def paginate_queryset(self, queryset, page_size):
        paginator = self.get_paginator(
            queryset, page_size, allow_empty_first_page=self.get_allow_empty()
        )
        page_number = self.kwargs.get(self.page_kwarg) or self.request.GET.get(self.page_kwarg) or 1
        if page_number == 'last':
            page_number = paginator.num_pages
        page_obj = paginator.get_page(page_number)
        return paginator, page_obj, page_obj.object_list, page_obj.has_other_pages()


class InventoryView(InventoryListPaginationMixin, RoleRequiredMixin, ListView):
    """Equipment Status: nine saved-type selectors and an All Equipment option.
    No results or filters are shown before a selection. Switching selection
    preserves filters and page size, while resetting pagination to page one."""
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/inventory.html'
    context_object_name = 'items'

    # bulk equipment at or below this usable quantity shows in Low Stock
    LOW_STOCK_THRESHOLD = 3

    def get_paginate_by(self, queryset):
        from labs import inventory
        return inventory.page_size(self.request)

    def get_queryset(self):
        from django.db.models import Count
        from labs import inventory
        self.filters = inventory.read_filters(self.request)
        # The initial Equipment Status page shows selectors only, never the
        # unfiltered all-equipment table or its pagination controls.
        items = inventory.filtered_items(self.request.user, self.filters)
        if not self.filters['type']:
            items = items.none()
        return items.annotate(
            # shown in the Delete confirmation: what else a permanent delete removes
            maint_count=Count('maintenance_logs', distinct=True),
            issue_count=Count('issues', distinct=True),
        )

    def get_context_data(self, **kwargs):
        from django.db.models import Count, F, Sum
        from labs import inventory

        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        all_items = inventory.scoped_items(user)
        active = all_items.exclude(status__in=InventoryItem.INACTIVE_STATUSES)
        cards = inventory.summary_cards(user)
        cards['retired'] = all_items.filter(status='retired').count()
        ctx['cards'] = cards
        total = cards['total_assets']

        def pct(n):
            return round(n / total * 100, 1) if total else 0

        ctx['cards_pct'] = {k: pct(cards[k]) for k in ('serviceable', 'has_issue', 'under_maintenance', 'missing')}

        # --- filter bar ---
        f = self.filters
        ctx['all_labs'] = scope_to_incharge_lab(Lab.objects.order_by('name'), user, 'pk')
        ctx['condition_choices'] = InventoryItem.CONDITION
        ctx['status_choices'] = inventory.ACTIVE_STATUS_CHOICES
        ctx['search_q'], ctx['selected_lab'] = f['q'], f['lab']
        ctx['selected_condition'], ctx['selected_status'] = f['condition'], f['status']
        ctx['filters_active'] = any(value for key, value in f.items() if key != 'type')
        ctx['selected_type'] = f['type']
        ctx['selected_filter_type'] = f['filter_type']
        ctx['show_all_equipment'] = f['type'] == 'all'
        from labs.asset_types import ASSET_TYPE_CHOICES
        type_labels = dict(ASSET_TYPE_CHOICES)
        ctx['selected_type_label'] = 'All Equipment' if f['type'] == 'all' else type_labels.get(f['type'], '')
        ctx['type_filter_choices'] = ASSET_TYPE_CHOICES
        # Counts follow the current search/condition/status/lab filters, but
        # NOT the selected type. Only type is the grouping key; free-text
        # category is descriptive and never determines membership.
        base_filters = {**f, 'type': '', 'filter_type': ''}
        base_queryset = inventory.filtered_items(user, base_filters)
        counts = dict(base_queryset.order_by().values('asset_type').annotate(n=Count('pk'))
                      .values_list('asset_type', 'n'))
        other_params = {k: v for k, v in base_filters.items() if v}
        page_size = inventory.page_size(self.request)
        if page_size != inventory.PAGE_SIZES[0]:
            other_params['per_page'] = page_size
        ctx['equipment_types'] = [
            {'value': value, 'label': label, 'count': counts.get(value, 0),
             'query': urlencode({**other_params, 'type': value})}
            for value, label in ASSET_TYPE_CHOICES
        ]
        ctx['view_all_query'] = urlencode({**other_params, 'type': 'all'})
        ctx['all_equipment_count'] = sum(counts.values())
        ctx['selected_type_count'] = (inventory.filtered_items(user, f).count() if f['type'] == 'all'
                                      else counts.get(f['type'], 0))
        ctx['page_sizes'] = inventory.PAGE_SIZES
        ctx['per_page'] = inventory.page_size(self.request)
        # query string without ?page, for page links and the export buttons
        keep = {k: v for k, v in f.items() if v}
        if ctx['per_page'] != inventory.PAGE_SIZES[0]:
            keep['per_page'] = ctx['per_page']
        ctx['qs_no_page'] = urlencode(keep)
        ctx['page_links'] = inventory.pagination_links(ctx['page_obj'])
        ctx['export_qs'] = urlencode({k: v for k, v in f.items() if v})

        # --- "Equipment by type" donut (active records) ---
        palette = ['#5b9dff', '#a78bfa', '#3ed6c4', '#f2a93b', '#ff5d5d', '#8b98a3']
        type_labels = dict(InventoryItem._meta.get_field('asset_type').choices)
        breakdown = {}
        for asset_type, category, n in active.values_list('asset_type', 'category').annotate(n=Count('id')):
            label = type_labels.get(asset_type) or category or 'Uncategorised'
            breakdown[label] = breakdown.get(label, 0) + n
        category_breakdown = [{'category': k, 'n': n} for k, n in sorted(breakdown.items(), key=lambda x: -x[1])]
        for i, row in enumerate(category_breakdown):
            row['pct'] = pct(row['n'])
            row['color'] = palette[i % len(palette)]
        ctx['category_breakdown'] = category_breakdown

        # --- "Equipment condition" donut (active records) ---
        colors = {'good': '#3ed6c4', 'fair': '#f2a93b', 'damaged': '#ff5d5d'}
        ctx['condition_breakdown'] = [
            {'label': label, 'n': active.filter(condition=value).count(), 'color': colors[value]}
            for value, label in InventoryItem.CONDITION
        ]
        for row in ctx['condition_breakdown']:
            row['pct'] = pct(row['n'])

        # --- low stock: BULK items only (tracked equipment is one asset each).
        # Only usable quantity counts: In service and Good/Fair. Grouped by
        # name + lab, since a healthy and a damaged batch may be separate rows.
        usable_bulk = active.filter(asset_type__in=('other', ''), condition__in=('good', 'fair'),
                                    status='in_service')
        low_stock_groups = (
            usable_bulk.values('name', 'lab_id', 'lab__name')
            .annotate(total_quantity=Sum('quantity'))
            .filter(total_quantity__lte=self.LOW_STOCK_THRESHOLD)
            .order_by('total_quantity')[:5]
        )
        ctx['low_stock_items'] = [
            {'name': g['name'], 'lab_name': g['lab__name'], 'quantity': g['total_quantity']}
            for g in low_stock_groups
        ]

        # --- recent activity (merged feed: added, updated, repaired, reported) ---
        activity = []
        for item in all_items.select_related('lab').order_by('-created_at')[:5]:
            if item.created_at:
                activity.append({'title': f'{item.name} added to {item.lab.name}', 'time': item.created_at})
        for item in all_items.select_related('lab').filter(updated_at__gt=F('created_at')).order_by('-updated_at')[:5]:
            if item.updated_at:
                activity.append({'title': f'{item.name} updated in {item.lab.name}', 'time': item.updated_at})
        from labs.scope import scope_maintenance
        for log in scope_maintenance(MaintenanceLog.objects.filter(completed=True, equipment__isnull=False), user).select_related('equipment', 'equipment__lab').order_by('-completed_at')[:5]:
            if log.completed_at:
                activity.append({'title': f'{log.equipment.name} repaired in {log.equipment.lab.name}', 'time': log.completed_at})
        for issue in scope_to_incharge_lab(EquipmentIssue.objects.all(), user, 'equipment__lab_id').select_related('equipment', 'equipment__lab').order_by('-date_reported')[:5]:
            activity.append({'title': f'{issue.equipment.name} reported in {issue.equipment.lab.name}', 'time': issue.date_reported})
        activity.sort(key=lambda a: a['time'], reverse=True)
        ctx['recent_activity'] = activity[:6]
        ctx['inventory_tab'] = 'status'
        return ctx


@login_required
def inventory_export(request):
    """The Equipment Status table as Excel or PDF, with the same filters and
    lab scope as the page (all pages, not only the one on screen)."""
    if request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied
    from labs import inventory
    from labs.reports import _export_excel, _export_pdf, _log_report
    f = inventory.read_filters(request)
    items = inventory.filtered_items(request.user, f)
    title = 'Equipment Status'
    period = inventory.filter_description(request.user, f)
    rows = inventory.export_rows(items)
    if request.GET.get('format') == 'excel':
        _log_report(request, 'equipment_status', 'excel')
        return _export_excel(title, period, inventory.EXPORT_HEADERS, rows, 'equipment_status.xlsx',
                             period_label='Filters', escape_formulas=True)
    _log_report(request, 'equipment_status', 'pdf')
    return _export_pdf(title, period, inventory.EXPORT_HEADERS, rows, 'equipment_status.pdf',
                       period_label='Filters', wrap=True)


# analytics — Reporting & Analytics overview. Shared by admin (sees every
# lab) and lab incharge (forced to their own lab) — same layout, scoped data.
class AnalyticsView(RoleRequiredMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/analytics.html'

    def get_context_data(self, **kwargs):
        from issues.models import Issue
        from labs.reports import _session_hours, _scoped_lab_id, _visible_labs, _clean_id, pc_health_summary
        from scheduling.models import Session, SessionCheckIn
        from labs.models import ReportLog
        from django.contrib.auth import get_user_model
        from django.db.models import Q
        from django.utils import timezone
        from datetime import timedelta, date as date_cls, datetime
        import calendar

        User = get_user_model()
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        today = timezone.localdate()   # local date; .now().date() is the UTC date

        # --- date range filter (preset dropdown, or custom date_from/date_to) ---
        range_key = self.request.GET.get('range', 'this_month')
        if range_key == 'custom' and self.request.GET.get('date_from') and self.request.GET.get('date_to'):
            try:
                date_from = datetime.strptime(self.request.GET['date_from'], '%Y-%m-%d').date()
                date_to = datetime.strptime(self.request.GET['date_to'], '%Y-%m-%d').date()
            except ValueError:
                range_key = 'this_month'
                date_from = date_to = None
        else:
            date_from = date_to = None

        if date_from is None:
            if range_key == 'last_month':
                last_day_prev = today.replace(day=1) - timedelta(days=1)
                date_from, date_to = last_day_prev.replace(day=1), last_day_prev
            elif range_key == 'this_week':
                date_from, date_to = today - timedelta(days=today.weekday()), today
            elif range_key == 'last_7_days':
                date_from, date_to = today - timedelta(days=6), today
            else:
                range_key = 'this_month'
                date_from, date_to = today.replace(day=1), today

        ctx['range_key'] = range_key
        ctx['date_from'] = date_from
        ctx['date_to'] = date_to

        # --- lab / instructor / status filters ---
        lab_id = _scoped_lab_id(self.request, self.request.GET.get('lab', ''))
        instructor_id = _clean_id(self.request.GET.get('instructor', ''))
        status_filter = self.request.GET.get('status', '')

        ctx['selected_lab'] = lab_id
        ctx['selected_instructor'] = instructor_id
        ctx['selected_status'] = status_filter
        ctx['is_incharge'] = (user.role == 'incharge')
        ctx['all_labs'] = _visible_labs(self.request)
        ctx['instructors'] = User.objects.filter(role='instructor').order_by('first_name', 'last_name')
        ctx['status_choices'] = Issue.STATUS

        labs_qs = Lab.objects.filter(pk=lab_id) if lab_id else Lab.objects.all()
        labs_qs = labs_qs.order_by('name')

        # --- top metric cards ---
        pcs_qs = PC.objects.active().filter(lab__in=labs_qs)
        ctx['total_labs'] = labs_qs.count()
        ctx['total_pcs'] = pcs_qs.count()

        sessions_qs = Session.objects.filter(
            lab__in=labs_qs, date__gte=date_from, date__lte=date_to
        ).select_related('lab', 'instructor')
        if instructor_id:
            sessions_qs = sessions_qs.filter(instructor_id=instructor_id)
        sessions_list = list(sessions_qs)
        ctx['total_reservations'] = len(sessions_list)

        # Per-class session attendance (attended / expected records over the
        # rostered classes in the filtered lab/instructor/date range); the same
        # definition as the Instructor and In-Charge dashboards. Computed once
        # per session and reused by the weekly trend chart below.
        from accounts.attendance.dashboard import class_attendance_rate, session_class_attendance
        attendance_by_session = {s.pk: session_class_attendance(s) for s in sessions_list}
        ctx['attendance_rate'] = class_attendance_rate(attendance_by_session.values())

        issues_qs = Issue.objects.official().filter(lab__in=labs_qs)  # no pending / rejected reports
        # "Pending" = not resolved yet (open, assigned or in progress), so
        # Pending + Resolved = Total. Same rule as PC allocation's open issues.
        pending_issues = issues_qs.active().count()
        ctx['maintenance_issues_pending'] = pending_issues

        # --- lab utilization (bars + "most used laboratories") ---
        # Same capacity rule as the Lab Utilization report and its exports
        # (labs.operating_schedule.capacity_hours): only the lab's own
        # operating days within the selected range count.
        utilization_rows = []
        for lab in labs_qs:
            lab_sessions = [s for s in sessions_list if s.lab_id == lab.id]
            total_hours = sum(_session_hours(s) for s in lab_sessions)
            pct = round(utilization_pct(total_hours, capacity_hours(lab, date_from, date_to)))
            utilization_rows.append({'lab': lab, 'sessions': len(lab_sessions), 'pct': min(pct, 100)})
        utilization_rows.sort(key=lambda r: r['pct'], reverse=True)
        ctx['utilization_rows'] = utilization_rows
        ctx['lab_utilization_avg'] = (
            round(sum(r['pct'] for r in utilization_rows) / len(utilization_rows))
            if utilization_rows else 0
        )

        # --- equipment status donut: PC health, not inventory items, since
        # the "Total PCs" metric above is what this chart's total matches.
        # Working / Offline / Maintenance / Damaged (+ Unknown), % of all PCs.
        # Offline = powered off or unreachable, NOT damaged (it used to be
        # counted as Damaged, so after hours nearly every PC looked broken).
        ctx['equipment_status'] = pc_health_summary(pcs_qs)

        # --- attendance trend: weekly buckets across the selected range ---
        week_buckets = []
        cursor = date_from
        bucket_index = 1
        while cursor <= date_to and bucket_index <= 6:
            bucket_end = min(cursor + timedelta(days=6), date_to)
            bucket_sessions = [s for s in sessions_list if cursor <= s.date <= bucket_end]
            week_buckets.append({
                'label': f'Week {bucket_index}',
                'pct': class_attendance_rate(attendance_by_session[s.pk] for s in bucket_sessions),
            })
            cursor += timedelta(days=7)
            bucket_index += 1
        ctx['attendance_trend'] = week_buckets

        # --- reservations trend: last 6 calendar months, independent of the
        # date-range filter (a short-term filter shouldn't erase the trend),
        # but within the lab scope and the Instructor filter like every
        # other session metric on this page ---
        trend_qs = Session.objects.filter(lab__in=labs_qs)
        if instructor_id:
            trend_qs = trend_qs.filter(instructor_id=instructor_id)
        trend = []
        # build the last 6 (year, month) pairs ending at the current month
        pairs = []
        y, m = today.year, today.month
        for _ in range(6):
            pairs.append((y, m))
            m -= 1
            if m == 0:
                m = 12
                y -= 1
        pairs.reverse()
        for y, m in pairs:
            count = trend_qs.filter(date__year=y, date__month=m).count()
            trend.append({'label': calendar.month_abbr[m], 'count': count})
        ctx['reservations_trend'] = trend

        # --- top active instructors (this range) ---
        by_instructor = {}
        for s in sessions_list:
            if not s.instructor_id:
                continue
            entry = by_instructor.setdefault(s.instructor, {'sessions': 0})
            entry['sessions'] += 1
        top_instructors = sorted(
            ({'instructor': i, 'sessions': v['sessions']} for i, v in by_instructor.items()),
            key=lambda r: r['sessions'], reverse=True
        )[:5]
        max_sessions = max((r['sessions'] for r in top_instructors), default=1)
        for r in top_instructors:
            r['bar_pct'] = round(r['sessions'] / max_sessions * 100) if max_sessions else 0
        ctx['top_instructors'] = top_instructors

        # --- maintenance summary ---
        ctx['maintenance_summary'] = {
            'pending': pending_issues,
            'resolved': issues_qs.filter(status='resolved').count(),
            'under_repair': InventoryItem.objects.filter(lab__in=labs_qs, status='under_maintenance').count(),
            'total': issues_qs.count(),
        }

        # --- issue breakdown by type, honoring the Status filter ---
        from django.db.models import Count
        breakdown_qs = issues_qs
        if status_filter:
            breakdown_qs = breakdown_qs.filter(status=status_filter)
        ctx['issue_breakdown'] = breakdown_qs.values('issue_type').annotate(
            count=Count('id')
        ).order_by('-count')

        # --- recent generated reports ---
        recent_reports = ReportLog.objects.select_related('generated_by', 'lab')
        if user.role == 'incharge':
            recent_reports = recent_reports.filter(
                Q(lab_id=incharge_lab_id(user)) | Q(generated_by=user)
            )
        ctx['recent_reports'] = recent_reports.order_by('-generated_at')[:8]

        return ctx


# Every role sees only the notifications addressed to them (see
# get_base_queryset); notify() already scopes a Lab In-Charge's to their lab.
class AlertsView(RoleRequiredMixin, ListView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/alerts.html'
    context_object_name = 'alerts'

    def get_base_queryset(self):
        # Every role sees only its OWN inbox. notify() stores one row per
        # recipient, so listing Notification.objects.all() for Admin showed
        # each event once per recipient (Admin + every other Admin + the
        # lab's In-Charge...), the "same notification three times" bug, and
        # mixed in other users' items (instructors' reservation codes) that
        # Admin could not mark as read.
        from notifications.models import Notification
        return Notification.objects.filter(user=self.request.user).select_related('lab')

    def get_queryset(self):
        from notifications.filters import apply_filters
        return apply_filters(self.get_base_queryset(), self.request)

    def get_context_data(self, **kwargs):
        from notifications.filters import stat_counts, CATEGORY_CHOICES
        from notifications.models import Notification
        ctx = super().get_context_data(**kwargs)
        # Same queryset as the list and the topbar badge, so the counts match.
        ctx['stats'] = stat_counts(self.get_base_queryset())
        ctx['category_choices'] = CATEGORY_CHOICES
        ctx['selected_category'] = self.request.GET.get('category', 'all')
        ctx['q'] = self.request.GET.get('q', '')
        ctx['sort'] = self.request.GET.get('sort', 'latest')
        return ctx


# equipment health for lab in-charge
class EquipmentView(RoleRequiredMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/equipment.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        ctx['labs'] = scope_to_incharge_lab(Lab.objects.prefetch_related('pcs'), user, 'pk')
        ctx['items'] = scope_to_incharge_lab(InventoryItem.objects.select_related('lab'), user, 'lab_id')
        pcs = scope_to_incharge_lab(PC.objects.active(), user, 'lab_id')
        ctx['total_pcs'] = pcs.count()
        ctx['online_pcs'] = pcs.filter(status='online').count()
        return ctx


# ---------------------------------------------------------------------------
# Equipment (inventory) management: view details, status, maintenance,
# repair history, and equipment-specific issue reporting.
# ---------------------------------------------------------------------------

class InventoryDetailView(RoleRequiredMixin, ModalDetailMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/inventory_detail.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        item = get_object_or_404(
            scope_to_incharge_lab(InventoryItem.objects.all(), self.request.user, 'lab_id'), pk=kwargs['pk'],
        )
        ctx['item'] = item
        ctx['maintenance_logs'] = item.maintenance_logs.select_related('assigned_technician').order_by('-maintenance_date')[:10]
        ctx['open_issues'] = item.issues.filter(status='open').order_by('-date_reported')
        ctx['all_issues'] = item.issues.select_related('reporter').order_by('-date_reported')[:10]
        ctx['manual_statuses'] = MANUAL_STATUSES
        ctx['inspections'] = item.inspections.select_related('inspector', 'discrepancy_issue')[:10]
        ctx['movements'] = item.movements.select_related('from_lab', 'from_pc', 'to_lab', 'to_pc', 'related_asset', 'actor')[:10]
        # "Transfers and replacements" as plain-English history (display only).
        from labs.asset_history import history_entries
        ctx['history'] = history_entries(item, self.request.user)
        ctx['retired_previous_pc'] = (item.movements.filter(from_pc__isnull=False)
                                      .select_related('from_pc').first().from_pc
                                      if item.status == 'retired' and item.movements.filter(from_pc__isnull=False).exists()
                                      else None)
        ctx['linked_issues'] = item.linked_issues.official().order_by('-created_at')[:10]  # confirmed only
        ctx['unresolved_linked_issues'] = item.linked_issues.active().exists()
        ctx['open_maintenance'] = item.maintenance_logs.filter(completed=False).order_by('-pk').first()
        ctx['active_maintenance'] = (item.maintenance_logs.filter(completed=False, started_on__isnull=False)
                                     .order_by('pk').first())
        return ctx


class RetiredEquipmentView(InventoryListPaginationMixin, RoleRequiredMixin, ListView):
    """Read-only retired asset register; records/historical movements are preserved."""
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/inventory_retired.html'
    context_object_name = 'items'

    def get_paginate_by(self, queryset):
        from labs.inventory import page_size
        return page_size(self.request)

    def get_queryset(self):
        from django.db.models import Q
        from labs.inventory import scoped_items
        # Rows removed with "Remove Selected" stay in the database (and in the
        # exports) but are not listed here.
        qs = (scoped_items(self.request.user).filter(status='retired', retired_list_hidden=False)
              .select_related('lab', 'retired_by'))
        self.search_q = self.request.GET.get('q', '').strip()[:120]
        self.selected_type = self.request.GET.get('type', '').strip()
        self.selected_lab = self.request.GET.get('lab', '').strip()
        from labs.asset_types import ASSET_TYPE_CHOICES
        if self.selected_type not in dict(ASSET_TYPE_CHOICES):
            self.selected_type = ''
        if self.selected_type:
            qs = qs.filter(asset_type=self.selected_type)
        if self.search_q:
            qs = qs.filter(Q(name__icontains=self.search_q) | Q(asset_tag__icontains=self.search_q)
                           | Q(brand__icontains=self.search_q) | Q(model_name__icontains=self.search_q)
                           | Q(serial_number__icontains=self.search_q))
        if self.request.user.role == 'admin' and self.selected_lab.isdecimal():
            qs = qs.filter(lab_id=self.selected_lab)
        else:
            self.selected_lab = ''
        return qs.order_by('-retired_at', '-pk')

    def get_context_data(self, **kwargs):
        from urllib.parse import urlencode
        from labs import inventory
        from labs.asset_types import ASSET_TYPE_CHOICES
        from labs.models import AssetMovement
        ctx = super().get_context_data(**kwargs)
        retired_all = inventory.scoped_items(self.request.user).filter(status='retired')
        ctx['retired_count'] = retired_all.count()
        ctx['removed_count'] = retired_all.filter(retired_list_hidden=True).count()
        # Re-check the rows of a refused "Remove Selected" (?selected=1,2).
        ctx['preselected'] = {int(v) for v in self.request.GET.get('selected', '').split(',') if v.isdecimal()}
        ctx['search_q'] = self.search_q
        ctx['selected_type'] = self.selected_type
        ctx['selected_lab'] = self.selected_lab
        ctx['type_choices'] = ASSET_TYPE_CHOICES
        ctx['labs'] = scope_to_incharge_lab(Lab.objects.order_by('name'), self.request.user, 'pk')
        ctx['page_sizes'] = inventory.PAGE_SIZES
        ctx['per_page'] = inventory.page_size(self.request)
        ctx['page_links'] = inventory.pagination_links(ctx['page_obj'])
        keep = {k: v for k, v in {'q': self.search_q, 'type': self.selected_type,
                                  'lab': self.selected_lab, 'per_page': str(ctx['per_page'])}.items() if v}
        ctx['qs_no_page'] = urlencode(keep)
        for item in ctx['items']:
            # Previous PC comes from saved asset movements, NEVER from an invented assignment.
            movement = (AssetMovement.objects.filter(asset=item, from_pc__isnull=False)
                        .select_related('from_pc').order_by('-moved_on', '-pk').first())
            item.previous_workstation = movement.from_pc if movement else None
            # Replacement history from the saved replacement link (Add
            # Equipment -> Replacement For); the retired record is unchanged.
            from labs.replacement_registration import recorded_replacement
            from labs.retired_list import removal_block_reason
            item.replacement = recorded_replacement(item)
            item.removal_block_reason = removal_block_reason(item, item.replacement)
        return ctx


class InventoryStatusListView(RoleRequiredMixin, TemplateView):
    """The separate Equipment Status page is now the Inventory table itself
    (one table, not two). Old links / bookmarks land there, filters kept."""
    allowed_roles = ['admin', 'incharge']

    def get(self, request, *args, **kwargs):
        query = request.GET.urlencode()
        return redirect(reverse('inventory') + (f'?{query}' if query else ''))


# Lifecycle states that only an inspection / disposal workflow may set.
# Has issue may be chosen by hand (Admin / In-Charge) as well as being set
# automatically when an issue is reported on the item.
WORKFLOW_ONLY_STATUSES = ('missing', 'for_disposal', 'disposed')
MANUAL_STATUSES = [(v, l) for v, l in InventoryItem.STATUS if v not in WORKFLOW_ONLY_STATUSES]


def inventory_status_update(request, pk):
    if not request.user.is_authenticated or request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied
    item = get_object_or_404(scope_to_incharge_lab(InventoryItem.objects.all(), request.user, 'lab_id'), pk=pk)
    redirect_target = 'inventory_detail' if request.POST.get('next') == 'detail' else 'inventory'
    redirect_args = [item.pk] if redirect_target == 'inventory_detail' else []
    # Opened from PC Power Status -> Linked equipment (return_to): errors keep
    # that modal open, success goes back to the same PC's list. Same checks
    # and save logic either way.
    from labs.linked_actions import linked_return_url
    linked = linked_return_url(request) if is_modal_request(request) else ''
    errors = []

    def fail(text):
        errors.append(str(text))
        if not linked:
            messages.error(request, text)

    def done():
        if linked:
            if errors:
                return JsonResponse({'success': False, 'error': ' '.join(errors)})
            return JsonResponse({'success': True, 'modal_url': linked})
        return modal_redirect(request, redirect_target, *redirect_args)

    if request.method == 'POST' and linked:
        expected_pc = request.POST.get('expected_pc', '')
        if item.status == 'retired':
            fail(f'"{item}" is already retired.')
            return done()
        if expected_pc and str(item.assigned_pc_id or '') != expected_pc:
            fail(f'"{item}" is no longer assigned to this workstation (it was moved meanwhile). Nothing was changed.')
            return done()
    if request.method == 'POST' and item.status == 'retired':
        raise PermissionDenied('Retired equipment records are read-only.')
    if request.method == 'POST':
        new_status = request.POST.get('status')
        from labs.forms import inventory_state_error
        state_error = inventory_state_error(item.condition, new_status)
        if item.status == 'missing' and new_status != 'missing':
            # Only an inspection that finds it brings a Missing item back.
            fail(f'"{item}" is Missing. Record an inspection that finds it to bring it back.')
        elif new_status in WORKFLOW_ONLY_STATUSES:
            # Missing comes from a physical inspection; For disposal / Disposed
            # from the disposal workflow. Never a plain dropdown change.
            fail(f'"{dict(InventoryItem.STATUS)[new_status]}" is set through its own workflow '
                                    f'(inspection or disposal), not here.')
        elif new_status == 'has_issue' and item.maintenance_logs.filter(completed=False, started_on__isnull=False).exists():
            # Maintenance takes priority over Has issue while it is running.
            fail(f'"{item}" has active maintenance, which takes priority over Has issue. '
                                    'Complete it in Maintenance Logs first; unresolved issues will then show it as Has issue.')
        elif new_status == 'in_service' and item.needs_inspection:
            fail(f'Verify the condition of "{item}" (record an inspection) before marking it In service.')
        elif new_status == 'in_service' and item.linked_issues.active().exists():
            fail('Resolve linked reported issues before marking this equipment In Service.')
        elif new_status == 'in_service' and item.maintenance_logs.filter(completed=False, started_on__isnull=False).exists():
            fail('This equipment still has active maintenance. Complete it in Maintenance Logs before marking it In service.')
        elif state_error:
            fail(state_error)
        elif new_status == 'retired':
            # Retire through the shared workflow: the record and its history
            # stay, it leaves its workstation (recorded), and a required
            # component keeps that PC restricted until a valid replacement is
            # assigned. The automatic PC status is never changed.
            from django.core.exceptions import ValidationError
            from labs.asset_workflows import retire_asset
            try:
                retire_asset(item, request.user, request.POST.get('reason') or '')
            except ValidationError as error:
                fail('; '.join(error.messages))
                return done()
            messages.success(request, f'"{item.name}" retired. Its record and history are kept.')
        elif new_status in dict(InventoryItem.STATUS):
            was_already_retired = (item.status == 'retired')
            item.status = new_status
            update_fields = ['status']
            # Retirement traceability — stamped the moment status BECOMES
            # Retired; a re-submit while it's already Retired (nothing
            # actually changed) leaves the original timestamp/who/reason
            # alone instead of overwriting them. Un-retiring (choosing a
            # different status afterward) clears the trail, since it no
            # longer describes the item's current state.
            if new_status == 'retired' and not was_already_retired:
                from django.utils import timezone
                item.retired_at = timezone.now()
                item.retired_by = request.user
                item.retirement_reason = (request.POST.get('reason') or '').strip()
                update_fields += ['retired_at', 'retired_by', 'retirement_reason']
            elif new_status != 'retired' and was_already_retired:
                item.retired_at = None
                item.retired_by = None
                item.retirement_reason = ''
                update_fields += ['retired_at', 'retired_by', 'retirement_reason']
            # THREE_WAY_MAINTENANCE_SYNC_V1
            from django.db import transaction
            from labs.inventory_pc_sync import sync_pc_for_equipment
            from labs.maintenance_sync import ensure_active_maintenance
            from django.core.exceptions import ValidationError
            try:
                with transaction.atomic():
                    if new_status == 'under_maintenance':
                        ensure_active_maintenance(
                            item, request.user,
                            (request.POST.get('reason') or 'Maintenance from Inventory').strip(),
                        )
                    item.save(update_fields=update_fields)
                    sync_pc_for_equipment(item, request.user)
            except ValidationError as error:
                fail('; '.join(error.messages))
                return done()
            messages.success(request, f'Status updated for "{item.name}".')
        return done()
    return done()


@login_required
def inventory_retire(request, pk):
    """Retire Equipment confirmation (PC Power Status -> Linked equipment ->
    Actions): names the item, its lab and the workstation it leaves, and posts
    to the same inventory_status_update (status Retired + reason) that the
    Inventory status form uses, so retire_asset() does the save, the movement
    history and the PC restriction exactly as from Inventory. GET only."""
    if request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied
    from labs.linked_actions import linked_return_url
    from labs.pc_restrictions import is_required
    item = get_object_or_404(scope_to_incharge_lab(
        InventoryItem.objects.select_related('lab', 'assigned_pc'), request.user, 'lab_id'), pk=pk)
    modal = is_modal_request(request)
    return render(request, 'labs/inventory_retire_confirm.html', {
        'item': item, 'pc': item.assigned_pc, 'required': is_required(item.asset_type),
        'can_retire': item.status not in ('retired', 'disposed', 'missing'),
        'return_to': linked_return_url(request),
        'base_template': 'partials/bare.html' if modal else 'base.html', 'is_modal': modal,
    })


class MaintenanceLogListView(InventoryListPaginationMixin, RoleRequiredMixin, ListView):
    """Maintenance Logs: every maintenance of the user's labs, newest first,
    open ones on top. Filters: Search, Status (Scheduled / In progress /
    Completed), Outcome; Laboratory for Admin only. 10/25/50 per page."""
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/maintenance_logs.html'
    context_object_name = 'logs'
    STATES = [('scheduled', 'Scheduled'), ('in_progress', 'In progress'), ('completed', 'Completed')]
    DUE = [('today', 'Due today'), ('overdue', 'Overdue')]

    def get_paginate_by(self, queryset):
        from labs import inventory
        return inventory.page_size(self.request)

    def get_queryset(self):
        from django.db.models import Q
        from labs.reports import _clean_id
        get = self.request.GET
        self.f = {
            'q': get.get('q', '').strip(),
            'state': get.get('state', '') if get.get('state', '') in dict(self.STATES) else '',
            'outcome': get.get('outcome', '') if get.get('outcome', '') in dict(MaintenanceLog.OUTCOME) else '',
            'lab': '' if self.request.user.role == 'incharge' else _clean_id(get.get('lab', '')),
            # not completed and planned for today / before today (local date):
            # the In-Charge dashboard's Equipment Checks card links here with it
            'due': get.get('due', '') if get.get('due', '') in dict(self.DUE) else '',
        }
        from labs.scope import maintenance_lab_q, scope_maintenance
        qs = scope_maintenance(
            MaintenanceLog.objects.select_related('equipment', 'equipment__lab', 'equipment__assigned_pc',
                                                  'pc', 'pc__lab', 'assigned_technician', 'issue'),
            self.request.user,
        ).filter(maintenance_list_hidden=False)
        f = self.f
        if f['q']:
            qs = qs.filter(Q(equipment__name__icontains=f['q']) | Q(equipment__asset_tag__icontains=f['q'])
                           | Q(pc__pc_id__icontains=f['q'])
                           | Q(problem__icontains=f['q']) | Q(notes__icontains=f['q']))
        if f['state'] == 'completed':
            qs = qs.filter(completed=True)
        elif f['state'] == 'in_progress':
            qs = qs.filter(completed=False, started_on__isnull=False)
        elif f['state'] == 'scheduled':
            qs = qs.filter(completed=False, started_on__isnull=True)
        if f['outcome']:
            qs = qs.filter(outcome=f['outcome'])
        if f['lab']:
            qs = qs.filter(maintenance_lab_q(f['lab']))
        if f['due']:
            from labs.incharge_dashboard import due_checks
            qs = due_checks(qs, f['due'])
        return qs.order_by('completed', '-maintenance_date', '-pk')

    def get_context_data(self, **kwargs):
        from labs import inventory
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        from labs.scope import scope_maintenance
        ctx['pending_count'] = scope_maintenance(MaintenanceLog.objects.filter(completed=False, maintenance_list_hidden=False), user).count()
        ctx['all_labs'] = scope_to_incharge_lab(Lab.objects.order_by('name'), user, 'pk')
        ctx['states'], ctx['outcomes'], ctx['dues'] = self.STATES, MaintenanceLog.OUTCOME, self.DUE
        ctx['f'], ctx['filters_active'] = self.f, any(self.f.values())
        ctx['page_sizes'], ctx['per_page'] = inventory.PAGE_SIZES, inventory.page_size(self.request)
        keep = {k: v for k, v in self.f.items() if v}
        if ctx['per_page'] != inventory.PAGE_SIZES[0]:
            keep['per_page'] = ctx['per_page']
        ctx['qs_no_page'] = urlencode(keep)
        ctx['page_links'] = inventory.pagination_links(ctx['page_obj'])
        ctx['can_schedule'] = user.role == 'admin' or bool(user.assigned_lab_id)
        # Equipment on this page that already has maintenance in progress:
        # its other scheduled records can't be started (also refused server-side).
        page_equipment = [log.equipment_id for log in ctx['page_obj'].object_list if log.equipment_id]
        ctx['busy_equipment_ids'] = set(MaintenanceLog.objects.filter(
            completed=False, started_on__isnull=False, equipment_id__in=page_equipment,
        ).values_list('equipment_id', flat=True))
        return ctx


def _recent_duplicate_maintenance(form):
    """An identical, still-open maintenance record (same equipment, problem
    and planned date) saved within MAINTENANCE_DUPLICATE_WINDOW_SECONDS — a
    repeated submission of the same form, not a new job. None otherwise."""
    from django.conf import settings
    data = form.cleaned_data
    window = getattr(settings, 'MAINTENANCE_DUPLICATE_WINDOW_SECONDS', 120)
    # Every submitted field must match: a different technician, note or
    # linked report is a separate, intended record.
    return (MaintenanceLog.objects.filter(
        equipment=data.get('equipment'), completed=False, maintenance_date=data.get('maintenance_date'),
        problem=(data.get('problem') or '').strip(), notes=(data.get('notes') or '').strip(),
        assigned_technician=data.get('assigned_technician'), issue=data.get('issue'),
        created_at__gte=timezone.now() - timedelta(seconds=window)).order_by('-pk').first())


class MaintenanceScheduleCreateView(RoleRequiredMixin, ModalFormMixin, CreateView):
    """Schedule maintenance (Admin, or a Lab In-Charge for their own lab),
    optionally for a report (?issue=) and started right away."""
    allowed_roles = ['admin', 'incharge']
    model = MaintenanceLog
    form_class = MaintenanceScheduleForm
    template_name = 'labs/maintenance_schedule_form.html'
    success_url = reverse_lazy('maintenance_logs')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def get_initial(self):
        from issues.models import Issue
        from issues.views import scope_issues
        from labs.reports import _clean_id
        initial = super().get_initial()
        initial['maintenance_date'] = timezone.localdate()
        equipment_id = _clean_id(self.request.GET.get('equipment', ''))
        if equipment_id:
            initial['equipment'] = equipment_id
        issue_id = _clean_id(self.request.GET.get('issue', ''))
        issue = scope_issues(Issue.objects.all(), self.request.user).filter(pk=issue_id).first() if issue_id else None
        if issue is not None:
            initial.update(issue=issue.pk, problem=f'{issue.title}\n{issue.description}'.strip()[:2000],
                           start_now=True)
            if issue.asset_id:
                initial['equipment'] = issue.asset_id
        return initial

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        form = ctx.get('form')
        from labs.linked_actions import linked_return_url
        ctx['return_to'] = linked_return_url(self.request)
        equipment_id = form['equipment'].value() if form is not None else None
        if ctx['return_to'] and str(equipment_id or '').isdigit():
            ctx['target_equipment'] = (InventoryItem.objects.select_related('lab', 'assigned_pc')
                                       .filter(pk=equipment_id).first())
        issue_id = form['issue'].value() if form is not None else None
        if issue_id:
            from issues.models import Issue
            ctx['linked_issue'] = Issue.objects.filter(pk=issue_id).first()
        return ctx

    def form_valid(self, form):
        from django.core.exceptions import ValidationError
        from django.db import transaction
        from labs.maintenance_workflows import start_maintenance
        try:
            with transaction.atomic():
                # One submission = one record: the item row is locked and an
                # identical open record saved moments ago (a double click or
                # resubmit) is reused instead of creating a second one.
                item = form.cleaned_data.get('equipment')
                if item is not None:
                    InventoryItem.objects.select_for_update().filter(pk=item.pk).exists()
                    duplicate = _recent_duplicate_maintenance(form)
                    if duplicate is not None:
                        messages.info(self.request, f'Maintenance #{duplicate.pk} for "{item}" was already saved; '
                                                    'no duplicate was created.')
                        from labs.linked_actions import linked_success
                        self.object = duplicate
                        plain = (JsonResponse({'success': True}) if is_modal_request(self.request)
                                 else redirect(self.get_success_url()))
                        return linked_success(self.request, plain)
                response = super().form_valid(form)
                if form.cleaned_data.get('start_now'):
                    start_maintenance(self.object, self.request.user)
        except ValidationError as exc:
            for msg in exc.messages:
                form.add_error(None, msg)
            self.object = None
            return self.form_invalid(form)
        log = self.object
        transaction.on_commit(lambda: notify_service.notify_maintenance_submitted(log))
        messages.success(self.request, 'Maintenance started: the item is now Under maintenance.'
                         if form.cleaned_data.get('start_now') else 'Maintenance scheduled.')
        from labs.linked_actions import linked_success
        return linked_success(self.request, response)


@login_required
def maintenance_start(request, pk):
    """Start scheduled maintenance: the item goes Under maintenance."""
    if request.user.role not in ['admin', 'incharge']:
        raise PermissionDenied
    from labs.scope import scope_maintenance
    log = get_object_or_404(scope_maintenance(MaintenanceLog.objects.all(), request.user), pk=pk)
    if request.method != 'POST':
        return redirect('maintenance_logs')
    from django.core.exceptions import ValidationError
    from labs.maintenance_workflows import start_maintenance
    try:
        log = start_maintenance(log, request.user)
        text = f'Maintenance started: "{log.subject_name}" is now Under maintenance.'
        if log.pc_id:
            text += f' {log.pc.pc_id} can\'t be allocated or used until it is returned to service.'
        messages.success(request, text)
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))
    return redirect(request.POST.get('next') if request.POST.get('next', '').startswith('/') else 'maintenance_logs')


@login_required
def maintenance_complete(request, pk):
    """Record completion: outcome + work performed. Only "Fixed" (with the
    condition after repair) returns the item to service."""
    if request.user.role not in ['admin', 'incharge']:
        raise PermissionDenied
    from labs.scope import scope_maintenance
    log = get_object_or_404(
        scope_maintenance(MaintenanceLog.objects.select_related('equipment', 'issue', 'pc', 'pc__lab'), request.user),
        pk=pk,
    )
    if log.completed:
        # Recorded once: notes are not overwritten and nobody is notified again.
        messages.error(request, 'This maintenance was already recorded as completed.')
        return redirect('maintenance_logs')
    from labs.forms import MaintenanceCompletionForm
    form = MaintenanceCompletionForm(request.POST or None, log=log)
    if request.method == 'POST' and form.is_valid():
        from django.core.exceptions import ValidationError
        from labs.maintenance_workflows import complete_maintenance
        d = form.cleaned_data
        try:
            log, notes = complete_maintenance(log, request.user, d['completed_on'], d['outcome'], d['work_performed'],
                                              d.get('resulting_condition') or '', bool(d.get('resolve_issue')))
        except ValidationError as exc:
            for msg in exc.messages:
                form.add_error(None, msg)
        else:
            head = f'Maintenance completed ({log.get_outcome_display()}).'
            if log.equipment_id:
                log.equipment.refresh_from_db()
                item = log.equipment
                head += f' "{item}" is now {item.get_status_display()} / {item.get_condition_display()}.'
            messages.success(request, ' '.join([head] + notes))
            from labs.linked_actions import linked_success
            return linked_success(request, redirect('maintenance_logs'))
    from labs.linked_actions import linked_return_url
    modal = is_modal_request(request)
    return render(request, 'labs/maintenance_complete_form.html', {
        'log': log, 'form': form, 'item': log.equipment, 'return_to': linked_return_url(request),
        'base_template': 'partials/bare.html' if modal else 'base.html', 'is_modal': modal})


class RepairHistoryView(RoleRequiredMixin, ListView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/repair_history.html'
    context_object_name = 'logs'

    def get_queryset(self):
        from labs.scope import scope_maintenance
        qs = scope_maintenance(
            MaintenanceLog.objects.select_related('equipment', 'assigned_technician', 'pc').filter(completed=True),
            self.request.user,
        )
        from labs.reports import _clean_id, _parse_date
        # Invalid values (?equipment=abc, ?date_from=notadate) are ignored, not a 500.
        equipment_id = _clean_id(self.request.GET.get('equipment'))
        technician_id = _clean_id(self.request.GET.get('technician'))
        date_from = _parse_date(self.request.GET.get('date_from'), None)
        date_to = _parse_date(self.request.GET.get('date_to'), None)
        status = self.request.GET.get('status')

        if equipment_id:
            qs = qs.filter(equipment_id=equipment_id)
        if technician_id:
            qs = qs.filter(assigned_technician_id=technician_id)
        if date_from:
            qs = qs.filter(maintenance_date__gte=date_from)
        if date_to:
            qs = qs.filter(maintenance_date__lte=date_to)
        if status == 'pending':
            qs = MaintenanceLog.objects.none()  # this view only ever shows completed repairs
        return qs.order_by('-completed_at')

    def get_context_data(self, **kwargs):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        ctx = super().get_context_data(**kwargs)
        ctx['equipment_list'] = scope_to_incharge_lab(
            InventoryItem.objects.all(), self.request.user, 'lab_id',
        ).order_by('name')
        from django.db.models import Q
        lab_id = incharge_lab_id(self.request.user)
        if lab_id:
            # In-Charge: their own lab's In-Charge(s) + whoever did repairs in their lab.
            done_by = self.get_queryset().exclude(assigned_technician=None).values('assigned_technician')
            ctx['technicians'] = User.objects.filter(
                Q(role='incharge', assigned_lab_id=lab_id) | Q(pk__in=done_by)
            ).distinct().order_by('first_name', 'last_name')
        else:
            ctx['technicians'] = User.objects.filter(role__in=['admin', 'incharge'])
        ctx['selected_equipment'] = self.request.GET.get('equipment', '')
        ctx['selected_technician'] = self.request.GET.get('technician', '')
        ctx['date_from'] = self.request.GET.get('date_from', '')
        ctx['date_to'] = self.request.GET.get('date_to', '')
        return ctx


class EquipmentIssueListView(InventoryListPaginationMixin, RoleRequiredMixin, ListView):
    """Reported Issues: the Issues-module reports linked to inventory
    equipment (one record per problem, shared with Manage Issues), with the
    older equipment-only reports listed read-only below (never deleted).
    Filters: Search, Status, Priority; Laboratory for Admin only."""
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/equipment_issues.html'
    context_object_name = 'reports'

    def get_paginate_by(self, queryset):
        from labs import inventory
        return inventory.page_size(self.request)

    def get_queryset(self):
        from django.db.models import Q
        from issues.models import Issue
        from issues.views import scope_issues
        from labs.reports import _clean_id
        get = self.request.GET
        self.f = {
            'q': get.get('q', '').strip(),
            'status': get.get('status', '') if get.get('status', '') in dict(Issue.STATUS) else '',
            'priority': get.get('priority', '') if get.get('priority', '') in dict(Issue.PRIORITY) else '',
            'lab': '' if self.request.user.role == 'incharge' else _clean_id(get.get('lab', '')),
        }
        qs = scope_issues(Issue.objects.filter(asset__isnull=False), self.request.user).select_related(
            'asset', 'asset__assigned_pc', 'lab', 'reported_by')
        f = self.f
        if f['q']:
            qs = qs.filter(Q(title__icontains=f['q']) | Q(asset__name__icontains=f['q'])
                           | Q(asset__asset_tag__icontains=f['q']))
        for key in ('status', 'priority'):
            if f[key]:
                qs = qs.filter(**{key: f[key]})
        if f['lab']:
            qs = qs.filter(lab_id=f['lab'])
        return qs.order_by('-created_at', '-pk')

    def get_context_data(self, **kwargs):
        from issues.models import Issue
        from labs import inventory
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        ctx['legacy_reports'] = scope_to_incharge_lab(
            EquipmentIssue.objects.select_related('equipment', 'equipment__lab', 'reporter'),
            user, 'equipment__lab_id',
        ).order_by('-date_reported')
        ctx['all_labs'] = scope_to_incharge_lab(Lab.objects.order_by('name'), user, 'pk')
        ctx['status_choices'], ctx['priority_choices'] = Issue.STATUS, Issue.PRIORITY
        ctx['f'], ctx['filters_active'] = self.f, any(self.f.values())
        ctx['page_sizes'], ctx['per_page'] = inventory.PAGE_SIZES, inventory.page_size(self.request)
        keep = {k: v for k, v in self.f.items() if v}
        if ctx['per_page'] != inventory.PAGE_SIZES[0]:
            keep['per_page'] = ctx['per_page']
        ctx['qs_no_page'] = urlencode(keep)
        ctx['page_links'] = inventory.pagination_links(ctx['page_obj'])
        return ctx


@login_required
def equipment_issue_report(request):
    """Old "report equipment issue" address: new reports are Issues-module
    reports linked to the item, so old links / bookmarks go there."""
    if request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied
    from labs.reports import _clean_id
    equipment_id = _clean_id(request.GET.get('equipment', ''))
    return redirect(reverse('issue_create') + (f'?asset={equipment_id}' if equipment_id else ''))


class EquipmentIssueCreateView(RoleRequiredMixin, ModalFormMixin, CreateView):
    allowed_roles = ['admin', 'incharge']
    model = EquipmentIssue
    fields = ['equipment', 'description']
    template_name = 'labs/equipment_issue_form.html'
    success_url = reverse_lazy('equipment_issues')

    def get_initial(self):
        initial = super().get_initial()
        equipment_id = self.request.GET.get('equipment')
        if equipment_id:
            initial['equipment'] = equipment_id
        return initial

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        # Only equipment from the In-Charge's own lab can be chosen; the
        # restricted queryset also rejects other labs' items on POST.
        form.fields['equipment'].queryset = scope_to_incharge_lab(
            form.fields['equipment'].queryset, self.request.user, 'lab_id',
        )
        return form

    def form_valid(self, form):
        form.instance.reporter = self.request.user
        response = super().form_valid(form)
        notify_service.notify_equipment_issue_reported(self.object)
        messages.success(self.request, 'Issue reported.')
        return response


@login_required
def equipment_issues_redirect(request):
    """The old "Equipment reports" page is now Manage Issues filtered to
    Report type = Equipment. Signed-in staff only (anyone else goes to the
    login page / 403, like every private route). A notification's ?open=<pk>
    names an earlier equipment report, so it is carried over as
    open_equipment (on Manage Issues ?open=<pk> means an Issue)."""
    if request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied
    url = reverse('issues') + '?report_type=equipment'
    pk = (request.GET.get('open') or '').strip()
    if pk.isdigit():
        url += f'&open_equipment={pk}'
    return redirect(url)


class EquipmentIssueDetailView(RoleRequiredMixin, ModalDetailMixin, TemplateView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/equipment_issue_detail.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['equipment_issue'] = get_object_or_404(
            scope_to_incharge_lab(EquipmentIssue.objects.all(), self.request.user, 'equipment__lab_id'),
            pk=kwargs['pk'],
        )
        return ctx


@login_required
def equipment_issue_resolve(request, pk):
    if request.user.role not in ['admin', 'incharge']:
        raise PermissionDenied
    equipment_issue = get_object_or_404(
        scope_to_incharge_lab(EquipmentIssue.objects.all(), request.user, 'equipment__lab_id'), pk=pk,
    )
    if request.method == 'POST' and equipment_issue.status == 'resolved':
        messages.error(request, 'This issue was already resolved.')  # notes kept, no new notification
    elif request.method == 'POST' and not request.POST.get('resolution_notes', '').strip():
        messages.error(request, 'Add resolution notes to mark this issue as resolved.')
    elif request.method == 'POST':
        equipment_issue.resolution_notes = request.POST.get('resolution_notes', '').strip()
        equipment_issue.status = 'resolved'
        equipment_issue.resolved_at = timezone.now()
        equipment_issue.save(update_fields=['resolution_notes', 'status', 'resolved_at'])
        notify_service.notify_equipment_issue_resolved(equipment_issue)
        messages.success(request, 'Resolution saved.')
    return modal_redirect(request, 'equipment_issues')



# ---------------------------------------------------------------------------
# Inventory Phase 2: physical inspection, transfer, replacement, checklist.
# The rules live in labs.asset_workflows (transactional, row-locked);
# these views only collect input and show the outcome.
# ---------------------------------------------------------------------------
class _AssetActionView(RoleRequiredMixin, ModalFormMixin, FormView):
    allowed_roles = ['admin', 'incharge']

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and getattr(request.user, 'role', None) in self.allowed_roles:
            self.asset = get_object_or_404(
                scope_to_incharge_lab(InventoryItem.objects.select_related('lab', 'assigned_pc'), request.user,
                                      'lab_id'), pk=kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['item'] = self.asset
        return ctx

    def get_success_url(self):
        return reverse('inventory')

    def form_valid(self, form):
        from django.core.exceptions import ValidationError
        try:
            message = self.perform(form)
        except ValidationError as exc:
            for msg in exc.messages:
                form.add_error(None, msg)
            return self.form_invalid(form)
        messages.success(self.request, message)
        return super().form_valid(form)


class AssetInspectionView(_AssetActionView):
    template_name = 'labs/asset_inspection_form.html'

    def get_form_class(self):
        from labs.forms import InspectionForm
        return InspectionForm

    def perform(self, form):
        from labs.asset_workflows import record_inspection
        d = form.cleaned_data
        inspection, created = record_inspection(
            self.asset, self.request.user, d['inspected_on'], d['located'] == 'yes',
            d.get('observed_condition') or '', d.get('findings') or '')
        if not created:
            return f'This inspection of "{self.asset}" was already recorded.'
        if not inspection.located:
            return f'"{self.asset}" is now Missing, with a linked discrepancy report in Manage Issues.'
        return f'Inspection recorded for "{self.asset}" ({inspection.get_observed_condition_display()}).'


class AssetTransferView(_AssetActionView):
    template_name = 'labs/asset_transfer_form.html'

    def get_form_class(self):
        from labs.forms import TransferForm
        return TransferForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.update(user=self.request.user, asset=self.asset)
        return kwargs

    def perform(self, form):
        from labs.asset_workflows import transfer_asset
        d = form.cleaned_data
        move = transfer_asset(self.asset, self.request.user, d['to_lab'], d.get('to_pc'), d['moved_on'], d['reason'])
        where = move.to_lab.name + (f' / {move.to_pc.pc_id}' if move.to_pc else '')
        return f'"{self.asset}" moved to {where}.'


class InspectionChecklistView(RoleRequiredMixin, TemplateView):
    """Inspect a whole laboratory in one go: one row per active asset, mark
    each Found / Not found (+ condition, findings). Rows left blank are not
    recorded. Each row goes through the same record_inspection() rules."""
    allowed_roles = ['admin', 'incharge']
    template_name = 'labs/inventory_checklist.html'

    def _lab(self):
        from labs.reports import _clean_id
        user = self.request.user
        if user.role == 'incharge':
            return Lab.objects.filter(pk=user.assigned_lab_id).first() if user.assigned_lab_id else None
        lab_id = _clean_id(self.request.GET.get('lab') or self.request.POST.get('lab') or '')
        return Lab.objects.filter(pk=lab_id).first() if lab_id else Lab.objects.order_by('name').first()

    def _assets(self, lab):
        if lab is None:
            return InventoryItem.objects.none()
        return (InventoryItem.objects.filter(lab=lab).exclude(status__in=InventoryItem.INACTIVE_STATUSES)
                .select_related('assigned_pc').order_by('assigned_pc__pc_id', 'asset_type', 'name', 'pk'))

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        lab = kwargs.get('lab') or self._lab()
        ctx.update(lab=lab, assets=self._assets(lab), today=timezone.localdate(),
                   condition_choices=InventoryItem.CONDITION, row_errors=kwargs.get('row_errors', {}),
                   all_labs=scope_to_incharge_lab(Lab.objects.order_by('name'), self.request.user, 'pk'),
                   posted=kwargs.get('posted', {}), inventory_tab='status')
        return ctx

    def post(self, request, *args, **kwargs):
        from datetime import date
        from django.core.exceptions import ValidationError
        from labs.asset_workflows import record_inspection
        lab = self._lab()
        try:
            inspected_on = date.fromisoformat(request.POST.get('inspected_on', ''))
        except ValueError:
            inspected_on = timezone.localdate()
        done, missing, row_errors = 0, 0, {}
        for asset in self._assets(lab):
            located = request.POST.get(f'located_{asset.pk}', '')
            if located not in ('yes', 'no'):
                continue
            try:
                inspection, _ = record_inspection(
                    asset, request.user, inspected_on, located == 'yes',
                    request.POST.get(f'condition_{asset.pk}', ''), request.POST.get(f'findings_{asset.pk}', ''))
                done += 1
                missing += 0 if inspection.located else 1
            except ValidationError as exc:
                row_errors[asset.pk] = ' '.join(exc.messages)
        if row_errors:
            messages.error(request, f'{len(row_errors)} row(s) could not be recorded (see below); {done} recorded.')
            return self.render_to_response(self.get_context_data(lab=lab, row_errors=row_errors, posted=request.POST))
        if done:
            note = f'; {missing} marked Missing with a discrepancy report' if missing else ''
            messages.success(request, f'{done} inspection(s) recorded{note}.')
        else:
            messages.info(request, 'Nothing was marked, so nothing was recorded.')
        url = reverse('inventory_checklist') + (f'?lab={lab.pk}' if lab and request.user.role == 'admin' else '')
        return redirect(url)
