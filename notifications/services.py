"""
Central place that creates AUTO-GENERATED notifications for every system
event listed in the Notifications & Alerts spec (new/approved/rejected
reservations, session reminders, PC online/offline, maintenance, walk-in/
override approvals, failed logins, reservation conflicts).

Views/signals should call the small `notify_*` functions below instead of
calling Notification.objects.create() directly, so that:
  1. every auto notification respects the Admin's Alert Settings toggles
  2. every auto notification lands on the right people (Admins always get
     critical/system-wide events; a Lab In-Charge only gets events for
     their OWN assigned lab; an Instructor only gets events tied to their
     own reservations/sessions)
"""
from django.contrib.auth import get_user_model
from notifications.models import Notification, AlertSettings
from notifications.email_queue import queue_email
from notifications import email_content
import hashlib
import logging
import threading
from django.urls import reverse

User = get_user_model()
logger = logging.getLogger(__name__)

# Which AlertSettings toggle gates each auto notification_type.
SETTING_FIELD_BY_TYPE = {
    'reservation_submitted': 'reservation_notifications',
    'reservation_approved': 'reservation_notifications',
    'reservation_declined': 'reservation_notifications',
    'reservation_conflict': 'reservation_notifications',
    'walkin_override_approved': 'reservation_notifications',
    'roster_session_scheduled': 'reservation_notifications',
    'roster_submitted': 'reservation_notifications',
    'roster_approved': 'reservation_notifications',
    'roster_rejected': 'reservation_notifications',
    'roster_reassigned': 'reservation_notifications',
    'roster_student_added': 'reservation_notifications',
    'session_reminder': 'session_reminders',
    'pc_offline': 'pc_status_alerts',
    'pc_online': 'pc_status_alerts',
    'pc_maintenance': 'maintenance_alerts',
    'maintenance_submitted': 'maintenance_alerts',
    'maintenance_completed': 'maintenance_alerts',
    'login_security_alert': 'login_security_alerts',
}


def _event_enabled(notification_type):
    field = SETTING_FIELD_BY_TYPE.get(notification_type)
    if not field:
        return True  # manual/composed types are never gated
    return getattr(AlertSettings.get_solo(), field)


def admins():
    return User.objects.filter(is_active=True, role='admin')


def incharge_for_lab(lab):
    if lab is None:
        return User.objects.none()
    return User.objects.filter(is_active=True, role='incharge', assigned_lab=lab)


def _send_emails_in_background(jobs):
    """Save plain emails to the outbox (a quick local DB insert).

    queue_email() no longer talks to Gmail inside the request: it stores the
    email and a background kick / the email worker delivers it, retrying until
    the Internet is back. Kept under this name for existing callers.
    """
    for kwargs in jobs:
        try:
            queue_email(**kwargs)
        except Exception:
            logger.exception('Could not queue email for %r', kwargs.get('subject'))


