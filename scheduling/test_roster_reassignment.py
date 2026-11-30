"""Rule 1: changing a class roster's instructor notifies both instructors,
moves the roster's upcoming sessions, and logs it. One code path
(scheduling.roster_reassign) for the edit form and Admin's reassign action."""
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from labs.models import Lab
from notifications.models import Notification, QueuedEmail
from scheduling.models import ClassRoster, Session, SessionCheckIn

User = get_user_model()


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class RosterReassignmentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab = Lab.objects.create(name='Lab 1', opening_time=time(7), closing_time=time(21))
        cls.admin = mk(email='rr-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.incharge = mk(email='rr-ic@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab,
                          email_verified=True)
        cls.a = mk(email='rr-a@x.test', password='pw-12345678', role='instructor', email_verified=True,
                   first_name='Ana', last_name='Reyes', id_number='T-001')
        cls.b = mk(email='rr-b@x.test', password='pw-12345678', role='instructor', email_verified=True,
                   first_name='Ben', last_name='Cruz', id_number='T-002')

    def setUp(self):
        today = timezone.localdate()
        self.d1 = today + timedelta(days=2)
        self.d2 = self.d1 + timedelta(days=7)
        self.roster = ClassRoster.objects.create(
            course_code='IT101', subject='Programming', section='BSIS-1A', lab=self.lab, instructor=self.a,
            schedule_days=ClassRoster.WEEKDAY_KEYS[self.d1.weekday()],
            schedule_start_time=time(9), schedule_end_time=time(10),
            schedule_valid_from=self.d1, schedule_valid_until=self.d2,
            status='active', approval_status='approved',
        )
        # Upcoming sessions (exactly the schedule's two dates) + one past session with attendance.
        self.upcoming = [self._session(d, f'UP{i}') for i, d in enumerate((self.d1, self.d2))]
        self.past = self._session(today - timedelta(days=5), 'PAST1')
        SessionCheckIn.objects.create(session=self.past, id_number='S-1')

    def _session(self, day, code):
        return Session.objects.create(
            lab=self.lab, instructor=self.a, roster=self.roster, requester_type='instructor',
            requester_name='Ana Reyes', requester_id_number='T-001', reservation_code=code,
            subject='Programming', date=day, start_time=time(9), end_time=time(10),
            roster_code_reminder_sent=True,
        )

    def edit(self, user, instructor):
        r = self.roster
        data = {
            'course_code': r.course_code, 'subject': r.subject, 'section': r.section, 'lab': r.lab_id,
            'instructor': instructor.pk if instructor else '', 'semester': '', 'academic_year': '',
            'schedule_days': [r.schedule_days], 'schedule_start_time': '09:00', 'schedule_end_time': '10:00',
            'schedule_valid_from': r.schedule_valid_from.isoformat(),
            'schedule_valid_until': r.schedule_valid_until.isoformat(), 'status': 'active',
        }
        self.client.force_login(user)
        return self.client.post(reverse('roster_edit', args=[r.pk]), data)

    def reassigned(self, user):
        return Notification.objects.filter(user=user, notification_type='roster_reassigned')

    # ------------------------------------------------------------- notifications
    def test_change_notifies_previous_and_new_once_with_the_right_links(self):
        response = self.edit(self.admin, self.b)
        self.assertEqual(response.status_code, 302)
        self.roster.refresh_from_db()
        self.assertEqual(self.roster.instructor, self.b)

        prev = self.reassigned(self.a).get()
        self.assertEqual(prev.title, 'Class roster reassigned')
        self.assertEqual(prev.message, f'Your class roster "{self.roster.name}" is now assigned to Ben Cruz.')
        self.assertEqual(prev.target_url, reverse('roster_list'))
        new = self.reassigned(self.b).get()
        self.assertEqual(new.title, 'Class roster assigned to you')
        self.assertEqual(new.message, f'You are now the instructor for "{self.roster.name}" (Lab 1, {self.roster.schedule}).')
        self.assertEqual(new.target_url, reverse('roster_detail', args=[self.roster.pk]))
        # only these two people
        self.assertEqual(Notification.objects.filter(notification_type='roster_reassigned').count(), 2)

        prev_mail = QueuedEmail.objects.get(recipient='rr-a@x.test')
        self.assertEqual(prev_mail.subject, 'Class roster reassigned · CompuLab')
        self.assertIn('New instructor', prev_mail.html_body)
        self.assertIn('Contact your Lab In-Charge if this is a mistake.', prev_mail.html_body)
        new_mail = QueuedEmail.objects.get(recipient='rr-b@x.test')
        self.assertEqual(new_mail.subject, 'Class roster assigned to you · CompuLab')
        self.assertIn('Students', new_mail.text_body)
        self.assertIn("You'll get each session's code 1 hour before class.", new_mail.text_body)
        for row in (prev_mail, new_mail):
            self.assertNotIn('href=', row.html_body)  # no app links in emails

        log = ActivityLog.objects.get(action='roster_reassign')
        self.assertEqual(log.details, f'{self.admin.display_name} reassigned roster {self.roster.name}: Ana Reyes → Ben Cruz')

    def test_saving_without_changing_the_instructor_sends_nothing(self):
        self.edit(self.admin, self.a)
        self.assertFalse(Notification.objects.filter(notification_type='roster_reassigned').exists())
        self.assertFalse(ActivityLog.objects.filter(action='roster_reassign').exists())
        self.assertEqual(QueuedEmail.objects.count(), 0)

    def test_double_submit_does_not_duplicate_but_a_later_reassignment_notifies_again(self):
        self.edit(self.admin, self.b)
        self.edit(self.admin, self.b)  # double-click / retry of the same change
        self.assertEqual(self.reassigned(self.a).count(), 1)
        self.assertEqual(self.reassigned(self.b).count(), 1)
        self.assertEqual(QueuedEmail.objects.count(), 2)

        self.edit(self.admin, self.a)  # B -> A
        self.edit(self.admin, self.b)  # A -> B again: a new change, notified again
        self.assertEqual(self.reassigned(self.a).count(), 3)  # prev, new, prev
        self.assertEqual(self.reassigned(self.b).count(), 3)  # new, prev, new
        self.assertEqual(ActivityLog.objects.filter(action='roster_reassign').count(), 3)

    def test_instructor_cannot_reassign_their_own_roster(self):
        # Rule changed: only Admin / Lab In-Charge assign a roster's instructor
        # (see test_roster_instructor_lock.py). The posted value is ignored.
        response = self.edit(self.a, self.b)
        self.assertRedirects(response, reverse('roster_detail', args=[self.roster.pk]), fetch_redirect_response=False)
        self.roster.refresh_from_db()
        self.assertEqual(self.roster.instructor, self.a)
        self.assertFalse(Notification.objects.filter(notification_type='roster_reassigned').exists())

    def test_staff_reassignment_notifies_both_even_when_the_actor_is_not_one_of_them(self):
        self.edit(self.incharge, self.b)
        self.assertEqual(self.reassigned(self.a).count(), 1)
        self.assertEqual(self.reassigned(self.b).count(), 1)
        self.client.force_login(self.b)
        self.assertEqual(self.client.get(reverse('roster_detail', args=[self.roster.pk])).status_code, 200)

    # ------------------------------------------------------------- sessions
    def test_upcoming_sessions_follow_and_keep_their_codes_past_ones_untouched(self):
        self.edit(self.incharge, self.b)
        for s in self.upcoming:
            s_after = Session.objects.get(pk=s.pk)  # same row: moved, not recreated
            self.assertEqual(s_after.instructor, self.b)
            self.assertEqual(s_after.reservation_code, s.reservation_code)
            self.assertEqual(s_after.requester_name, 'Ben Cruz')
            self.assertEqual(s_after.requester_id_number, 'T-002')
            self.assertFalse(s_after.roster_code_reminder_sent)  # new instructor gets the 1-hour code
        self.assertEqual(Session.objects.filter(roster=self.roster, date__gte=timezone.localdate()).count(), 2)
        past = Session.objects.get(pk=self.past.pk)
        self.assertEqual(past.instructor, self.a)
        self.assertEqual(past.requester_name, 'Ana Reyes')
        self.assertEqual(past.check_ins.count(), 1)

    def test_a_session_that_already_started_today_is_not_moved_or_deleted(self):
        now = timezone.localtime()
        if now.time() < time(0, 2):
            self.skipTest('too close to midnight')
        today = now.date()
        # A roster whose schedule includes a session today that has already started.
        roster = ClassRoster.objects.create(
            course_code='IT102', subject='Networks', lab=self.lab, instructor=self.a,
            schedule_days=ClassRoster.WEEKDAY_KEYS[today.weekday()],
            schedule_start_time=time(0, 0), schedule_end_time=time(0, 1),
            schedule_valid_from=today, schedule_valid_until=today,
            status='active', approval_status='approved',
        )
        started = Session.objects.create(
            lab=self.lab, instructor=self.a, roster=roster, requester_type='instructor',
            reservation_code='NOW1', subject='Networks', date=today,
            start_time=time(0, 0), end_time=time(0, 1),
        )
        from scheduling.roster_reassign import reassign_roster
        self.assertEqual(reassign_roster(roster, self.b, self.admin), 0)  # nothing upcoming to move
        roster.refresh_from_db()
        self.assertEqual(roster.prune_stale_future_sessions(), 0)  # what the edit form runs after a save
        started.refresh_from_db()  # still there
        self.assertEqual(started.instructor, self.a)
