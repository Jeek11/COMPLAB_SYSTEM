"""Page transitions (UI only): view-transition CSS, the top loading bar, and
speculation-rules prefetch that never touches actions, logout or files."""
import json
import re
from datetime import time

from django.contrib.auth import get_user_model
from django.template.loader import get_template
from django.test import TestCase, override_settings
from django.urls import reverse

from labs.models import Lab

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


def speculation_rules(html):
    m = re.search(r'<script type="speculationrules">(.*?)</script>', html, re.S)
    return json.loads(m.group(1)) if m else None


@override_settings(DEBUG=False, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class PageTransitionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Lab T', opening_time=time(7), closing_time=time(21))
        cls.admin = User.objects.create_user(email='pt-admin@x.test', password='pw-12345678', role='admin',
                                             email_verified=True)
        cls.ic = User.objects.create_user(email='pt-ic@x.test', password='pw-12345678', role='incharge',
                                          assigned_lab=cls.lab, email_verified=True)
        cls.inst = User.objects.create_user(email='pt-inst@x.test', password='pw-12345678', role='instructor',
                                            email_verified=True)

    def page(self, user, name='home_redirect'):
        self.client.force_login(user)
        r = self.client.get(reverse('inventory') if user.role != 'instructor' else reverse('my_issues'))
        self.assertEqual(r.status_code, 200)
        return r.content.decode()

    def test_app_pages_have_transitions_bar_and_prefetch(self):
        for user in (self.admin, self.ic, self.inst):
            html = self.page(user)
            self.assertIn('@view-transition { navigation: auto; }', html)
            for name in ('sidebar', 'topbar', 'main', 'footer'):
                self.assertEqual(html.count(f'view-transition-name: {name};'), 1, name)   # one element per name
            self.assertIn('prefers-reduced-motion: reduce', html)
            self.assertEqual(html.count('id="navProgress"'), 1)
            self.assertIn("navigation.addEventListener('navigate'", html)
            self.assertIn("addEventListener('pageshow', reset)", html)
            self.assertIn('html[data-theme="light"] { background-color: #f2f5f7;', html)   # no white flash
            self.assertIsNotNone(speculation_rules(html), user.role)

    def test_prefetch_rule_excludes_actions_logout_and_files(self):
        rule = speculation_rules(self.page(self.admin))['prefetch'][0]
        self.assertEqual(rule['eagerness'], 'moderate')
        self.assertNotIn('prerender', speculation_rules(self.page(self.admin)))
        excluded = ' '.join(c['not']['selector_matches'] for c in rule['where']['and'] if 'not' in c)
        for word in ('logout', 'delete', 'export', 'download', 'pdf', 'excel', 'xlsx', 'toggle', 'mark',
                     'open_notification', '/open/', 'approve', 'decline', 'resolve', 'archive', 'restore',
                     'unlock', 'shutdown', 'restart', 'lock', 'force', 'bulk', 'format=', 'refresh'):
            self.assertIn(f"[href*='{word}' i]", excluded, word)
        for selector in ('.js-modal-link', "[rel~='nofollow']", '[download]', "[target='_blank']"):
            self.assertIn(selector, excluded)

    def test_modal_responses_do_not_repeat_the_page_pieces(self):
        self.client.force_login(self.admin)
        body = self.client.get(reverse('inventory_create'), **MODAL).content.decode()
        self.assertNotIn('navProgress', body)
        self.assertNotIn('speculationrules', body)
        self.assertNotIn('@view-transition', body)

    def test_auth_pages_fade_without_shell_names(self):
        html = self.client.get(reverse('login')).content.decode()
        self.assertIn('@view-transition { navigation: auto; }', html)
        self.assertNotIn('view-transition-name: sidebar', html)
        self.assertIn('id="navProgress"', html)
        self.assertIsNone(speculation_rules(html))

    def test_error_pages_fade_and_keep_their_wording(self):
        r = self.client.get('/no-such-page-xyz/')
        self.assertEqual(r.status_code, 404)
        self.assertContains(r, 'Not Found', status_code=404)
        self.assertContains(r, '@view-transition', status_code=404)
        self.client.force_login(self.inst)
        r = self.client.get(reverse('users'))
        self.assertEqual(r.status_code, 403)
        self.assertContains(r, '403 Forbidden', status_code=403)
        self.assertContains(r, '@view-transition', status_code=403)
        html = get_template('500.html').render({})
        self.assertIn('Server Error (500)', html)
        self.assertIn('@view-transition', html)
