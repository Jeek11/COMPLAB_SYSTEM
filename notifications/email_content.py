"""Wording and layout data for every CompuLab email, in one place.

Each builder returns a plain dict that emails/_base.html and _base.txt render
in the same order for every email:

    title band (title + subtitle) -> "Hello {first name}," -> message
    -> info card (if details) -> code box (code emails) -> button
    (verify / reset only) -> note -> footer

Builders never touch the database (callers pass anything that needs a query),
so `manage.py preview_emails` can render them with unsaved sample objects.
Rows with no value are dropped, so an email never shows "None" or an empty
label. No email links to the site except the verify-email and
reset-password buttons.
"""
import re

from django.conf import settings
from django.template.loader import render_to_string
from django.utils import formats, timezone

BRAND = 'CompuLab'
SUBJECT_SUFFIX = f' · {BRAND}'


# ------------------------------------------------------------------ helpers
def branded_subject(subject):
    """'<Subject> · CompuLab' (once), on a single line."""
    subject = ' '.join(str(subject or '').split())
    if subject.endswith(SUBJECT_SUFFIX.strip()):
        return subject
    return f'{subject}{SUBJECT_SUFFIX}'


def unbranded(subject):
    subject = str(subject or '')
    return subject[:-len(SUBJECT_SUFFIX)] if subject.endswith(SUBJECT_SUFFIX) else subject


def fmt_date(value):
    return formats.date_format(value, 'M j, Y') if value else ''


def fmt_time(value):
    return formats.time_format(value, 'g:i A') if value else ''


def fmt_span(start, end):
    if start and end:
        return f'{fmt_time(start)} – {fmt_time(end)}'
    return fmt_time(start or end)


def fmt_moment(value=None):
    """'Nov 14, 2026, 9:05 AM' in local time (now when not given)."""
    value = timezone.localtime(value) if value else timezone.localtime()
    return f'{fmt_date(value)}, {fmt_time(value)}'


def person(user):
    if not user:
        return ''
    name = (getattr(user, 'display_name', '') or '').strip()
    return name or (getattr(user, 'email', '') or '')


def card(title=None, *pairs, text=None):
    """Info card: optional title, (label, value) rows and/or a text block.
    Empty values are dropped; returns None when nothing is left to show."""
    rows = [(label, str(value)) for label, value in pairs if value not in (None, '') and str(value).strip()]
    text = (text or '').strip()
    if not rows and not text:
        return None
    return {'title': title or '', 'rows': rows, 'text': text}


def email(subject, title, subtitle, message, info=None, code='', note='', button=None):
    return {
        'subject': subject, 'title': title, 'subtitle': subtitle, 'message': message,
        'card': info, 'code': code or '', 'note': note or '', 'button': button,
    }


def link_expiry_days():
    """Verify / reset links use Django's token generator: PASSWORD_RESET_TIMEOUT."""
    seconds = getattr(settings, 'PASSWORD_RESET_TIMEOUT', 259200)
    return max(1, round(seconds / 86400))


def clean_text(text):
    """Tidy a rendered plain-text email: no trailing spaces, at most one blank line."""
    lines = [line.rstrip() for line in str(text).replace('\r\n', '\n').split('\n')]
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip() + '\n'


def render_email(context, recipient=None, html_template='emails/notification.html',
                 text_template='emails/notification.txt'):
    """(html, text) for one recipient: the builder dict plus their first name."""
    data = dict(context)
    data['greeting_name'] = (getattr(recipient, 'first_name', '') or '').strip() if recipient else ''
    return render_to_string(html_template, data), clean_text(render_to_string(text_template, data))


# ------------------------------------------------------------------ issues
def _issue_pc(issue):
    return issue.pc.pc_id if getattr(issue, 'pc', None) else ''