def notify(users, title, message, notification_type, lab=None, send_plain_email=True,
           background_email=False, event_key=None, target_url='', email_context=None):
    """Create one notification per recipient.

    event_key: stable identity of a one-time event (e.g.
    "reservation_approved:<request pk>"). With it, the database's
    (user, event_key) unique constraint guarantees each recipient gets that
    event once, even if this is called again by a retry, a replayed cloud
    verdict, or a second worker racing the first. A recipient who already
    has it is skipped entirely (no second row, email or sync record).

    target_url: site-relative page the notification opens when clicked.
    It must suit EVERY recipient's role; use _notify_per_url() when the
    recipients need different pages. In-app only: emails never link to it.

    email_context: the structured email for this event, from
    notifications.email_content (subject, title, subtitle, card, note...).
    Each recipient's email is rendered from it with their first name; the
    in-app title/message above stay as they are. Without it the email falls
    back to the generic layout with the in-app title and message.
    """
    if not _event_enabled(notification_type):
        return []
    seen = set()
    created = []
    pending_emails = []
    for user in users:
        if user is None or user.pk in seen:
            continue
        seen.add(user.pk)
        fields = dict(
            title=title, message=message,
            notification_type=notification_type, lab=lab, is_system_alert=True,
            target_url=target_url or '',
        )
        if event_key:
            # get_or_create() inserts inside a savepoint and, if a concurrent
            # insert wins the unique constraint, re-reads instead of failing.
            notification, is_new = Notification.objects.get_or_create(
                user=user, event_key=event_key, defaults=fields,
            )
            if not is_new:
                continue
        else:
            notification = Notification.objects.create(user=user, **fields)
        created.append(notification)

        from cloud_sync.models import enqueue
        enqueue('notification', notification.id, {
            'user_id': notification.user_id,
            'title': notification.title,
            'message': notification.message,
            'notification_type': notification.notification_type,
            'lab_id': notification.lab_id,
            'created_at': notification.created_at.isoformat(),
        })

        # Queue a plain email, unless this event sends a branded one.
        # No SMTP request is made by the web request.
        if send_plain_email and user.email:
            # Local DB insert only. It is sent right away if online, or
            # retried by the email worker until the Internet returns.
            email_kwargs = dict(
                recipient=user.email, subject=title, text_body=message,
                dedupe_key=f'notification:{notification.pk}',
            )
            if email_context:
                html_body, text_body = email_content.render_email(email_context, user)
                email_kwargs.update(subject=email_context['subject'], text_body=text_body, html_body=html_body)
            if background_email:
                pending_emails.append(email_kwargs)
            else:
                queue_email(**email_kwargs)

    if pending_emails:
        _send_emails_in_background(pending_emails)

    return created



def _send_reservation_code_email(user, dedupe_title, code, context):
    """Queues the branded 'reservation code' email (approval or roster
    upcoming-session reminder), rendered from an email_content builder.
    Separate from notify()'s plain email because instructors get only this
    one (notify() is called with send_plain_email=False for these events).
    Silently no-ops for users without an email on file.

    The dedupe key is unchanged from before (same formula, same title
    strings), so a code email already queued is never sent twice."""
    if not user or not user.email:
        return
    html_body, text_body = email_content.render_email(
        context, user, 'emails/reservation_code.html', 'emails/reservation_code.txt')
    dedupe_key = hashlib.sha256(
        f'code:{dedupe_title}:{code}:{user.email}'.encode('utf-8')
    ).hexdigest()
    queue_email(
        recipient=user.email, subject=context['subject'], text_body=text_body,
        html_body=html_body, dedupe_key=dedupe_key,
    )


def _assigned_pc_labels(code):
    """What the approval email says about PCs. Reservations hold a quantity
    (scheduling.allocation), so no PC numbers exist yet: '' if no session."""
    from scheduling.models import Session
    session = Session.objects.filter(reservation_code=code).first() if code else None
    if session is None:
        return ''
    if session.requester_type in ('walk_in', 'override'):
        reserved = f'{session.pcs_requested} PC{"s" if session.pcs_requested != 1 else ""}'
    else:
        reserved = 'Whole laboratory'
    return f'{reserved} — a working PC is assigned to each person at check-in'


def _is_staff(user):
    return getattr(user, 'role', None) in ('admin', 'incharge')


def _schedule_url(user):
    """The schedule page this user's role can open."""
    if getattr(user, 'role', None) == 'instructor':
        return reverse('inst_schedule')
    return reverse('view_schedule') if _is_staff(user) else ''


def _open_in_list(list_url_name, pk):
    """A list page that opens item `pk` in its modal on load (?open=<pk>),
    exactly as its "View" button does. The detail URL still works as a page."""
    return f'{reverse(list_url_name)}?open={pk}'


def _staff_issue_url(user, issue):
    """Manage issues, with that issue open (Admin / In-Charge only)."""
    return _open_in_list('issues', issue.pk) if _is_staff(user) else ''


