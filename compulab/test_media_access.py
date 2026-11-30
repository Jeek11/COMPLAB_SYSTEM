"""Media files are only reachable through authenticated, role-checked routes,
whatever the DEBUG setting (production currently runs with DEBUG=True)."""
import shutil
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import clear_url_caches

User = get_user_model()
BACKUP = '/media/activity_log_backups/activity_log_2026-07-17.xlsx'


class MediaAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            email='media-admin@example.test', password='x', role='admin', email_verified=True)
        cls.incharge = User.objects.create_user(
            email='media-inch@example.test', password='x', role='incharge', email_verified=True)
        cls.instructor = User.objects.create_user(
            email='media-inst@example.test', password='x', role='instructor', email_verified=True)

    def setUp(self):
        self.media = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        (self.media / 'activity_log_backups').mkdir()
        (self.media / 'activity_log_backups' / 'activity_log_2026-07-17.xlsx').write_bytes(b'PK-fake-xlsx')
        (self.media / 'activity_log_backups' / 'notes.txt').write_text('not an export')
        (self.media / 'secret.txt').write_text('top secret')

    def get(self, url, user=None, debug=False):
        with override_settings(MEDIA_ROOT=str(self.media), DEBUG=debug):
            clear_url_caches()
            self.client.logout()
            if user:
                self.client.force_login(user)
            response = self.client.get(url)
            body = b''.join(response.streaming_content) if getattr(response, 'streaming', False) else response.content
        clear_url_caches()
        return response.status_code, body

    def test_backups_need_admin_in_both_debug_modes(self):
        for debug in (True, False):
            with self.subTest(debug=debug):
                status, _ = self.get(BACKUP, debug=debug)
                self.assertEqual(status, 302)  # anonymous -> login page
                for user in (self.incharge, self.instructor):
                    self.assertEqual(self.get(BACKUP, user, debug)[0], 403)
                status, body = self.get(BACKUP, self.admin, debug)
                self.assertEqual((status, body), (200, b'PK-fake-xlsx'))

    def test_only_xlsx_archives_inside_the_folder_are_served(self):
        self.assertEqual(self.get('/media/activity_log_backups/notes.txt', self.admin)[0], 404)
        self.assertEqual(self.get('/media/activity_log_backups/..%2Fsecret.txt', self.admin)[0], 404)
        self.assertEqual(self.get('/media/activity_log_backups/missing.xlsx', self.admin)[0], 404)

    def test_no_other_media_path_is_public_even_with_debug_on(self):
        for user in (None, self.admin):
            self.assertEqual(self.get('/media/secret.txt', user, debug=True)[0], 404)