def issue_reported(issue):
    return email(
        f'New issue report: {issue.title}', f'New issue report: {issue.title}', 'Issue report',
        f'A new issue was reported in {issue.lab.name} and needs review.',
        card(f'Issue #{issue.pk}',
             ('Lab', issue.lab.name), ('PC', _issue_pc(issue)), ('Type', issue.get_issue_type_display()),
             ('Priority', issue.get_priority_display()), ('Reported by', person(issue.reported_by))),
        note='Sign in to CompuLab to assign or update it.',
    )


def issue_pending(issue):
    return email(
        f'Report pending confirmation: {issue.title}', f'Report pending confirmation: {issue.title}', 'Issue report',
        f'A new report in {issue.lab.name} is waiting for you to confirm or reject it.',
        card(f'Issue #{issue.pk}',
             ('Lab', issue.lab.name), ('PC', _issue_pc(issue)), ('Type', issue.get_issue_type_display()),
             ('Priority', issue.get_priority_display()), ('Reported by', person(issue.reported_by))),
        note='Sign in to CompuLab and open Reported Issues to review it.',
    )


def issue_confirmed(issue):
    return email(
        f'Your report was confirmed: {issue.title}', 'Report confirmed', 'Issue report',
        'Your issue report was confirmed and will be handled by the lab staff.',
        card(None, ('Lab', issue.lab.name), ('PC', _issue_pc(issue)), ('Priority', issue.get_priority_display())),
        note='You can follow it in My issue reports.',
    )


def issue_rejected(issue):
    return email(
        f'Your report was rejected: {issue.title}', 'Report rejected', 'Issue report',
        'Your issue report was reviewed and rejected.',
        card(None, ('Lab', issue.lab.name), ('PC', _issue_pc(issue)),
             ('Reason', (issue.rejection_reason or '').strip()[:300])),
        note='If the problem is still there, you can submit a new report with more details.',
    )


def issue_assigned_to_technician(issue):
    return email(
        f'Issue assigned to you: {issue.title}', 'Issue assigned to you', 'Issue assignment',
        "You've been assigned to handle this issue.",
        card(f'Issue #{issue.pk} · {issue.title}',
             ('Lab', issue.lab.name), ('PC', _issue_pc(issue)), ('Priority', issue.get_priority_display()),
             ('Reported by', person(issue.reported_by))),
        note='Update the status as you work on it.',
    )


def issue_assigned_to_reporter(issue, technician_name):
    return email(
        f'Your issue report was assigned: {issue.title}', 'Your report was assigned', 'Issue update',
        f'Your report is now assigned to {technician_name}.',
        card(None, ('Lab', issue.lab.name), ('PC', _issue_pc(issue)), ('Assigned to', technician_name)),
        note="You'll get another email when it's resolved.",
    )


def issue_status_changed(issue):
    status = issue.get_status_display()
    return email(
        f'Issue status updated: {issue.title}', 'Issue status updated', 'Issue update',
        f'Your issue report is now {status.lower()}.',
        card(None, ('Lab', issue.lab.name), ('PC', _issue_pc(issue)), ('Status', status)),
        note='Sign in to CompuLab to see the details.',
    )


def issue_resolved(issue):
    return email(
        f'Issue resolved: {issue.title}', 'Issue resolved', 'Issue resolved',
        'Your issue report has been resolved. Thanks for reporting it.',
        card(None, ('Lab', issue.lab.name), ('PC', _issue_pc(issue)),
             ('Resolution', (issue.resolution_notes or '').strip()[:300])),
        note='If the problem comes back, submit a new report.',
    )


def issue_resolved_for_staff(issue, resolver_name):
    """To the lab's In-Charge(s) + Admins when an assigned instructor resolves it."""
    return email(
        f'Issue resolved: {issue.title}', 'Issue resolved', 'Issue resolved',
        f'{resolver_name} resolved this issue in {issue.lab.name}.',
        card(f'Issue #{issue.pk}', ('Lab', issue.lab.name), ('PC', _issue_pc(issue)),
             ('Resolved by', resolver_name), ('Resolution', (issue.resolution_notes or '').strip()[:300])),
        note='Sign in to CompuLab to see the details.',
    )


