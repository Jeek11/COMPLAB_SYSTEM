"""DEBUG=False readiness checks (the active settings still say DEBUG=True).

Everything here runs against the separate test database with DEBUG=False
forced by override_settings, using the real collectstatic output (built
into a temporary folder) and, for one group, a real Waitress HTTP server
like start_compulab_fast.bat uses.
"""
import re
import shutil
import tempfile
import threading
import urllib.error
import urllib.request

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.handlers.wsgi import WSGIHandler
from django.core.management import call_command
from django.http import HttpResponse
from django.test import Client, TestCase, override_settings
from django.urls import include, path

User = get_user_model()
HOST = '127.0.0.1:8000'  # in ALLOWED_HOSTS
ASSET_RE = re.compile(r'(?:href|src)="(/static/[^"?#]+)')


def _boom(request):
    raise RuntimeError('boom-internal-detail')


# URLconf for the 500 test: the real project URLs plus one view that crashes.
urlpatterns = [path('__test_boom__/', _boom), path('', include('compulab.urls'))]


def _body(response):
    if getattr(response, 'streaming', False):
        return b''.join(response.streaming_content)
    return response.content


class _CollectedStaticMixin:
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.static_root = tempfile.mkdtemp()
        with override_settings(STATIC_ROOT=cls.static_root):
            call_command('collectstatic', interactive=False, verbosity=0)
        cls._prod = override_settings(DEBUG=False, STATIC_ROOT=cls.static_root)
        cls._prod.enable()

    @classmethod
    def tearDownClass(cls):
        cls._prod.disable()
        shutil.rmtree(cls.static_root, ignore_errors=True)
        super().tearDownClass()


class DebugFalseClientTests(_CollectedStaticMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            email='dbg-admin@example.test', password='Str0ng-pass-1', role='admin', email_verified=True)
        cls.unverified = User.objects.create_user(
            email='dbg-new@example.test', password='Str0ng-pass-2', role='instructor', email_verified=False)
        cls.instructor = User.objects.create_user(
            email='dbg-inst@example.test', password='Str0ng-pass-3', role='instructor', email_verified=True)

    def setUp(self):
        self.assertFalse(settings.DEBUG)
        self.client = Client(enforce_csrf_checks=True, HTTP_HOST=HOST)

    def _assets_ok(self, html):
        assets = sorted(set(ASSET_RE.findall(html)))
        self.assertTrue(assets, 'page should reference static assets')
        for url in assets:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
            _body(response)
        return assets

    def _login(self, email, password):
        page = self.client.get('/accounts/login/')
        token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page.content.decode()).group(1)
        return self.client.post('/accounts/login/', {
            'username': email, 'password': password, 'csrfmiddlewaretoken': token})

    def test_login_page_and_all_its_static_assets_load(self):
        response = self.client.get('/accounts/login/')
        self.assertEqual(response.status_code, 200)
        self._assets_ok(response.content.decode())

    def test_login_dashboard_and_logout_flow(self):
        response = self._login('dbg-admin@example.test', 'Str0ng-pass-1')
        self.assertEqual(response.status_code, 302)
        dashboard = self.client.get('/', follow=True)
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(dashboard.request['PATH_INFO'], '/labs/')
        self._assets_ok(dashboard.content.decode())
        token = self.client.cookies['csrftoken'].value
        response = self.client.post('/accounts/logout/', {'csrfmiddlewaretoken': token})
        self.assertEqual(response.status_code, 302)
        after = self.client.get('/labs/')
        self.assertEqual(after.status_code, 302)
        self.assertIn('/accounts/login/', after['Location'])

    def test_login_rejections_still_work(self):
        self.assertEqual(self._login('dbg-admin@example.test', 'wrong').status_code, 200)
        unverified = self._login('dbg-new@example.test', 'Str0ng-pass-2')
        self.assertContains(unverified, 'verify your email')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_post_without_csrf_token_is_refused(self):
        response = self.client.post('/accounts/login/', {'username': 'x', 'password': 'y'})
        self.assertEqual(response.status_code, 403)

    def test_404_and_403_pages_do_not_leak_debug_information(self):
        missing = self.client.get('/no-such-page/')
        self.assertEqual(missing.status_code, 404)
        self.assertNotContains(missing, 'URLconf', status_code=404)
        self._login('dbg-inst@example.test', 'Str0ng-pass-3')
        forbidden = self.client.get('/accounts/users/')
        self.assertEqual(forbidden.status_code, 403)
        self.assertNotContains(forbidden, 'Traceback', status_code=403)

    @override_settings(ROOT_URLCONF=__name__)
    def test_500_page_hides_the_error_details(self):
        client = Client(raise_request_exception=False, HTTP_HOST=HOST)
        response = client.get('/__test_boom__/')
        self.assertEqual(response.status_code, 500)
        body = response.content.decode()
        for leak in ('boom-internal-detail', 'Traceback', settings.SECRET_KEY, 'DATABASES'):
            self.assertNotIn(leak, body)

    def test_unknown_host_is_refused(self):
        self.assertEqual(Client(HTTP_HOST='evil.example.com').get('/accounts/login/').status_code, 400)

    def test_media_folder_is_not_publicly_served(self):
        # With DEBUG=True, compulab/urls.py serves all of MEDIA_ROOT without
        # login (e.g. media/activity_log_backups/*.xlsx). With DEBUG=False
        # only the protected avatar route remains.
        # Activity-log archives now sit behind an Admin-only route: anonymous
        # visitors are sent to the login page and never receive the file.
        response = self.client.get('/media/activity_log_backups/activity_log_2026-07-17.xlsx')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response['Location'])
        self.assertEqual(self.client.get('/media/anything-else.txt').status_code, 404)


class DebugFalseWaitressServerTests(_CollectedStaticMixin, TestCase):
    """The same WSGI application start_compulab_fast.bat runs, served by a
    real Waitress HTTP server on a random local port."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from waitress.server import create_server
        cls.server = create_server(WSGIHandler(), host='127.0.0.1', port=0, threads=2)
        cls.base = f'http://127.0.0.1:{cls.server.effective_port}'
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()
        cls.thread.join(timeout=5)
        super().tearDownClass()

    def fetch(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=10) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

    def test_login_page_and_static_assets_over_real_http(self):
        status, _headers, body = self.fetch('/accounts/login/')
        self.assertEqual(status, 200)
        assets = sorted(set(ASSET_RE.findall(body.decode())))
        self.assertTrue(assets)
        for url in assets:
            status, headers, _ = self.fetch(url)
            self.assertEqual(status, 200, url)
            if url.endswith('.css'):
                self.assertIn('text/css', headers['Content-Type'])

    def test_missing_static_and_unknown_page_are_404_over_real_http(self):
        self.assertEqual(self.fetch('/static/css/definitely-missing.css')[0], 404)
        status, _headers, body = self.fetch('/no-such-page/')
        self.assertEqual(status, 404)
        self.assertNotIn(b'URLconf', body)
