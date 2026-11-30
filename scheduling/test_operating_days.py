"""Reservations and recurring Class Rosters respect each laboratory's
configured operating days (labs.operating_schedule): Instructor and
Admin/In-Charge booking, editing/rescheduling, approval, direct POSTs,
roster validation/approval/generation, cloud proposals, and the calendar /
availability data the forms use."""
import json
import re
import uuid
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from labs.models import PC, Lab
from labs.operating_schedule import CLOSED_DAY_MESSAGE
from scheduling.forms import ClassRosterForm
from scheduling.models import ClassRoster, Session, SessionRequest
from scheduling.views import _slot_error

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
WEEKDAYS = 'mon,tue,wed,thu,fri'


def next_monday(min_days=7):
    d = timezone.localdate() + timedelta(days=min_days)
    return d + timedelta(days=(7 - d.weekday()) % 7)


def messages_text(response):
    return ' '.join(str(m) for m in get_messages(response.wsgi_request))


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class ReservationOperatingDayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.weekday_lab = Lab.objects.create(name='Weekday Lab', opening_time=time(7), closing_time=time(21),
                                             operating_days=WEEKDAYS)
        cls.weekend_lab = Lab.objects.create(name='Weekend Lab', opening_time=time(7), closing_time=time(21),
                                             operating_days=WEEKDAYS + ',sat,sun')
        for lab, n in ((cls.weekday_lab, 1), (cls.weekend_lab, 2)):
            for j in range(3):
                PC.objects.create(lab=lab, pc_id=f'OD{n}-{j}', status='online', ip_address=f'192.0.2.{n * 10 + j}')
        cls.admin = mk(email='rs-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.incharge = mk(email='rs-ic@x.test', password='pw-12345678', role='incharge',
                          assigned_lab=cls.weekday_lab, email_verified=True)
        cls.inst = mk(email='rs-inst@x.test', password='pw-12345678', role='instructor', email_verified=True,
                      first_name='Ina', last_name='Structor', id_number='INS-OD1')
        cls.mon = next_monday()
        cls.sat = cls.mon + timedelta(days=5)
        cls.sun = cls.mon + timedelta(days=6)

    # ------------------------------------------------------------------ helpers
    def instructor_request(self, lab, day, start='09:00', end='10:00', subject='OD class'):
        self.client.force_login(self.inst)
        return self.client.post(reverse('instructor_request_new'), {
            'lab': lab.pk, 'subject': subject, 'date': day.isoformat(), 'start_time': start,
            'end_time': end, 'student_count': 2, 'notes': ''}, **MODAL)

    def staff_request(self, user, lab, day, requester_type='instructor', subject='Staff booking', **extra):
        self.client.force_login(user)
        data = {'requester_type': requester_type, 'requester_id_number': 'INS-OD1',
                'requester_name': 'Ina Structor', 'lab': lab.pk, 'subject': subject,
                'date': day.isoformat(), 'start_time': '13:00', 'end_time': '14:00',
                'student_count': 2, 'pcs_requested': extra.get('pcs_requested', 0), 'notes': ''}
        return self.client.post(reverse('request_new'), data, **MODAL)

    # ------------------------------------------------------------------ instructor
    def test_instructor_saturday_blocked_when_closed(self):
        r = self.instructor_request(self.weekday_lab, self.sat, subject='Sat try')
        self.assertIn(CLOSED_DAY_MESSAGE, r.content.decode())
        self.assertFalse(SessionRequest.objects.filter(subject='Sat try').exists())

    def test_instructor_sunday_blocked_when_closed(self):
        r = self.instructor_request(self.weekday_lab, self.sun, subject='Sun try')
        self.assertIn(CLOSED_DAY_MESSAGE, r.content.decode())
        self.assertFalse(SessionRequest.objects.filter(subject='Sun try').exists())

    def test_instructor_weekday_still_works(self):
        r = self.instructor_request(self.weekday_lab, self.mon, subject='Mon ok')
        self.assertEqual(r.json().get('success'), True)
        self.assertTrue(SessionRequest.objects.filter(subject='Mon ok', status='pending').exists())

    def test_weekend_allowed_when_explicitly_enabled(self):
        for day, subject in ((self.sat, 'Sat ok'), (self.sun, 'Sun ok')):
            r = self.instructor_request(self.weekend_lab, day, subject=subject)
            self.assertEqual(r.json().get('success'), True, subject)
            self.assertTrue(SessionRequest.objects.filter(subject=subject).exists())

    def test_hours_past_dates_still_checked(self):
        r = self.instructor_request(self.weekend_lab, self.sat, start='05:00', end='06:00', subject='Too early')
        self.assertIn('is only open 7:00 AM–9:00 PM', r.content.decode())
        self.assertFalse(SessionRequest.objects.filter(subject='Too early').exists())
        r = self.instructor_request(self.weekend_lab, timezone.localdate() - timedelta(days=7), subject='Past')
        self.assertIn('already passed', r.content.decode())

    def test_different_labs_have_different_schedules(self):
        self.instructor_request(self.weekday_lab, self.sat, subject='Same Saturday A')
        self.instructor_request(self.weekend_lab, self.sat, subject='Same Saturday B')
        self.assertFalse(SessionRequest.objects.filter(subject='Same Saturday A').exists())
        self.assertTrue(SessionRequest.objects.filter(subject='Same Saturday B').exists())

    # ------------------------------------------------------------------ admin / in-charge
    def test_admin_and_incharge_requests_blocked_on_closed_day(self):
        for user in (self.admin, self.incharge):
            r = self.staff_request(user, self.weekday_lab, self.sat, subject=f'Staff {user.role}')
            self.assertIn(CLOSED_DAY_MESSAGE, r.content.decode(), user.role)
            self.assertFalse(SessionRequest.objects.filter(subject=f'Staff {user.role}').exists())

    def test_walk_in_request_blocked_on_closed_day(self):
        r = self.staff_request(self.admin, self.weekday_lab, self.sat, requester_type='walk_in',
                               subject='Walk-in sat', pcs_requested=2)
        self.assertIn(CLOSED_DAY_MESSAGE, r.content.decode())
        self.assertFalse(SessionRequest.objects.filter(subject='Walk-in sat').exists())

    def test_request_edit_cannot_move_to_closed_day(self):
        req = SessionRequest.objects.create(instructor=self.inst, requester_name='Ina Structor',
                                            requester_id_number='INS-OD1', lab=self.weekday_lab,
                                            subject='Movable', date=self.mon, start_time=time(9),
                                            end_time=time(10), student_count=2)
        self.client.force_login(self.admin)
        r = self.client.post(reverse('request_edit', args=[req.pk]), {
            'requester_type': 'instructor', 'requester_id_number': 'INS-OD1', 'requester_name': 'Ina Structor',
            'lab': self.weekday_lab.pk, 'subject': 'Movable', 'date': self.sat.isoformat(),
            'start_time': '09:00', 'end_time': '10:00', 'student_count': 2, 'pcs_requested': 0, 'notes': ''},
            **MODAL)
        self.assertIn(CLOSED_DAY_MESSAGE, r.content.decode())
        req.refresh_from_db()
        self.assertEqual(req.date, self.mon)

    def test_session_reschedule_to_closed_day_blocked(self):
        session = Session.objects.create(lab=self.weekday_lab, instructor=self.inst, requester_type='instructor',
                                         requester_name='Ina Structor', requester_id_number='INS-OD1',
                                         subject='Resched', date=self.mon, start_time=time(9),
                                         end_time=time(10), reservation_code='ODRS01')
        self.client.force_login(self.admin)
        r = self.client.post(reverse('session_edit', args=[session.pk]), {
            'requester_type': 'instructor', 'requester_id_number': 'INS-OD1', 'requester_name': 'Ina Structor',
            'lab': self.weekday_lab.pk, 'subject': 'Resched', 'date': self.sun.isoformat(),
            'start_time': '09:00', 'end_time': '10:00', 'student_count': 2, 'pcs_requested': 0, 'roster': ''},
            **MODAL)
        self.assertIn(CLOSED_DAY_MESSAGE, r.content.decode())
        session.refresh_from_db()
        self.assertEqual(session.date, self.mon)

    # ------------------------------------------------------------------ approval
    def test_closed_day_approval_rejected(self):
        # Filed while the lab still opened on Saturdays; the Admin later closed it.
        req = SessionRequest.objects.create(instructor=self.inst, requester_name='Ina Structor',
                                            requester_id_number='INS-OD1', lab=self.weekday_lab,
                                            subject='Old Saturday request', date=self.sat,
                                            start_time=time(9), end_time=time(10), student_count=2)
        self.client.force_login(self.admin)
        r = self.client.post(reverse('approve_request', args=[req.pk]))
        self.assertIn(CLOSED_DAY_MESSAGE, messages_text(r))
        req.refresh_from_db()
        self.assertEqual(req.status, 'pending')
        self.assertFalse(Session.objects.filter(subject='Old Saturday request').exists())

    def test_weekend_approval_allowed_when_open(self):
        req = SessionRequest.objects.create(instructor=self.inst, requester_name='Ina Structor',
                                            requester_id_number='INS-OD1', lab=self.weekend_lab,
                                            subject='Open Saturday', date=self.sat,
                                            start_time=time(9), end_time=time(10), student_count=2)
        self.client.force_login(self.admin)
        self.client.post(reverse('approve_request', args=[req.pk]))
        req.refresh_from_db()
        self.assertEqual(req.status, 'approved')
        self.assertTrue(Session.objects.filter(subject='Open Saturday', date=self.sat).exists())

    def test_slot_gate_covers_every_requester_type(self):
        for kind in ('instructor', 'student', 'group', 'walk_in', 'override'):
            self.assertEqual(
                _slot_error(kind, self.weekday_lab, self.sat, time(9), time(10), pcs_requested=1),
                CLOSED_DAY_MESSAGE, kind)
            self.assertIsNone(
                _slot_error(kind, self.weekend_lab, self.sat, time(9), time(10), pcs_requested=1), kind)

    def test_cloud_proposal_on_closed_day_rejected(self):
        from cloud_sync.conflicts import evaluate_proposal
        verdict = evaluate_proposal({
            'sync_uuid': str(uuid.uuid4()), 'lab_name': self.weekday_lab.name, 'requester_type': 'instructor',
            'requester_name': 'Ina Structor', 'requester_id_number': 'INS-OD1', 'subject': 'Cloud Sat',
            'date': self.sat.isoformat(), 'start_time': '09:00:00', 'end_time': '10:00:00',
            'student_count': 2, 'pcs_requested': 0, 'reservation_code': 'CLDSAT',
        })
        self.assertFalse(Session.objects.filter(subject='Cloud Sat').exists())
        self.assertIn(CLOSED_DAY_MESSAGE, json.dumps(verdict))

    # ------------------------------------------------------------------ calendar / form hints
    def test_calendar_marks_selected_lab_schedule(self):
        self.client.force_login(self.admin)
        ctx = self.client.get(reverse('view_schedule'), {'lab': self.weekday_lab.pk}).context
        payload = json.loads(ctx['lab_schedule_json'])
        self.assertEqual(payload['days'], ['mon', 'tue', 'wed', 'thu', 'fri'])
        self.assertEqual(payload['js_days'], [1, 2, 3, 4, 5])
        self.assertIsNone(json.loads(self.client.get(reverse('view_schedule')).context['lab_schedule_json']))

    def test_reservation_forms_carry_lab_schedule_hint(self):
        self.client.force_login(self.inst)
        body = self.client.get(reverse('instructor_request_new'), **MODAL).content.decode()
        self.assertIn('id_date-lab-schedules', body)
        payload = json.loads(re.search(
            r'<script id="id_date-lab-schedules" type="application/json">(.*?)</script>', body, re.S).group(1))
        self.assertEqual(payload[str(self.weekday_lab.pk)]['label'], 'Mon–Fri · 7:00 AM–9:00 PM')
        self.assertEqual(payload[str(self.weekday_lab.pk)]['js_days'], [1, 2, 3, 4, 5])


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class RosterOperatingDayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.weekday_lab = Lab.objects.create(name='Roster Weekday Lab', opening_time=time(7), closing_time=time(21),
                                             operating_days=WEEKDAYS)
        cls.saturday_lab = Lab.objects.create(name='Roster Saturday Lab', opening_time=time(7),
                                              closing_time=time(21), operating_days=WEEKDAYS + ',sat')
        for lab, n in ((cls.weekday_lab, 3), (cls.saturday_lab, 4)):
            for j in range(3):
                PC.objects.create(lab=lab, pc_id=f'RO{n}-{j}', status='online', ip_address=f'192.0.2.{n * 10 + j}')
        cls.admin = mk(email='ro-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.inst = mk(email='ro-inst@x.test', password='pw-12345678', role='instructor', email_verified=True,
                      first_name='Ro', last_name='Ster', id_number='INS-RO1')
        cls.mon = next_monday()

    def form(self, lab, days, section='BSIS-1A'):
        return ClassRosterForm(data={
            'course_code': 'OD101', 'subject': 'Operating Days', 'section': section, 'lab': lab.pk,
            'instructor': self.inst.pk, 'semester': '1st', 'academic_year': '2026-2027',
            'schedule_days': days, 'schedule_start_time': '09:00', 'schedule_end_time': '10:00',
            'schedule_valid_from': self.mon.isoformat(),
            'schedule_valid_until': (self.mon + timedelta(days=13)).isoformat(), 'status': 'active',
        }, user=self.admin)

    def test_weekday_roster_still_valid(self):
        form = self.form(self.weekday_lab, ['mon', 'wed', 'fri'])
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['schedule_days'], 'mon,wed,fri')

    def test_saturday_and_sunday_choices_are_offered(self):
        keys = [k for k, _ in ClassRoster.DAY_CHOICES]
        self.assertEqual(keys, ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'])

    def test_weekend_roster_rejected_for_closed_lab(self):
        form = self.form(self.weekday_lab, ['mon', 'sat'])
        self.assertFalse(form.is_valid())
        self.assertIn('Roster Weekday Lab is closed on Saturday', ' '.join(form.errors['schedule_days']))
        form = self.form(self.weekday_lab, ['sun'])
        self.assertFalse(form.is_valid())
        self.assertIn('closed on Sunday', ' '.join(form.errors['schedule_days']))

    def test_weekend_roster_allowed_for_operating_lab(self):
        form = self.form(self.saturday_lab, ['sat'])
        self.assertTrue(form.is_valid(), form.errors)
        form = self.form(self.saturday_lab, ['sat', 'sun'])          # Sunday still closed there
        self.assertFalse(form.is_valid())

    def approved_roster(self, lab, days):
        return ClassRoster.objects.create(
            name=f'Gen {days}', course_code='GEN', lab=lab, instructor=self.inst, approval_status='approved',
            schedule_days=days, schedule_start_time=time(9), schedule_end_time=time(10),
            schedule_valid_from=self.mon, schedule_valid_until=self.mon + timedelta(days=13))

    def test_generation_skips_days_the_lab_is_closed(self):
        # e.g. the roster predates the lab closing Saturdays
        roster = self.approved_roster(self.weekday_lab, 'mon,sat')
        created, skipped, _capped = roster.generate_sessions()
        self.assertEqual(sorted(s.date.weekday() for s in created), [0, 0])
        self.assertEqual(len(skipped), 2)
        self.assertTrue(all(reason == CLOSED_DAY_MESSAGE and d.weekday() == 5 for d, reason in skipped))
        roster.refresh_from_db()
        self.assertEqual(roster.schedule_days, 'mon,sat')          # roster record untouched

    def test_generation_creates_weekend_sessions_when_open(self):
        roster = self.approved_roster(self.saturday_lab, 'sat')
        created, skipped, _capped = roster.generate_sessions()
        self.assertEqual(len(created), 2)
        self.assertEqual(skipped, [])

    def test_roster_approval_refused_for_closed_meeting_day(self):
        roster = ClassRoster.objects.create(
            name='Pending Sat', course_code='PS1', lab=self.weekday_lab, instructor=self.inst,
            approval_status='pending', schedule_days='sat', schedule_start_time=time(9),
            schedule_end_time=time(10), schedule_valid_from=self.mon,
            schedule_valid_until=self.mon + timedelta(days=13))
        self.client.force_login(self.admin)
        r = self.client.post(reverse('roster_approve', args=[roster.pk]))
        self.assertIn('Cannot approve — Roster Weekday Lab is closed on Saturday', messages_text(r))
        roster.refresh_from_db()
        self.assertEqual(roster.approval_status, 'pending')
        self.assertFalse(Session.objects.filter(roster=roster).exists())

    def test_availability_endpoint_returns_lab_operating_days(self):
        self.client.force_login(self.inst)
        data = self.client.get(reverse('roster_check_availability'), {'lab': self.saturday_lab.pk}).json()
        self.assertEqual(data['lab_hours']['days'], ['mon', 'tue', 'wed', 'thu', 'fri', 'sat'])
        self.assertEqual(data['lab_hours']['label'], 'Mon–Sat · 7:00 AM–9:00 PM')
        self.assertIsNone(self.client.get(reverse('roster_check_availability')).json()['lab_hours'])
