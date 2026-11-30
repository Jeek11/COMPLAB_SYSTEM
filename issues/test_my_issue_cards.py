"""Summary cards on the instructor's "My issue reports" (same partial as Manage issues)."""
from datetime import time

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from issues.models import Issue
from labs.models import Lab

User = get_user_model()


class MyIssueCardsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab = Lab.objects.create(name='Lab A', opening_time=time(7), closing_time=time(21))
        cls.admin = mk(email='mc-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ana = mk(email='mc-ana@x.test', password='pw-12345678', role='instructor', email_verified=True)
        cls.ben = mk(email='mc-ben@x.test', password='pw-12345678', role='instructor', email_verified=True)
        for status in ('open', 'open', 'assigned', 'resolved'):
            Issue.objects.create(lab=cls.lab, reported_by=cls.ana, title=f'Ana {status}', status=status)
        for status in ('open', 'in_progress', 'in_progress'):
            Issue.objects.create(lab=cls.lab, reported_by=cls.ben, title=f'Ben {status}', status=status)

    def cards(self, user, **params):
        self.client.force_login(user)
        response = self.client.get(reverse('my_issues'), params)
        self.assertEqual(response.status_code, 200)
        return response, {c['label']: c for c in response.context['summary_cards']}

    def test_five_cards_with_this_instructors_counts_only(self):
        response, cards = self.cards(self.ana)
        self.assertEqual({k: c['count'] for k, c in cards.items()},
                         {'Total reports': 4, 'Open': 2, 'Assigned': 1, 'In progress': 0, 'Resolved': 1})
        self.assertEqual(cards['Open']['pct'], 50)
        self.assertContains(response, '<div class="ld-metric-sub">All reports</div>')
        self.assertContains(response, '<div class="ld-metric-val">0</div>')  # zero shows "0"
        _, ben = self.cards(self.ben)
        self.assertEqual({k: c['count'] for k, c in ben.items()},
                         {'Total reports': 3, 'Open': 1, 'Assigned': 0, 'In progress': 2, 'Resolved': 0})

    def test_counts_ignore_the_status_filter_and_highlight_the_active_tab(self):
        response, cards = self.cards(self.ana, status='resolved')
        self.assertEqual(cards['Total reports']['count'], 4)
        self.assertEqual(cards['Open']['count'], 2)
        self.assertTrue(cards['Resolved']['active'])
        self.assertFalse(cards['Total reports']['active'])
        self.assertEqual(cards['Resolved']['url'], reverse('my_issues') + '?status=resolved')
        self.assertEqual(cards['Total reports']['url'], reverse('my_issues'))
        self.assertRegex(response.content.decode(),
                         r'class="ld-card ld-metric b-green is-active" href="[^"]*" aria-current="page"')
        self.assertEqual(len(response.context['issues']), 1)  # the table still filters

    def test_same_partial_as_manage_issues_which_still_renders(self):
        _, mine = self.cards(self.ana)
        self.client.force_login(self.admin)
        manage = self.client.get(reverse('issues'))
        self.assertContains(manage, '<nav class="ld-cards ld-metrics is-cards" aria-label="Issue status summary">')
        self.assertContains(manage, '<div class="ld-metric-sub">All issues</div>')
        self.assertEqual(len(manage.context['summary_cards']), 5)
        self.client.force_login(self.ana)
        page = self.client.get(reverse('my_issues'))
        self.assertContains(page, '<nav class="ld-cards ld-metrics is-cards" aria-label="My report status summary">')
        for border in ('b-blue', 'b-red', 'b-amber', 'b-purple', 'b-green'):
            self.assertContains(page, f'class="ld-card ld-metric {border}', count=1)