def _handler_issue_url(user, issue):
    """Whoever handles the issue: an assigned Instructor opens it from
    My issue reports, staff from Manage issues."""
    if getattr(user, 'role', None) == 'instructor':
        return _open_in_list('my_issues', issue.pk)
    return _staff_issue_url(user, issue)


def _reporter_issue_url(user, issue):
    """An instructor reporter follows their report on "My reports"; a
    staff member who reported it opens Manage issues instead."""
    if getattr(user, 'role', None) == 'instructor':
        return _open_in_list('my_issues', issue.pk)
    return _staff_issue_url(user, issue)


def _notify_per_url(users, url_for, *args, **kwargs):
    """notify() once per distinct target page, so recipients with different
    roles each get a link they can open. Each user lands in one group only."""
    groups, seen = {}, set()
    for user in users:
        if user is None or user.pk in seen:
            continue
        seen.add(user.pk)
        groups.setdefault(url_for(user), []).append(user)
    created = []
    for url, group in groups.items():
        created += notify(group, *args, target_url=url, **kwargs)
    return created


def _lab_recipients(lab, include_admins=True):
    recipients = list(incharge_for_lab(lab))
    if include_admins:
        recipients += list(admins())
    return recipients


# ---------------------------------------------------------------- #
# Reservations
# ---------------------------------------------------------------- #

def notify_reservation_submitted(session_request):
    req = session_request
    notify(
        _lab_recipients(req.lab),
        'New reservation request',
        f'{req.requester_name or "A requester"} submitted a request for {req.subject} '
        f'in {req.lab.name} on {req.date} ({req.start_time.strftime("%H:%M")}–{req.end_time.strftime("%H:%M")}).',
        'reservation_submitted', lab=req.lab, event_key=f'reservation_submitted:{req.pk}',
        target_url=_open_in_list('manage_requests', req.pk),  # staff only
        email_context=email_content.reservation_submitted(req),
    )


def notify_reservation_approved(session_request, code, allocation_note=None):
    req = session_request
    recipients = []
    if req.instructor:
        recipients.append(req.instructor)
    _notify_per_url(
        recipients, _schedule_url,
        'Lab request approved',
        f'Your request for {req.subject} on {req.date} has been approved. Reservation code: {code}. ' + (allocation_note or ''),
        'reservation_approved', lab=req.lab, send_plain_email=False,
        event_key=f'reservation_approved:{req.pk}',
    )
    if _event_enabled('reservation_approved'):
        _send_reservation_code_email(
            req.instructor, 'Lab request approved', code,
            email_content.reservation_approved(req, code, _assigned_pc_labels(code), allocation_note or ''),
        )


def notify_reservation_declined(session_request, reason=''):
    req = session_request
    recipients = []
    if req.instructor:
        recipients.append(req.instructor)
    _notify_per_url(
        recipients, _schedule_url,
        'Lab request declined',
        f'Your request for {req.subject} on {req.date} was declined.',
        'reservation_declined', lab=req.lab, event_key=f'reservation_declined:{req.pk}',
        email_context=email_content.reservation_declined(req, reason),
    )


def notify_walkin_override_approved(session_request, code, allocation_note=None):
    req = session_request
    label = 'Walk-in' if req.requester_type == 'walk_in' else 'Override'
    notify(
        _lab_recipients(req.lab),
        f'{label} request approved',
        f'{label} access for {req.requester_name or "a requester"} in {req.lab.name} on {req.date} '
        f'({req.start_time.strftime("%H:%M")}–{req.end_time.strftime("%H:%M")}) was approved. Code: {code}. '
        f'{allocation_note or ""}',
        'walkin_override_approved', lab=req.lab, event_key=f'walkin_override_approved:{req.pk}',
        target_url=_open_in_list('manage_requests', req.pk),  # staff only
        email_context=email_content.walkin_override_approved(
            req, code, _assigned_pc_labels(code), allocation_note or ''),
    )


