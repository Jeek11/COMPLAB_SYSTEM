"""Class Roster schedule-conflict validation.

Regression for the bug where ClassRosterForm passed the already-joined
'mon,wed' string through ','.join() again, turning it into
'm,o,n,,,w,e,d' — so no roster conflict was ever detected on create/edit.

Covers day normalization, the overlap rules (same lab / instructor /
section + a shared day + overlapping time + overlapping validity period),
editing (self excluded), weekend days vs lab operating days, approval,
tampered direct POSTs, and two simultaneous submissions."""
import threading
from datetime import time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from labs.models import Lab
from scheduling.forms import ClassRosterForm
from scheduling.models import ClassRoster, Session
from scheduling.utils import roster_schedule_conflicts

User = get_user_model()
WEEKDAYS = 'mon,tue,wed,thu,fri'


def next_monday(min_days=7):
    d = timezone.localdate() + timedelta(days=min_days)
    return d + timedelta(days=(7 - d.weekday()) % 7)


def messages_text(response):
    return ' '.join(str(m) for m in get_messages(response.wsgi_request))


class RosterWorld:
    """Two labs, three instructors, one approved roster A in Lab 1:
    Mon & Wed 9:00–10:00, section BSIS-1A, valid for two weeks."""

    def build(self):
        mk = User.objects.create_user
        self.lab1 = Lab.objects.create(name='Conflict Lab 1', opening_time=time(7), closing_time=time(21),
                                       operating_days=WEEKDAYS + ',sat')
        self.lab2 = Lab.objects.create(name='Conflict Lab 2', opening_time=time(7), closing_time=time(21),
                                       operating_days=WEEKDAYS)
        self.admin = mk(email='rc-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        self.inst_a = mk(email='rc-a@x.test', password='pw-12345678', role='instructor', email_verified=True,
                         first_name='Alma', last_name='Aquino', id_number='RC-A')
        self.inst_b = mk(email='rc-b@x.test', password='pw-12345678', role='instructor', email_verified=True,
                         first_name='Ben', last_name='Bautista', id_number='RC-B')
        self.inst_c = mk(email='rc-c@x.test', password='pw-12345678', role='instructor', email_verified=True,
                         first_name='Cora', last_name='Cruz', id_number='RC-C')
        self.mon = next_monday()
        self.until = self.mon + timedelta(days=13)
        self.roster_a = ClassRoster.objects.create(
            name='Roster A', course_code='RA101', subject='Networks', section='BSIS-1A', lab=self.lab1,
            instructor=self.inst_a, approval_status='approved', schedule_days='mon,wed',
            schedule_start_time=time(9), schedule_end_time=time(10),
            schedule_valid_from=self.mon, schedule_valid_until=self.until)

    def data(self, **over):
        data = {
            'course_code': 'RB201', 'subject': 'Databases', 'section': 'BSIT-2B', 'lab': self.lab1.pk,
            'instructor': self.inst_b.pk, 'semester': '1st', 'academic_year': '2026-2027',
            'schedule_days': ['mon', 'wed'], 'schedule_start_time': '09:30', 'schedule_end_time': '10:30',
            'schedule_valid_from': self.mon.isoformat(), 'schedule_valid_until': self.until.isoformat(),
            'status': 'active',
        }
        data.update(over)
        return data

    def form(self, user=None, instance=None, **over):
        return ClassRosterForm(data=self.data(**over), instance=instance, user=user or self.admin)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class RosterConflictFormTests(RosterWorld, TestCase):
    def setUp(self):
        self.build()

    def errors(self, form):
        self.assertFalse(form.is_valid())
        return ' '.join(str(e) for errs in form.errors.values() for e in errs)

    # ---------------------------------------------------------- normalization
    def test_monday_and_wednesday_are_two_days_not_characters(self):
        form = self.form(schedule_days=['wed', 'mon', 'mon'], schedule_start_time='13:00', schedule_end_time='14:00')
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['schedule_days'], 'mon,wed')     # week order, no duplicates
        # the conflict helper sees real day keys, whatever form it gets them in
        for days in ('mon,wed', ['mon', 'wed'], 'wed,mon'):
            found = roster_schedule_conflicts(
                lab=self.lab1, instructor=None, section=None, schedule_days=days,
                start_time=time(9), end_time=time(10), valid_from=self.mon, valid_until=self.until)
            self.assertEqual([(c['kind'], c['shared_days']) for c in found], [('Classroom', ['mon', 'wed'])], days)

    def test_overlapping_day_and_time_in_same_lab_is_rejected_with_details(self):
        text = self.errors(self.form())
        self.assertIn('Classroom conflict: "Roster A" already meets on Monday, Wednesday, 9:00 AM–10:00 AM '
                      'in Conflict Lab 1', text)
        self.assertIn(f'{self.mon:%b %d, %Y} – {self.until:%b %d, %Y}', text)

    def test_multiple_days_report_only_the_shared_day(self):
        text = self.errors(self.form(schedule_days=['tue', 'wed', 'fri']))
        self.assertIn('already meets on Wednesday, 9:00 AM', text)
        self.assertNotIn('Monday', text)

    def test_same_time_in_a_different_lab_is_allowed(self):
        form = self.form(lab=self.lab2.pk)
        self.assertTrue(form.is_valid(), form.errors)

    def test_same_lab_on_different_days_is_allowed(self):
        form = self.form(schedule_days=['tue', 'thu'])
        self.assertTrue(form.is_valid(), form.errors)

    def test_non_overlapping_times_are_allowed_including_back_to_back(self):
        for start, end in (('10:00', '11:00'), ('07:30', '09:00'), ('13:00', '15:00')):
            form = self.form(schedule_start_time=start, schedule_end_time=end)
            self.assertTrue(form.is_valid(), (start, end, form.errors))

    def test_non_overlapping_validity_periods_are_allowed(self):
        later = self.until + timedelta(days=1)
        form = self.form(schedule_valid_from=later.isoformat(),
                         schedule_valid_until=(later + timedelta(days=13)).isoformat())
        self.assertTrue(form.is_valid(), form.errors)
        # ...but a single shared day at the edge of the range still clashes
        form = self.form(schedule_valid_from=self.until.isoformat(),
                         schedule_valid_until=(self.until + timedelta(days=13)).isoformat())
        self.assertFalse(form.is_valid())

    def test_instructor_and_section_conflicts_across_labs(self):
        text = self.errors(self.form(lab=self.lab2.pk, instructor=self.inst_a.pk))
        self.assertIn('Instructor conflict: "Roster A"', text)
        self.assertIn('in Conflict Lab 1', text)
        text = self.errors(self.form(lab=self.lab2.pk, section='BSIS-1A'))
        self.assertIn('Section conflict: "Roster A"', text)

    def test_rejected_or_archived_rosters_do_not_hold_the_slot(self):
        ClassRoster.objects.filter(pk=self.roster_a.pk).update(approval_status='rejected')
        self.assertTrue(self.form().is_valid())
        ClassRoster.objects.filter(pk=self.roster_a.pk).update(approval_status='approved', status='inactive')
        self.assertTrue(self.form().is_valid())

    def test_pending_roster_also_holds_the_slot(self):
        ClassRoster.objects.filter(pk=self.roster_a.pk).update(approval_status='pending')
        self.assertIn('Classroom conflict', self.errors(self.form()))

    # ---------------------------------------------------------- editing
    def test_editing_a_roster_does_not_conflict_with_itself(self):
        form = self.form(instance=self.roster_a, course_code='RA101', subject='Networks', section='BSIS-1A',
                         instructor=self.inst_a.pk, schedule_start_time='09:00', schedule_end_time='10:00')
        self.assertTrue(form.is_valid(), form.errors)

    def test_editing_another_roster_into_the_slot_is_rejected(self):
        other = ClassRoster.objects.create(
            name='Roster C', course_code='RC1', section='BSCS-3C', lab=self.lab1, instructor=self.inst_c,
            approval_status='approved', schedule_days='tue', schedule_start_time=time(9),
            schedule_end_time=time(10), schedule_valid_from=self.mon, schedule_valid_until=self.until)
        form = self.form(instance=other, course_code='RC1', section='BSCS-3C', instructor=self.inst_c.pk,
                         schedule_days=['tue', 'wed'])
        self.assertIn('already meets on Wednesday', self.errors(form))

    # ---------------------------------------------------------- weekends / operating days
    def test_saturday_rosters_conflict_like_any_other_day(self):
        ClassRoster.objects.create(
            name='Saturday A', course_code='SA1', section='SAT-1', lab=self.lab1, instructor=self.inst_c,
            approval_status='approved', schedule_days='sat', schedule_start_time=time(8),
            schedule_end_time=time(11), schedule_valid_from=self.mon, schedule_valid_until=self.until)
        self.assertIn('already meets on Saturday, 8:00 AM–11:00 AM',
                      self.errors(self.form(schedule_days=['sat'])))
        self.assertTrue(self.form(schedule_days=['sat'], schedule_start_time='11:00',
                                  schedule_end_time='12:00').is_valid())

    def test_closed_operating_days_are_rejected(self):
        self.assertIn('Conflict Lab 2 is closed on Saturday, Sunday',
                      self.errors(self.form(lab=self.lab2.pk, schedule_days=['sat', 'sun'])))
        self.assertIn('Conflict Lab 1 is closed on Sunday',
                      self.errors(self.form(schedule_days=['sun'], schedule_start_time='13:00',
                                            schedule_end_time='14:00')))

    # ---------------------------------------------------------- tampering
    def test_tampered_day_values_are_rejected(self):
        for bad in (['mon,wed'], ['xyz'], ['mon', 'funday']):
            form = self.form(schedule_days=bad, schedule_start_time='13:00', schedule_end_time='14:00')
            self.assertFalse(form.is_valid(), bad)
            self.assertIn('schedule_days', form.errors, bad)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class RosterConflictViewTests(RosterWorld, TestCase):
    def setUp(self):
        self.build()

    def test_create_via_direct_post_cannot_bypass_validation(self):
        for user in (self.admin, self.inst_b):
            self.client.force_login(user)
            r = self.client.post(reverse('roster_create'), self.data(course_code=f'X-{user.pk}'))
            self.assertEqual(r.status_code, 200, user.role)
            self.assertContains(r, 'Classroom conflict')
            self.assertFalse(ClassRoster.objects.filter(course_code=f'X-{user.pk}').exists(), user.role)

    def test_create_without_conflict_still_works(self):
        self.client.force_login(self.admin)
        r = self.client.post(reverse('roster_create'), self.data(schedule_days=['tue', 'thu'], course_code='OK1'))
        self.assertEqual(r.status_code, 302)
        roster = ClassRoster.objects.get(course_code='OK1')
        self.assertEqual((roster.schedule_days, roster.approval_status), ('tue,thu', 'approved'))

    def test_edit_into_conflict_via_post_is_rejected_and_unchanged(self):
        other = ClassRoster.objects.create(
            name='Roster D', course_code='RD1', subject='OS', section='BSCS-4D', lab=self.lab1,
            instructor=self.inst_c, approval_status='approved', schedule_days='fri',
            schedule_start_time=time(9), schedule_end_time=time(10),
            schedule_valid_from=self.mon, schedule_valid_until=self.until)
        self.client.force_login(self.admin)
        r = self.client.post(reverse('roster_edit', args=[other.pk]),
                             self.data(course_code='RD1', subject='OS', section='BSCS-4D',
                                       instructor=self.inst_c.pk, schedule_days=['fri', 'mon']))
        self.assertContains(r, 'already meets on Monday')
        other.refresh_from_db()
        self.assertEqual(other.schedule_days, 'fri')

    def test_rejected_roster_resubmission_is_validated(self):
        mine = ClassRoster.objects.create(
            name='Roster E', course_code='RE1', subject='AI', section='BSCS-1E', lab=self.lab1,
            instructor=self.inst_b, approval_status='rejected', schedule_days='tue',
            schedule_start_time=time(9), schedule_end_time=time(10),
            schedule_valid_from=self.mon, schedule_valid_until=self.until)
        self.client.force_login(self.inst_b)
        self.client.post(reverse('roster_edit', args=[mine.pk]),
                         self.data(course_code='RE1', subject='AI', section='BSCS-1E', schedule_days=['wed']))
        mine.refresh_from_db()
        self.assertEqual((mine.schedule_days, mine.approval_status), ('tue', 'rejected'))

    def test_approval_rejects_a_conflicting_pending_roster(self):
        # e.g. saved before this fix, or racing another approval
        pending = ClassRoster.objects.create(
            name='Roster P', course_code='RP1', section='BSIT-2B', lab=self.lab1, instructor=self.inst_b,
            approval_status='pending', schedule_days='wed', schedule_start_time=time(9, 30),
            schedule_end_time=time(10, 30), schedule_valid_from=self.mon, schedule_valid_until=self.until)
        self.client.force_login(self.admin)
        r = self.client.post(reverse('roster_approve', args=[pending.pk]))
        text = messages_text(r)
        self.assertIn('Cannot approve — Classroom conflict: "Roster A" already meets on Wednesday, '
                      '9:00 AM–10:00 AM in Conflict Lab 1', text)
        pending.refresh_from_db()
        self.assertEqual(pending.approval_status, 'pending')
        self.assertFalse(Session.objects.filter(roster=pending).exists())
        # existing approved roster untouched
        self.roster_a.refresh_from_db()
        self.assertEqual((self.roster_a.approval_status, self.roster_a.schedule_days), ('approved', 'mon,wed'))

    def test_approval_of_a_free_pending_roster_still_works(self):
        pending = ClassRoster.objects.create(
            name='Roster Q', course_code='RQ1', section='BSIT-2Q', lab=self.lab1, instructor=self.inst_b,
            approval_status='pending', schedule_days='thu', schedule_start_time=time(9),
            schedule_end_time=time(10), schedule_valid_from=self.mon, schedule_valid_until=self.until)
        self.client.force_login(self.admin)
        self.client.post(reverse('roster_approve', args=[pending.pk]))
        pending.refresh_from_db()
        self.assertEqual(pending.approval_status, 'approved')

    def test_already_processed_roster_cannot_be_approved_again(self):
        self.client.force_login(self.admin)
        r = self.client.post(reverse('roster_approve', args=[self.roster_a.pk]))
        self.assertIn('Only a Pending roster can be approved.', messages_text(r))

    def test_instructor_cannot_approve(self):
        pending = ClassRoster.objects.create(
            name='Roster R', course_code='RR1', lab=self.lab1, instructor=self.inst_b,
            approval_status='pending', schedule_days='thu', schedule_start_time=time(9),
            schedule_end_time=time(10), schedule_valid_from=self.mon, schedule_valid_until=self.until)
        self.client.force_login(self.inst_b)
        self.assertEqual(self.client.post(reverse('roster_approve', args=[pending.pk])).status_code, 403)
        pending.refresh_from_db()
        self.assertEqual(pending.approval_status, 'pending')

    def test_slot_taken_after_validation_is_caught_on_save(self):
        """The create view re-checks under a row lock, so a roster committed
        between form validation and save is still caught."""
        self.client.force_login(self.admin)
        original_clean = ClassRosterForm.clean

        def clean_then_competitor_saves(form):
            cleaned = original_clean(form)
            ClassRoster.objects.create(
                name='Competitor', course_code='CMP', section='BSIT-9Z', lab=self.lab1, instructor=self.inst_c,
                approval_status='pending', schedule_days='tue', schedule_start_time=time(13),
                schedule_end_time=time(14), schedule_valid_from=self.mon, schedule_valid_until=self.until)
            return cleaned

        with patch.object(ClassRosterForm, 'clean', clean_then_competitor_saves):
            r = self.client.post(reverse('roster_create'), self.data(
                course_code='LATE', schedule_days=['tue'], schedule_start_time='13:30', schedule_end_time='14:30'))
        self.assertContains(r, 'Classroom conflict: &quot;Competitor&quot;')
        self.assertFalse(ClassRoster.objects.filter(course_code='LATE').exists())


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class SimultaneousRosterSubmissionTests(RosterWorld, TransactionTestCase):
    """Two Admins submit clashing rosters at the same moment: both pass form
    validation (neither is saved yet), then race to save. Exactly one wins."""

    def setUp(self):
        self.build()
        self.admin2 = User.objects.create_user(email='rc-admin2@x.test', password='pw-12345678', role='admin',
                                               email_verified=True)

    def test_only_one_of_two_simultaneous_clashing_submissions_is_saved(self):
        barrier = threading.Barrier(2, timeout=20)
        original_clean = ClassRosterForm.clean
        results = {}

        def clean_and_wait(form):
            cleaned = original_clean(form)
            barrier.wait()          # both forms are valid before either view saves
            return cleaned

        def submit(user, code, section, instructor):
            try:
                client = Client()
                client.force_login(user)
                r = client.post(reverse('roster_create'), self.data(
                    course_code=code, section=section, instructor=instructor.pk, schedule_days=['tue'],
                    schedule_start_time='15:00', schedule_end_time='16:00'))
                results[code] = r.status_code
            finally:
                connections.close_all()

        with patch.object(ClassRosterForm, 'clean', clean_and_wait):
            threads = [
                threading.Thread(target=submit, args=(self.admin, 'RACE-1', 'SEC-R1', self.inst_b)),
                threading.Thread(target=submit, args=(self.admin2, 'RACE-2', 'SEC-R2', self.inst_c)),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)

        self.assertEqual(sorted(results.values()), [200, 302], results)   # one saved (302), one refused (200)
        saved = ClassRoster.objects.filter(course_code__startswith='RACE-')
        self.assertEqual(saved.count(), 1)