# ------------------------------------------------------------------ reservations
def _pcs_or_students(req):
    shared = getattr(req, 'requester_type', '') in ('walk_in', 'override')
    return (('PCs', req.pcs_requested if shared and req.pcs_requested else ''),
            ('Students', req.student_count if req.student_count else ''))


def reservation_submitted(req):
    requester = req.requester_name or person(getattr(req, 'instructor', None)) or 'A requester'
    return email(
        'New reservation request', 'New reservation request', 'Reservation request',
        f'{requester} requested {req.lab.name} and is waiting for approval.',
        card(req.subject, ('Lab', req.lab.name), ('Date', fmt_date(req.date)),
             ('Time', fmt_span(req.start_time, req.end_time)), *_pcs_or_students(req)),
        note='Sign in to CompuLab to approve or decline it.',
    )


def reservation_approved(req, code, assigned_pcs='', allocation_note=''):
    return email(
        'Lab request approved', 'Lab request approved', 'Your reservation code is ready',
        'Your lab reservation is confirmed.',
        card(req.subject, ('Lab', req.lab.name), ('Date', fmt_date(req.date)),
             ('Time', fmt_span(req.start_time, req.end_time)), ('PCs', assigned_pcs),
             ('Allocation', allocation_note)),
        code=code,
        note="Use this code to check in at the lab PC. Don't share it.",
    )


def reservation_declined(req, reason=''):
    return email(
        'Lab request declined', 'Lab request declined', 'Reservation request',
        f"Your request for {req.subject} on {fmt_date(req.date)} wasn't approved.",
        card(None, ('Lab', req.lab.name), ('Date', fmt_date(req.date)),
             ('Time', fmt_span(req.start_time, req.end_time)), ('Reason', reason)),
        note='You can submit a new request for another time.',
    )


def walkin_override_approved(req, code, pcs='', allocation_note=''):
    label = 'Walk-in' if req.requester_type == 'walk_in' else 'Override'
    requester = req.requester_name or 'A requester'
    return email(
        f'{label} access approved', f'{label} access approved', 'Lab access',
        f'{requester} was given access to {req.lab.name}.',
        card(None, ('Lab', req.lab.name), ('Date', fmt_date(req.date)),
             ('Time', fmt_span(req.start_time, req.end_time)), ('PCs', pcs or req.pcs_requested or ''),
             ('Code', code), ('Allocation', allocation_note)),
    )


def roster_class_code(session, code):
    return email(
        'Class starts soon: your reservation code', 'Class starts soon', 'Class roster session',
        f'{session.subject} starts at {fmt_time(session.start_time)} today.',
        card(None, ('Lab', session.lab.name), ('Date', fmt_date(session.date)),
             ('Time', fmt_span(session.start_time, session.end_time))),
        code=code,
        note='Share this code only with your class.',
    )


def session_reminder(session):
    return email(
        'Lab session starting soon', 'Lab session starting soon', 'Session reminder',
        f'{session.subject} in {session.lab.name} starts at {fmt_time(session.start_time)} today.',
        card(None, ('Lab', session.lab.name), ('Time', fmt_span(session.start_time, session.end_time)),
             ('Instructor', person(session.instructor))),
    )


def reservation_conflict(lab, description, date=None, start_time=None, end_time=None):
    return email(
        f'Reservation conflict in {lab.name}', 'Reservation conflict', 'Schedule conflict',
        "A booking couldn't be confirmed because the time slot is already taken.",
        card(None, ('Lab', lab.name), ('Date', fmt_date(date)), ('Time', fmt_span(start_time, end_time)),
             ('Reason', description)),
        note='The requester has been notified.',
    )


# ------------------------------------------------------------------ rosters
def _roster_period(roster):
    start, end = roster.schedule_valid_from, roster.schedule_valid_until
    if start and end:
        return f'{fmt_date(start)} – {fmt_date(end)}'
    return fmt_date(start or end)