def notify_roster_session_scheduled(session, code):
    """Sent 1 hour before a roster-auto-generated Session starts (see
    notifications.reminders.check_roster_code_reminders) — this is how the
    instructor learns the reservation code for that specific date, since
    they never filed an individual request for it. Every enrolled student
    on that roster with a Gmail on file gets the same reservation code
    emailed to them directly too (no in-app Notification for them, since
    Students never log into the dashboard to see one)."""
    recipients = []
    if session.instructor:
        recipients.append(session.instructor)
    _notify_per_url(
        recipients, _schedule_url,
        'Upcoming class session — reservation code',
        f'{session.subject} in {session.lab.name} starts at {session.start_time.strftime("%H:%M")} '
        f'today ({session.date}), from your class roster schedule. Reservation code: {code}',
        'roster_session_scheduled', lab=session.lab, send_plain_email=False,
        event_key=f'roster_session_scheduled:{session.pk}',
    )
    if _event_enabled('roster_session_scheduled'):
        context = email_content.roster_class_code(session, code)
        dedupe_title = 'Upcoming class session — reservation code'  # unchanged dedupe identity
        _send_reservation_code_email(session.instructor, dedupe_title, code, context)
        if session.roster_id:
            roster_students = session.roster.students.exclude(student__isnull=True).select_related('student')
            for roster_student in roster_students:
                student = roster_student.student
                if student and student.email:
                    _send_reservation_code_email(student, dedupe_title, code, context)


def notify_roster_submitted(roster):
    """Sent to the relevant Lab In-Charge (if the roster already names a
    lab) plus all Admins whenever a class roster reaches/re-reaches
    'pending' — i.e. a new roster from an Instructor, or a Rejected one
    that's just been edited and resubmitted."""
    notify(
        _lab_recipients(roster.lab),
        'Class roster pending approval',
        f'{roster.instructor.get_full_name() if roster.instructor else "An instructor"} submitted '
        f'"{roster.name}" for approval.',
        'roster_submitted', lab=roster.lab, target_url=reverse('roster_detail', args=[roster.pk]),
        email_context=email_content.roster_submitted(roster, roster.students.count() if roster.pk else None),
    )


def notify_roster_approved(roster):
    recipients = []
    if roster.instructor:
        recipients.append(roster.instructor)
    notify(
        recipients,
        'Class roster approved',
        f'Your roster "{roster.name}" has been approved. Its schedule has been added to the official calendar.',
        'roster_approved', lab=roster.lab, target_url=reverse('roster_detail', args=[roster.pk]),
        email_context=email_content.roster_approved(roster),
    )


def notify_roster_rejected(roster):
    recipients = []
    if roster.instructor:
        recipients.append(roster.instructor)
    message = f'Your roster "{roster.name}" was rejected.'
    if roster.rejection_reason:
        message += f' Reason: {roster.rejection_reason}'
    message += ' You can edit and resubmit it.'
    notify(
        recipients,
        'Class roster rejected',
        message,
        'roster_rejected', lab=roster.lab, target_url=reverse('roster_detail', args=[roster.pk]),
        email_context=email_content.roster_rejected(roster),
    )


def notify_student_added_to_roster(roster, student):
    """Sent the moment a Student gets added to a Class Roster (from the
    search-and-add box or the bulk Import Students flow) — lets them know
    which class they're now enrolled in, and its lab/schedule, ahead of
    the per-session reservation-code reminder (see
    notify_roster_session_scheduled). No-ops quietly for a student with
    no Gmail on file, same as every other auto notification here."""
    lab_name = roster.lab.name if roster.lab else 'a lab'
    schedule = f' Schedule: {roster.schedule}.' if roster.schedule else ''
    notify(
        [student],
        'Added to a class roster',
        f'You were added to "{roster.name}" in {lab_name}'
        f'{f" by {roster.instructor.get_full_name()}" if roster.instructor else ""}.'
        f'{schedule} Reservation codes for upcoming sessions will be emailed here '
        f'about an hour before each class.',
        'roster_student_added', lab=roster.lab,
        email_context=email_content.student_added_to_roster(roster),
    )


