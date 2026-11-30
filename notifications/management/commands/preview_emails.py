"""Render every CompuLab email type to HTML/text files for a visual check.

    python manage.py preview_emails
    python manage.py preview_emails --out C:\\some\\folder

Writes <type>.html, <type>.txt and index.html to %TEMP%\\compulab_email_preview
(outside the project). Uses the real templates and notifications.email_content
builders with unsaved sample objects: nothing is saved, queued or sent. The
inline logo (cid:compulab-dtc-logo) is swapped for a copy of the PNG so the
files open in a browser.
"""
import os
import shutil
import tempfile
from datetime import date, datetime, time, timedelta
from html import escape
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.template.loader import render_to_string
from django.utils import timezone

from notifications import email_content as ec
from notifications.email_assets import LOGO_CID


def sample_emails():
    """[(slug, context, html_template, text_template, recipient, extra_context)] with fake data."""
    from accounts.models import User
    from issues.models import Issue
    from labs.models import EquipmentIssue, InventoryItem, Lab, MaintenanceLog, PC
    from scheduling.models import ClassRoster, Session, SessionRequest

    today = timezone.localdate()
    lab = Lab(name='Computer Laboratory 1', opening_time=time(7), closing_time=time(21))
    admin = User(first_name='Ramon', last_name='Dela Peña', email='ramon.delapena@example.com', role='admin')
    incharge = User(first_name='Grace', last_name='Villanueva', email='grace.v@example.com', role='incharge')
    instructor = User(first_name='Maria', last_name='Santos', email='maria.santos@example.com', role='instructor')
    student = User(first_name='Jose', last_name='Rizal', email='jose.rizal@example.com', role='student',
                   id_number='2023-00142', department='BSIS', year_level=3)
    pc = PC(lab=lab, pc_id='PC-07', status='offline')
    issue = Issue(pk=30, lab=lab, pc=pc, reported_by=instructor, assigned_technician=incharge,
                  title='Monitor flickers and goes black', issue_type='hardware', priority='high',
                  status='in_progress', resolution_notes='Replaced the loose VGA cable.')
    req = SessionRequest(pk=118, lab=lab, instructor=instructor, requester_type='instructor',
                         requester_name='Maria Santos', subject='Web Development (BSIS 3A)',
                         date=today + timedelta(days=3), start_time=time(13), end_time=time(15),
                         student_count=32)
    walkin = SessionRequest(pk=119, lab=lab, requester_type='walk_in', requester_name='Ana Cruz',
                            subject='Capstone research', date=today + timedelta(days=1),
                            start_time=time(9), end_time=time(11), pcs_requested=3)
    roster = ClassRoster(pk=12, name='BSIS 3A — Web Development', subject='Web Development', lab=lab,
                         instructor=instructor, schedule='Mon/Wed/Fri 1:00–3:00 PM',
                         schedule_valid_from=date(today.year, 8, 12), schedule_valid_until=date(today.year, 12, 13),
                         rejection_reason='The Friday time slot overlaps another class. Move it to Thursday.')
    session = Session(lab=lab, instructor=instructor, roster=roster, subject='Web Development',
                      date=today, start_time=time(13), end_time=time(15))
    item = InventoryItem(name='Epson projector EB-X51', category='Projector', quantity=1,
                         condition='damaged', lab=lab)
    log = MaintenanceLog(equipment=item, maintenance_date=today + timedelta(days=2),
                         assigned_technician=incharge,
                         completed_at=timezone.make_aware(datetime.combine(today, time(10, 30))))
    equipment_issue = EquipmentIssue(equipment=item, description='Lamp does not turn on; power light blinks orange.')

    notification = ('emails/notification.html', 'emails/notification.txt')
    code_tpl = ('emails/reservation_code.html', 'emails/reservation_code.txt')
    return [
        ('01_issue_reported', ec.issue_reported(issue), *notification, admin, {}),
        ('02_issue_assigned_technician', ec.issue_assigned_to_technician(issue), *notification, incharge, {}),
        ('03_issue_assigned_reporter', ec.issue_assigned_to_reporter(issue, incharge.display_name), *notification, instructor, {}),
        ('04_issue_status_changed', ec.issue_status_changed(issue), *notification, instructor, {}),
        ('05_issue_resolved', ec.issue_resolved(issue), *notification, instructor, {}),
        ('06_reservation_submitted', ec.reservation_submitted(req), *notification, incharge, {}),
        ('07_reservation_approved_code', ec.reservation_approved(req, 'K7Q4M2', 'PC-01, PC-02, PC-03'), *code_tpl, instructor, {}),
        ('08_reservation_declined', ec.reservation_declined(req, 'The lab is closed for maintenance that day.'), *notification, instructor, {}),
        ('09_walkin_access_approved', ec.walkin_override_approved(walkin, 'W3N8P1', 'PC-11, PC-12, PC-13'), *notification, incharge, {}),
        ('10_roster_class_code', ec.roster_class_code(session, 'R5T2X9'), *code_tpl, instructor, {}),
        ('11_session_reminder', ec.session_reminder(session), *notification, incharge, {}),
        ('12_reservation_conflict', ec.reservation_conflict(
            lab, 'A new request for "Database Systems" overlaps an approved class.',
            req.date, time(14), time(16)), *notification, incharge, {}),
        ('13_roster_submitted', ec.roster_submitted(roster, 32), *notification, incharge, {}),
        ('14_roster_approved', ec.roster_approved(roster), *notification, instructor, {}),
        ('15_roster_rejected', ec.roster_rejected(roster), *notification, instructor, {}),
        ('16_pc_offline', ec.pc_offline(pc), *notification, incharge, {}),
        ('17_pc_online', ec.pc_online(pc), *notification, incharge, {}),
        ('18_pc_maintenance', ec.pc_maintenance(pc, 'Under Maintenance'), *notification, incharge, {}),
        ('19_maintenance_scheduled', ec.maintenance_scheduled(log), *notification, admin, {}),
        ('20_maintenance_completed', ec.maintenance_completed(log), *notification, admin, {}),
        ('21_equipment_issue', ec.equipment_issue(equipment_issue), *notification, incharge, {}),
        ('22_equipment_repaired', ec.equipment_repaired(equipment_issue), *notification, incharge, {}),
        ('23_verify_email', ec.verify_email('http://192.168.1.20:8000/accounts/verify/MTI/c4f-1a2b3c4d5e6f/'),
         'emails/verify_email.html', 'emails/verify_email.txt', instructor, {}),
        ('24_reset_password', ec.password_reset(), 'registration/password_reset_email.html',
         'registration/password_reset_email.txt', instructor,
         {'user': instructor, 'protocol': 'http', 'domain': '192.168.1.20:8000', 'uid': 'MTI', 'token': 'c4f-1a2b3c4d5e6f'}),
        ('25_password_changed', ec.password_changed(), 'emails/password_changed.html', 'emails/password_changed.txt', instructor, {}),
        ('26_failed_sign_in', ec.failed_login('maria.santos@example.com', 5), *notification, admin, {}),
        ('27_student_welcome', ec.student_welcome(student), 'emails/student_welcome.html', 'emails/student_welcome.txt', student, {}),
        ('28_student_added_to_roster', ec.student_added_to_roster(roster), *notification, student, {}),
        ('29_announcement', ec.announcement(
            'Lab closed on Friday', 'Computer Laboratory 1 will be closed on Friday for network rewiring.\n'
            'Classes will move to Laboratory 2.'), *notification, None, {}),
    ]