def roster_submitted(roster, student_count=None):
    instructor = person(roster.instructor) or 'An instructor'
    return email(
        'Class roster pending approval', 'Class roster pending approval', 'Class roster',
        f'{instructor} submitted "{roster.name}" for approval.',
        card(None, ('Lab', roster.lab.name if roster.lab else ''), ('Schedule', roster.schedule),
             ('Students', student_count if student_count is not None else '')),
        note='Sign in to CompuLab to review it.',
    )


def roster_approved(roster):
    return email(
        'Class roster approved', 'Class roster approved', 'Class roster',
        f'"{roster.name}" is approved. Its sessions are now on the official schedule.',
        card(None, ('Lab', roster.lab.name if roster.lab else ''), ('Schedule', roster.schedule),
             ('Period', _roster_period(roster))),
        note="You'll get each session's code 1 hour before class.",
    )


def roster_rejected(roster):
    return email(
        'Class roster needs changes', 'Class roster needs changes', 'Class roster',
        f'"{roster.name}" wasn\'t approved.',
        card('Reason', text=roster.rejection_reason),
        note='Edit the roster and submit it again.',
    )


def roster_reassigned_message(roster, new_instructor):
    """In-app + email message for the PREVIOUS instructor."""
    new_name = person(new_instructor)
    if not new_name:
        return f'Your class roster "{roster.name}" is no longer assigned to you.'
    return f'Your class roster "{roster.name}" is now assigned to {new_name}.'


def roster_assigned_message(roster):
    """In-app + email message for the NEW instructor."""
    where = ', '.join(p for p in (roster.lab.name if roster.lab else '', roster.schedule or '') if p)
    return f'You are now the instructor for "{roster.name}"' + (f' ({where}).' if where else '.')


def roster_reassigned(roster, new_instructor):
    """To the previous instructor."""
    return email(
        'Class roster reassigned', 'Class roster reassigned', 'Class roster',
        roster_reassigned_message(roster, new_instructor),
        card(None, ('Roster', roster.name), ('Lab', roster.lab.name if roster.lab else ''),
             ('Schedule', roster.schedule), ('New instructor', person(new_instructor))),
        note='Contact your Lab In-Charge if this is a mistake.',
    )


def roster_assigned_to_you(roster, student_count=None):
    """To the new instructor."""
    return email(
        'Class roster assigned to you', 'Class roster assigned to you', 'Class roster',
        roster_assigned_message(roster),
        card(None, ('Roster', roster.name), ('Lab', roster.lab.name if roster.lab else ''),
             ('Schedule', roster.schedule), ('Students', student_count if student_count is not None else '')),
        note="You'll get each session's code 1 hour before class.",
    )


def student_added_to_roster(roster):
    subject = roster.subject or roster.name
    instructor = person(roster.instructor)
    message = f"You're now enrolled in {subject}" + (f' with {instructor}.' if instructor else '.')
    return email(
        f"You've been added to {roster.name}", "You've been added to a class", 'Class roster',
        message,
        card(None, ('Lab', roster.lab.name if roster.lab else ''), ('Schedule', roster.schedule)),
        note='Your instructor will share the reservation code before each class.',
    )


# ------------------------------------------------------------------ PCs / maintenance
def pc_offline(pc, when=None):
    return email(
        f'{pc.pc_id} is offline', f'{pc.pc_id} is offline', 'PC status',
        f'{pc.pc_id} in {pc.lab.name} stopped responding on the network.',
        card(None, ('Lab', pc.lab.name), ('Status', 'Offline'), ('Time', fmt_moment(when))),
        note='It may only be powered off. Check it before reporting damage.',
    )


def pc_online(pc, when=None):
    return email(
        f'{pc.pc_id} is back online', f'{pc.pc_id} is back online', 'PC status',
        f'{pc.pc_id} in {pc.lab.name} is responding again.',
        card(None, ('Lab', pc.lab.name), ('Time', fmt_moment(when))),
        note='No action needed.',
    )