def notify_reservation_conflict(lab, description, date=None, start_time=None, end_time=None):
    notify(
        _lab_recipients(lab),
        'Reservation conflict detected',
        description,
        'reservation_conflict', lab=lab,
        email_context=email_content.reservation_conflict(lab, description, date, start_time, end_time),
    )


def notify_session_starting_soon(session):
    recipients = list(incharge_for_lab(session.lab))
    if session.instructor:
        recipients.append(session.instructor)
    # In-Charge -> staff schedule, instructor -> their own schedule.
    _notify_per_url(
        recipients, _schedule_url,
        'Lab session starting soon',
        f'{session.subject} in {session.lab.name} starts at {session.start_time.strftime("%H:%M")} today.',
        'session_reminder', lab=session.lab, event_key=f'session_reminder:{session.pk}',
        email_context=email_content.session_reminder(session),
    )


# ---------------------------------------------------------------- #
# PCs
# ---------------------------------------------------------------- #

def notify_pc_offline(pc):
    notify(
        _lab_recipients(pc.lab),
        f'{pc.pc_id} is offline',
        f'The computer {pc.pc_id} in {pc.lab.name} has gone offline unexpectedly.',
        'pc_offline', lab=pc.lab, target_url=reverse('pc_status'),
        email_context=email_content.pc_offline(pc),
    )


def notify_pc_online(pc):
    notify(
        _lab_recipients(pc.lab),
        f'{pc.pc_id} is back online',
        f'The computer {pc.pc_id} in {pc.lab.name} is back online.',
        'pc_online', lab=pc.lab, target_url=reverse('pc_status'),
        email_context=email_content.pc_online(pc),
    )


def notify_pc_maintenance(pc, reason=''):
    detail = f' ({reason})' if reason else ''
    notify(
        _lab_recipients(pc.lab),
        f'{pc.pc_id} needs maintenance',
        f'{pc.pc_id} in {pc.lab.name} was flagged for maintenance{detail}.',
        'pc_maintenance', lab=pc.lab, target_url=reverse('pc_status'),
        email_context=email_content.pc_maintenance(pc, reason),
    )


# ---------------------------------------------------------------- #
# Maintenance / equipment
# ---------------------------------------------------------------- #

def notify_maintenance_submitted(log):
    notify(
        _lab_recipients(log.lab),
        'Maintenance request submitted',
        f'A maintenance task for {log.subject_name} was scheduled for {log.maintenance_date}.',
        'maintenance_submitted', lab=log.lab, target_url=reverse('maintenance_logs'),
        event_key=f'maintenance_submitted:{log.pk}',
        email_context=email_content.maintenance_scheduled(log),
    )


def notify_maintenance_completed(log):
    notify(
        _lab_recipients(log.lab),
        'Maintenance completed',
        f'Maintenance for {log.subject_name} was marked as completed.',
        'maintenance_completed', lab=log.lab, target_url=reverse('maintenance_logs'),
        event_key=f'maintenance_completed:{log.pk}',
        email_context=email_content.maintenance_completed(log),
    )


def notify_equipment_issue_reported(issue):
    notify(
        _lab_recipients(issue.equipment.lab),
        'Equipment issue reported',
        f'{issue.equipment.name} in {issue.equipment.lab.name} was reported faulty/needs maintenance: {issue.description[:120]}',
        'pc_maintenance', lab=issue.equipment.lab, target_url=_open_in_list('equipment_issues', issue.pk),
        email_context=email_content.equipment_issue(issue),
    )


def notify_equipment_issue_resolved(issue):
    notify(
        _lab_recipients(issue.equipment.lab),
        'Equipment issue resolved',
        f'{issue.equipment.name} in {issue.equipment.lab.name} has been repaired/resolved.',
        'maintenance_completed', lab=issue.equipment.lab, target_url=_open_in_list('equipment_issues', issue.pk),
        email_context=email_content.equipment_repaired(issue),
    )


