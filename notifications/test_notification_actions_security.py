"""Notification actions change data only via CSRF-protected POST.

GET requests (e.g. a crafted link or <img src=...>) must not mark, pin or
delete anything; other users' notifications stay out of reach; the normal
POST behaviour used by the notification menus is unchanged.
"""
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from notifications.models import Notification

User = get_user_model()


class NotificationActionSecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            email='notif-owner@example.test', password='x', role='instructor', email_verified=True)
        cls.other = User.objects.create_user(
            email='notif-other@example.test', password='x', role='instructor', email_verified=True)
        cls.admin = User.objects.create_user(
            email='notif-admin@example.test', password='x', role='admin', email_verified=True)

    def setUp(self):
        self.note = Notification.objects.create(user=self.owner, title='Hello')

    def snapshot(self):
        self.note.refresh_from_db()
        return self.note.read, self.note.pinned

    def actions(self):
        return [reverse('mark_read', args=[self.note.pk]), reverse('mark_unread', args=[self.note.pk]),
                reverse('toggle_pin', args=[self.note.pk]), reverse('delete_notification', args=[self.note.pk]),
                reverse('mark_all_read')]

    def test_get_requests_never_change_anything(self):
        for user in (self.owner, self.admin):
            self.client.force_login(user)
            for url in self.actions():
                with self.subTest(user=user.email, url=url):
                    self.assertEqual(self.client.get(url).status_code, 405)
        self.assertTrue(Notification.objects.filter(pk=self.note.pk).exists())
        self.assertEqual(self.snapshot(), (False, False))

    def test_post_without_csrf_token_is_refused(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        for url in self.actions():
            with self.subTest(url=url):
                self.assertEqual(client.post(url).status_code, 403)
        self.assertTrue(Notification.objects.filter(pk=self.note.pk).exists())
        self.assertEqual(self.snapshot(), (False, False))

    def test_anonymous_requests_go_to_login_and_change_nothing(self):
        for url in self.actions():
            for method in ('get', 'post'):
                response = getattr(self.client, method)(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn('/accounts/login/', response['Location'])
        self.assertEqual(self.snapshot(), (False, False))

    def test_other_users_cannot_touch_someone_elses_notification(self):
        self.client.force_login(self.other)
        for name in ('mark_read', 'toggle_pin', 'delete_notification'):
            self.assertEqual(self.client.post(reverse(name, args=[self.note.pk])).status_code, 404)
        self.client.post(reverse('mark_all_read'))  # only affects the caller's own notifications
        self.assertEqual(self.snapshot(), (False, False))

    def test_existing_post_behaviour_is_unchanged(self):
        self.client.force_login(self.owner)
        self.client.post(reverse('mark_read', args=[self.note.pk]))
        self.assertEqual(self.snapshot(), (True, False))
        self.client.post(reverse('mark_unread', args=[self.note.pk]))
        self.client.post(reverse('toggle_pin', args=[self.note.pk]))
        self.assertEqual(self.snapshot(), (False, True))
        Notification.objects.create(user=self.owner, title='Second')
        self.client.post(reverse('mark_all_read'))
        self.assertFalse(Notification.objects.filter(user=self.owner, read=False).exists())
        response = self.client.post(reverse('delete_notification', args=[self.note.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Notification.objects.filter(pk=self.note.pk).exists())

    def test_admin_moderation_delete_still_works_via_post(self):
        self.client.force_login(self.admin)
        self.client.post(reverse('delete_notification', args=[self.note.pk]))
        self.assertFalse(Notification.objects.filter(pk=self.note.pk).exists())
