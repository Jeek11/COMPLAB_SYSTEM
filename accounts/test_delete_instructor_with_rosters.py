"""Rule 2: an account that still owns class rosters can't be deleted; Admin
reassigns its rosters first (through the same path as editing a roster's
instructor), then the delete goes through."""
from datetime import date, time, timedelta

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from labs.models import Lab
from notifications.models import Notification
from scheduling.models import ClassRoster

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class DeleteInstructorWithRostersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab = Lab.objects.create(name='Lab 1', opening_time=time(7), closing_time=time(21))
        cls.admin = mk(email='dr-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.incharge = mk(email='dr-ic@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab,
                          email_verified=True)
        cls.maria = mk(email='dr-maria@x.test', password='pw-12345678', role='instructor', email_verified=True,
                       first_name='Maria', last_name='Santos')
        cls.ben = mk(email='dr-ben@x.test', password='pw-12345678', role='instructor', email_verified=True,
                     first_name='Ben', last_name='Cruz')
        cls.carl = mk(email='dr-carl@x.test', password='pw-12345678', role='instructor', email_verified=True,
                      first_name='Carl', last_name='Lim')
        cls.inactive = mk(email='dr-old@x.test', password='pw-12345678', role='instructor', email_verified=True,
                          is_active=False)
        cls.free = mk(email='dr-free@x.test', password='pw-12345678', role='instructor', email_verified=True)

    def setUp(self):
        # Maria owns one roster in every status: all of them block the delete.
        self.rosters = [
            ClassRoster.objects.create(course_code=f'C{i}', subject=s, lab=self.lab, instructor=self.maria, **kw)
            for i, (s, kw) in enumerate([
                ('Approved', dict(approval_status='approved')),
                ('Pending', dict(approval_status='pending')),
                ('Rejected', dict(approval_status='rejected')),
                ('Archived', dict(approval_status='approved', status='inactive')),
            ])
        ]

    def login(self, user=None):
        self.client.force_login(user or self.admin)

    def msgs(self, response):
        return [str(m) for m in get_messages(response.wsgi_request)]

    # ------------------------------------------------------------- blocked
    def test_delete_is_blocked_on_the_server_for_every_roster_status(self):
        self.login()
        response = self.client.post(reverse('user_delete', args=[self.maria.pk]))  # direct POST
        self.assertRedirects(response, reverse('user_delete', args=[self.maria.pk]), fetch_redirect_response=False)
        self.assertIn('Maria Santos still has 4 class roster(s). Reassign them to another instructor before '
                      'deleting this account.', self.msgs(response))
        self.assertTrue(User.objects.filter(pk=self.maria.pk).exists())
        self.assertEqual(ClassRoster.objects.filter(instructor=self.maria).count(), 4)
        # each status on its own blocks too
        for keep in self.rosters:
            ClassRoster.objects.filter(instructor=self.maria).exclude(pk=keep.pk).update(instructor=self.carl)
            self.client.post(reverse('user_delete', args=[self.maria.pk]))
            self.assertTrue(User.objects.filter(pk=self.maria.pk).exists(), keep.subject)
            ClassRoster.objects.filter(pk__in=[r.pk for r in self.rosters]).update(instructor=self.maria)

    def test_confirm_dialog_lists_rosters_and_offers_reassign_without_delete_button(self):
        self.login()
        response = self.client.get(reverse('user_delete', args=[self.maria.pk]), **MODAL)
        self.assertContains(response, 'Maria Santos still has 4 class roster(s).')
        for r in self.rosters:
            self.assertContains(response, r.name)
        self.assertContains(response, reverse('user_reassign_rosters', args=[self.maria.pk]))
        self.assertNotContains(response, 'Yes, delete user')
        self.assertNotContains(response, '<body')  # bare modal content
        # a modal POST is refused and re-renders the dialog
        response = self.client.post(reverse('user_delete', args=[self.maria.pk]), **MODAL)
        self.assertContains(response, 'still has 4 class roster(s)')
        self.assertTrue(User.objects.filter(pk=self.maria.pk).exists())

    # ------------------------------------------------------------- reassign
    def test_reassign_all_then_delete_succeeds(self):
        self.login()
        response = self.client.post(reverse('user_reassign_rosters', args=[self.maria.pk]),
                                    {'all_to': self.ben.pk}, **MODAL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Yes, delete user')  # back to the confirmation, now allowed
        self.assertEqual(ClassRoster.objects.filter(instructor=self.ben).count(), 4)
        # same path as Rule 1: both instructors notified per roster
        self.assertEqual(Notification.objects.filter(user=self.maria, notification_type='roster_reassigned').count(), 4)
        self.assertEqual(Notification.objects.filter(user=self.ben, notification_type='roster_reassigned').count(), 4)

        response = self.client.post(reverse('user_delete', args=[self.maria.pk]), **MODAL)
        self.assertEqual(response.json(), {'success': True})
        self.assertFalse(User.objects.filter(pk=self.maria.pk).exists())
        self.assertEqual(ClassRoster.objects.filter(instructor__isnull=True).count(), 0)

    def test_reassign_per_roster(self):
        self.login()
        first, *rest = self.rosters
        data = {'all_to': self.ben.pk, f'roster_{first.pk}': self.carl.pk}
        self.client.post(reverse('user_reassign_rosters', args=[self.maria.pk]), data)
        self.assertEqual(ClassRoster.objects.get(pk=first.pk).instructor, self.carl)
        self.assertEqual(ClassRoster.objects.filter(pk__in=[r.pk for r in rest], instructor=self.ben).count(), 3)

    def test_only_active_instructors_other_than_the_user_can_take_over(self):
        self.login()
        page = self.client.get(reverse('user_reassign_rosters', args=[self.maria.pk]))
        options = {u.pk for u in page.context['candidates']}
        self.assertNotIn(self.maria.pk, options)
        self.assertNotIn(self.inactive.pk, options)
        self.assertNotIn(self.admin.pk, options)
        self.assertIn(self.ben.pk, options)
        for bad in (self.inactive.pk, self.admin.pk, self.maria.pk, 'x'):
            self.client.post(reverse('user_reassign_rosters', args=[self.maria.pk]), {'all_to': bad})
        self.assertEqual(ClassRoster.objects.filter(instructor=self.maria).count(), 4)

    def test_conflicting_instructor_is_refused_for_that_roster(self):
        start = timezone.localdate() + timedelta(days=1)
        slot = dict(schedule_days='mon,wed', schedule_start_time=time(9), schedule_end_time=time(11),
                    schedule_valid_from=start, schedule_valid_until=start + timedelta(days=60),
                    status='active', approval_status='approved')
        ClassRoster.objects.filter(pk=self.rosters[0].pk).update(**slot)
        ClassRoster.objects.create(course_code='BEN1', subject='Ben class', lab=self.lab, instructor=self.ben, **slot)
        self.login()
        response = self.client.post(reverse('user_reassign_rosters', args=[self.maria.pk]), {'all_to': self.ben.pk})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'was not reassigned: Ben Cruz already teaches')
        self.assertEqual(ClassRoster.objects.get(pk=self.rosters[0].pk).instructor, self.maria)
        # the non-conflicting ones (pending/rejected/archived hold no slot) went through
        self.assertEqual(ClassRoster.objects.filter(instructor=self.maria).count(), 1)
        self.client.post(reverse('user_delete', args=[self.maria.pk]))
        self.assertTrue(User.objects.filter(pk=self.maria.pk).exists())

    # ------------------------------------------------------------- bulk / role / permissions
    def test_bulk_delete_skips_owners_and_reports_them(self):
        self.login()
        response = self.client.post(reverse('users_bulk_delete'),
                                    {'selected_ids': [self.maria.pk, self.free.pk]})
        self.assertTrue(User.objects.filter(pk=self.maria.pk).exists())
        self.assertFalse(User.objects.filter(pk=self.free.pk).exists())
        messages = self.msgs(response)
        self.assertTrue(any('Maria Santos (4 rosters)' in m for m in messages), messages)
        self.assertIn('Deleted 1 user.', messages)

    def test_bulk_delete_with_only_blocked_users(self):
        self.login()
        response = self.client.post(reverse('users_bulk_delete'), {'selected_ids': [self.maria.pk]})
        self.assertTrue(User.objects.filter(pk=self.maria.pk).exists())
        self.assertEqual(len(self.msgs(response)), 1)  # just the specific "skipped" message

    def test_role_of_an_instructor_with_rosters_cannot_change(self):
        self.login()
        self.client.post(reverse('user_update', args=[self.maria.pk]), {
            'first_name': 'Maria', 'last_name': 'Santos', 'email': self.maria.email, 'id_number': '',
            'department': '', 'year_level': '', 'assigned_lab': '', 'is_active': 'on', 'role': 'admin',
        })
        self.maria.refresh_from_db()
        self.assertEqual(self.maria.role, 'instructor')  # role isn't editable at all

    def test_non_admins_get_403(self):
        for user in (self.incharge, self.ben):
            self.login(user)
            self.assertEqual(self.client.post(reverse('user_delete', args=[self.free.pk])).status_code, 403)
            self.assertEqual(self.client.post(reverse('users_bulk_delete'), {'selected_ids': [self.free.pk]}).status_code, 403)
            self.assertEqual(self.client.post(reverse('user_reassign_rosters', args=[self.maria.pk]),
                                              {'all_to': self.ben.pk}).status_code, 403)
        self.assertTrue(User.objects.filter(pk=self.free.pk).exists())
        self.assertEqual(ClassRoster.objects.filter(instructor=self.maria).count(), 4)

    def test_admin_still_cannot_delete_themself_and_free_users_delete_as_before(self):
        self.login()
        self.client.post(reverse('user_delete', args=[self.admin.pk]))
        self.assertTrue(User.objects.filter(pk=self.admin.pk).exists())
        self.client.post(reverse('user_delete', args=[self.free.pk]))
        self.assertFalse(User.objects.filter(pk=self.free.pk).exists())

    def test_users_list_opens_the_dialog_for_owners_only(self):
        self.login()
        html = self.client.get(reverse('users')).content.decode()
        self.assertIn(f'href="{reverse("user_delete", args=[self.maria.pk])}" class="um-icon-btn danger js-modal-link"', html)
        self.assertIn(f'<form method="post" action="{reverse("user_delete", args=[self.free.pk])}"', html)