def render_sample(context, html_template, text_template, recipient, extra):
    """(subject, html, text) exactly as a real send would build them."""
    if extra:  # password reset: rendered by Django's form with its own context
        data = {**context, **extra}
        return (ec.branded_subject(render_to_string('registration/password_reset_subject.txt', data).strip()),
                render_to_string(html_template, data), ec.clean_text(render_to_string(text_template, data)))
    html, text = ec.render_email(context, recipient, html_template, text_template)
    return ec.branded_subject(context['subject']), html, text


class Command(BaseCommand):
    help = 'Render every email type to HTML/text files for preview. Never sends or queues anything.'

    def add_arguments(self, parser):
        parser.add_argument('--out', default=os.path.join(tempfile.gettempdir(), 'compulab_email_preview'),
                            help='Output folder (default: %%TEMP%%\\compulab_email_preview).')

    def handle(self, *args, **opts):
        out = Path(opts['out'])
        out.mkdir(parents=True, exist_ok=True)
        logo = Path(settings.BASE_DIR) / 'static' / 'img' / 'compulab-email-logo.png'
        if logo.is_file():
            shutil.copyfile(logo, out / logo.name)
        links = []
        for slug, context, html_tpl, text_tpl, recipient, extra in sample_emails():
            subject, html, text = render_sample(context, html_tpl, text_tpl, recipient, extra)
            html = html.replace(f'cid:{LOGO_CID}', logo.name)  # preview only: show the inline logo
            (out / f'{slug}.html').write_text(html, encoding='utf-8')
            (out / f'{slug}.txt').write_text(f'Subject: {subject}\n\n{text}', encoding='utf-8')
            links.append(f'<li><a href="{slug}.html">{escape(slug)}</a> — {escape(subject)} '
                         f'(<a href="{slug}.txt">text</a>)</li>')
        (out / 'index.html').write_text(
            '<!doctype html><meta charset="utf-8"><title>CompuLab email preview</title>'
            '<h1 style="font-family:Arial">CompuLab email preview</h1><ol style="font-family:Arial;line-height:1.8">'
            + ''.join(links) + '</ol>', encoding='utf-8')
        self.stdout.write(f'Rendered {len(links)} email types to {out} (nothing was sent or queued).')