def pc_maintenance(pc, reason=''):
    return email(
        f'{pc.pc_id} needs maintenance', f'{pc.pc_id} needs maintenance', 'Maintenance',
        f'{pc.pc_id} in {pc.lab.name} was flagged for maintenance.',
        card(None, ('Lab', pc.lab.name), ('Reason', reason)),
    )


def maintenance_scheduled(log):
    name, lab = log.subject_name, log.lab
    return email(
        f'Maintenance scheduled: {name}', 'Maintenance scheduled', 'Maintenance',
        'A maintenance task was scheduled.',
        card(name, ('Lab', lab.name if lab else '—'), ('Date', fmt_date(log.maintenance_date)),
             ('Technician', person(log.assigned_technician))),
    )


def maintenance_completed(log):
    name, lab = log.subject_name, log.lab
    done = timezone.localtime(log.completed_at).date() if log.completed_at else log.maintenance_date
    return email(
        f'Maintenance completed: {name}', 'Maintenance completed', 'Maintenance',
        f'Maintenance for {name} is complete.',
        card(None, ('Lab', lab.name if lab else '—'), ('Date', fmt_date(done))),
    )


def equipment_issue(issue):
    item = issue.equipment
    return email(
        f'Equipment issue: {item.name}', 'Equipment issue', 'Equipment',
        f'{item.name} in {item.lab.name} was reported faulty.',
        card(None, ('Lab', item.lab.name), ('Description', (issue.description or '').strip()[:300])),
    )


def equipment_repaired(issue):
    item = issue.equipment
    return email(
        f'Equipment repaired: {item.name}', 'Equipment repaired', 'Equipment',
        f'{item.name} in {item.lab.name} has been repaired.',
        card(None, ('Lab', item.lab.name)),
    )


# ------------------------------------------------------------------ account / security
def verify_email(verify_url):
    days = link_expiry_days()
    return email(
        'Verify your email', 'Verify your email', 'One step to activate your account',
        'Confirm this email address to finish setting up your account.',
        button={'label': 'Verify email', 'url': verify_url},
        note=f"This link expires in {days} day{'s' if days != 1 else ''}. "
             "If you didn't expect this email, ignore it.",
    )


def password_reset():
    """The reset link itself is built by the template from Django's uid/token."""
    return email(
        'Reset your password', 'Reset your password', 'Account recovery',
        'We received a request to reset your password.',
        note="If you didn't request this, ignore this email. Your password won't change.",
    )


def password_changed(when=None):
    when = timezone.localtime(when) if when else timezone.localtime()
    return email(
        'Your password was changed', 'Your password was changed', 'Security confirmation',
        'Your CompuLab password was changed.',
        card(None, ('Date', fmt_date(when)), ('Time', fmt_time(when))),
        note="Wasn't you? Reset your password right away and tell your administrator.",
    )


def failed_login(identifier, attempt_count, when=None):
    return email(
        'Multiple failed sign-in attempts', 'Multiple failed sign-in attempts', 'Security alert',
        f'{attempt_count} failed sign-in attempts were detected for "{identifier}".',
        card(None, ('Account', identifier), ('Attempts', attempt_count), ('Time', fmt_moment(when))),
        note="If this wasn't expected, check the account and consider resetting its password.",
    )


def student_welcome(student):
    return email(
        'Welcome to CompuLab', 'Welcome to CompuLab', 'Your lab account is ready',
        'You can now use the lab PCs with your student ID and a reservation code.',
        card(None, ('Student ID', getattr(student, 'id_number', '')),
             # "BSIS — 1st Year": the model's stand-in for the old Course & Year field
             ('Course', getattr(student, 'program_year_display', '')
              or getattr(student, 'department_display', '') or '')),
        note='Ask your instructor for the code before each class.',
    )


def announcement(title, message):
    """Manual broadcast / any free-form notice: its own title and text, no card."""
    return email(title, title, 'Announcement', message)