# ---------------------------------------------------------------- #
# Issue reports (Instructor -> Lab In-Charge / Admin -> back to Instructor)
# ---------------------------------------------------------------- #

def _issue_location(issue):
    return issue.lab.name + (f' / {issue.pc.pc_id}' if issue.pc_id else '')


def _issue_reporter(issue):
    user = issue.reported_by
    if user is None:
        return 'Unknown'
    return user.get_full_name().strip() or user.email


def notify_issue_reported(issue):
    """Admins + the In-Charge of the issue's lab."""
    # Staff open the management page; a non-staff assignee gets no link
    # (that page would refuse them).
    _notify_per_url(
        _lab_recipients(issue.lab) + ([issue.assigned_technician] if issue.assigned_technician else []),
        lambda user: _handler_issue_url(user, issue),
        f'New issue report: {issue.title}'[:200],
        f'Issue #{issue.pk} \u00b7 {_issue_location(issue)} \u00b7 Reported by {_issue_reporter(issue)}. Review in Manage Issues.',
        'issue_reported', lab=issue.lab, background_email=True,
        event_key=f'issue_reported:{issue.pk}',
        email_context=email_content.issue_reported(issue),
    )


def notify_issue_pending(issue):
    """An Instructor's new report waits for review: the Admins and the
    In-Charge of THAT lab only (never other labs' In-Charges). Once per
    report (event key), so a double submit / refresh adds nothing."""
    _notify_per_url(
        _lab_recipients(issue.lab),
        lambda user: _staff_issue_url(user, issue),
        f'New report pending confirmation: {issue.title}'[:200],
        f'Issue #{issue.pk} · {_issue_location(issue)} · Reported by {_issue_reporter(issue)}. '
        'Confirm or reject it in Reported Issues.',
        'issue_pending', lab=issue.lab, background_email=True,
        event_key=f'issue_pending:{issue.pk}',
        email_context=email_content.issue_pending(issue),
    )


def notify_issue_confirmed(issue, actor=None):
    """The reporter: their report is now an official issue. Once per report."""
    reporter = issue.reported_by
    if reporter is None or reporter == actor:
        return
    notify(
        [reporter],
        f'Your report was confirmed: {issue.title}'[:200],
        f'Issue #{issue.pk} · {_issue_location(issue)} was confirmed and will be handled by the lab staff.',
        'issue_confirmed', lab=issue.lab, background_email=True,
        event_key=f'issue_confirmed:{issue.pk}',
        target_url=_reporter_issue_url(reporter, issue),
        email_context=email_content.issue_confirmed(issue),
    )


def notify_issue_rejected(issue, actor=None):
    """The reporter, with the reason. Once per report."""
    reporter = issue.reported_by
    if reporter is None or reporter == actor:
        return
    reason = (issue.rejection_reason or '').strip()
    notify(
        [reporter],
        f'Your report was rejected: {issue.title}'[:200],
        f'Issue #{issue.pk} · {_issue_location(issue)} was rejected. Reason: {reason[:300]}',
        'issue_rejected', lab=issue.lab, background_email=True,
        event_key=f'issue_rejected:{issue.pk}',
        target_url=_reporter_issue_url(reporter, issue),
        email_context=email_content.issue_rejected(issue),
    )


def notify_issue_assigned(issue, actor=None):
    """Tell the reporter who is handling their report, and the technician."""
    tech = issue.assigned_technician
    tech_name = tech.display_name if tech else 'staff'
    reporter = issue.reported_by
    reporter_is_tech = bool(reporter and tech and reporter.pk == tech.pk)  # notify once, as the assignee
    if reporter and not reporter_is_tech and (actor is None or reporter.pk != actor.pk):
        notify(
            [reporter],
            f'Your issue report was assigned: {issue.title}'[:200],
            f'Issue #{issue.pk} \u00b7 {_issue_location(issue)} is now assigned to {tech_name}.',
            'issue_status_changed', lab=issue.lab, background_email=True,
            target_url=_reporter_issue_url(reporter, issue),
            email_context=email_content.issue_assigned_to_reporter(issue, tech_name),
        )
    if tech and (actor is None or tech.pk != actor.pk):
        notify(
            [tech],
            f'Issue assigned to you: {issue.title}'[:200],
            f'Issue #{issue.pk} \u00b7 {_issue_location(issue)} \u00b7 Reported by {_issue_reporter(issue)}.',
            'issue_status_changed', lab=issue.lab, background_email=True,
            target_url=_handler_issue_url(tech, issue),
            email_context=email_content.issue_assigned_to_technician(issue),
        )


