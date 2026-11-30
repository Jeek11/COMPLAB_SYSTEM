"""Django's {# ... #} comment only works on one line: a {# left open on its
line is printed on the page as text. Use {% comment %} for longer notes."""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase


class TemplateCommentTests(SimpleTestCase):
    def test_every_short_comment_closes_on_its_own_line(self):
        root = Path(settings.BASE_DIR) / 'compulab' / 'templates'
        offenders = []
        for path in sorted(list(root.rglob('*.html')) + list(root.rglob('*.txt'))):
            if '.backup' in path.name or '_before_' in path.name:
                continue
            for n, line in enumerate(path.read_text(encoding='utf-8', errors='ignore').splitlines(), 1):
                if '{#' in re.sub(r'\{#.*?#\}', '', line):
                    offenders.append(f'{path.relative_to(root)}:{n}')
        self.assertEqual(offenders, [], 'multi-line {# #} comments render as text; use {% comment %}')
