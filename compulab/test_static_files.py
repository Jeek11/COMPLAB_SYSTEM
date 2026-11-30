"""WhiteNoise static-file serving (compulab/settings.py).

* DEBUG=False (start_compulab_fast.bat / Waitress): files are served from
  STATIC_ROOT, i.e. the `collectstatic` output.
* DEBUG=True: files are served straight from the source folders, so edits
  show up without running collectstatic (unchanged development behaviour).
* A missing file is a 404, never a 500.
* Media uploads are not exposed through /static/.
"""
import shutil
import tempfile
from pathlib import Path

from django.conf import settings
from django.test import Client, TestCase, override_settings


def _body(response):
    if getattr(response, 'streaming', False):
        return b''.join(response.streaming_content)
    return response.content


class WhiteNoiseServingTests(TestCase):
    def setUp(self):
        if 'whitenoise.middleware.WhiteNoiseMiddleware' not in settings.MIDDLEWARE:
            self.skipTest('whitenoise is not installed in this environment')
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / 'css').mkdir()
        (self.root / 'css' / 'probe.css').write_text('body{color:red}', encoding='utf-8')

    def test_production_mode_serves_collected_files(self):
        with override_settings(DEBUG=False, STATIC_ROOT=str(self.root)):
            response = Client().get('/static/css/probe.css')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(_body(response), b'body{color:red}')

    def test_production_mode_missing_file_is_404(self):
        with override_settings(DEBUG=False, STATIC_ROOT=str(self.root)):
            self.assertEqual(Client().get('/static/css/does-not-exist.css').status_code, 404)

    def test_development_mode_serves_current_source_files(self):
        source = Path(settings.BASE_DIR) / 'static' / 'js' / 'dashboard.js'
        with override_settings(DEBUG=True, STATIC_ROOT=str(self.root)):
            response = Client().get('/static/js/dashboard.js')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(_body(response), source.read_bytes())

    def test_media_uploads_are_not_served_as_static(self):
        with override_settings(DEBUG=False, STATIC_ROOT=str(self.root)):
            self.assertEqual(Client().get('/static/avatars/anything.png').status_code, 404)