def notify_issue_status_changed(issue, actor=None):
    reporter = issue.reported_by
    if not reporter or (actor is not None and reporter.pk == actor.pk):
        return
    notify(
        [reporter],
        f'Issue status updated: {issue.title}'[:200],
        f'Issue #{issue.pk} \u00b7 {_issue_location(issue)} is now {issue.get_status_display()}.',
        'issue_status_changed', lab=issue.lab, background_email=True,
        target_url=_reporter_issue_url(reporter, issue),
        email_context=email_content.issue_status_changed(issue),
    )


def notify_issue_resolved(issue, actor=None):
    reporter = issue.reported_by
    if not reporter or (actor is not None and reporter.pk == actor.pk):
        return
    note = (issue.resolution_notes or '').strip()
    notify(
        [reporter],
        f'Issue resolved: {issue.title}'[:200],
        f'Issue #{issue.pk} \u00b7 {_issue_location(issue)} was marked resolved.' + (f' Resolution: {note[:200]}' if note else ''),
        'issue_resolved', lab=issue.lab, background_email=True,
        target_url=_reporter_issue_url(reporter, issue),
        email_context=email_content.issue_resolved(issue),
    )


def notify_issue_resolved_to_staff(issue, actor=None):
    """An assigned Instructor resolved the issue: tell the lab's In-Charge(s)
    and the Admins (existing "issue_resolved" type), skipping the actor and the
    reporter (who already gets notify_issue_resolved)."""
    skip = {getattr(actor, 'pk', None), issue.reported_by_id}
    recipients = [u for u in _lab_recipients(issue.lab) if u.pk not in skip]
    note = (issue.resolution_notes or '').strip()
    who = actor.display_name if actor else 'The assignee'
    _notify_per_url(
        recipients, lambda user: _staff_issue_url(user, issue),
        f'Issue resolved: {issue.title}'[:200],
        f'Issue #{issue.pk} · {_issue_location(issue)} was resolved by {who}.'
        + (f' Resolution: {note[:200]}' if note else ''),
        'issue_resolved', lab=issue.lab, background_email=True,
        email_context=email_content.issue_resolved_for_staff(issue, who),
    )


# ---------------------------------------------------------------- #
# Security
# ---------------------------------------------------------------- #

def notify_failed_login(identifier, attempt_count):
    notify(
        admins(),
        'Multiple failed login attempts',
        f'{attempt_count} failed login attempts were detected for account "{identifier}".',
        'login_security_alert', target_url=reverse('log_history'),  # admins only
        email_context=email_content.failed_login(identifier, attempt_count),
    )


def send_password_changed_email(user):
    """Sends the branded 'Password Change Confirmed' email — fired after
    ANY successful password change, however it happened (self-service
    reset via the Forgot Password flow, or an admin resetting it from
    User & Role Management). This is a security notification, not a
    toggleable one, so unlike notify() above it's not gated by
    AlertSettings and always fires as long as the account has an email
    on file (Students never do, so this is a no-op for them). Failures
    are swallowed the same way notify()'s email step is, so a bad SMTP
    config never blocks the password change itself from succeeding."""
    if not user.email:
        return
    context = email_content.password_changed()
    html_body, text_body = email_content.render_email(
        context, user, 'emails/password_changed.html', 'emails/password_changed.txt')
    queue_email(
        recipient=user.email, subject=context['subject'],
        text_body=text_body, html_body=html_body,
    )
