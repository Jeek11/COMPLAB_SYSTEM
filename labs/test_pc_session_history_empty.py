"""PC Activity Log -> Session History: Session Details stays a closed modal,
one clear empty state, no redundant footer, and Delete PC Logs only when the
PC has saved logs."""
import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from labs.models import PC, Lab, PCActivityLog


class SessionHistoryEmptyStateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.admin = User.objects.create_user(email='sh-admin@example.test', password='pw-12345678', role='admin')
        cls.lab = Lab.objects.create(name='Lab 01')
        cls.busy = PC.objects.create(pc_id='PC 01', lab=cls.lab)
        cls.empty = PC.objects.create(pc_id='PC 03', lab=cls.lab)
        cls.base = timezone.localtime() - timedelta(hours=3)
        # three sessions on PC 01 (gaps > 2 minutes split them), different apps each
        for minute, title in ((0, 'Chrome'), (1, 'Chrome'), (10, 'Word'), (11, 'Word'), (20, 'VS Code'), (21, 'VS Code')):
            row = PCActivityLog.objects.create(pc=cls.busy, window_title=title)
            PCActivityLog.objects.filter(pk=row.pk).update(captured_at=cls.base + timedelta(minutes=minute))

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse('pc_activity_log')

    def page(self, pc, **params):
        r = self.client.get(self.url, {'detail_pc': pc.pk, **params})
        self.assertEqual(r.status_code, 200)
        return r, r.content.decode()

    def delete_button(self, html):
        form = html[html.index('class="pal-delete-form"'):]
        return re.search(r'<button type="submit"[^>]*>', form).group(0)

    def test_closed_dialog_cannot_be_laid_out(self):
        css = self.page(self.empty)[1]
        self.assertIn('dialog.pal-modal:not([open]){display:none;}', css)
        shared = re.search(r'\.std-modal, \.pal-modal\{[^}]*\}', css).group(0)
        self.assertNotIn('display', shared)                       # no unconditional display on the dialog
        self.assertIsNone(re.search(r'<dialog id="palSessionModal"[^>]*\bopen\b', css))

    def test_pc_without_any_logs(self):
        r, html = self.page(self.empty)
        self.assertIn('No sessions recorded for PC 03 yet.', html)
        self.assertNotIn('No entries', html)
        self.assertNotIn('class="pal-pagination"', html)
        self.assertNotIn('No sessions match these filters', html)
        self.assertIn('disabled', self.delete_button(html))
        self.assertFalse(r.context['opened_pc_has_logs'])

    def test_date_with_no_matches(self):
        day = (self.base - timedelta(days=5)).date()
        r, html = self.page(self.busy, day=day.isoformat())
        self.assertIn(f'No sessions found for PC 01 on {day.strftime("%b")} {day.day}, {day.year}.', html)
        self.assertNotIn('No entries', html)
        self.assertNotIn('class="pal-pagination"', html)
        button = self.delete_button(html)
        self.assertNotIn('disabled', button)                      # the PC has logs (other dates)
        # deletion stays scoped to this PC and the chosen date
        self.assertIn(f'name="pc" value="{self.busy.pk}"', html)
        self.assertIn(f'name="day" value="{day.isoformat()}"', html)

        r, html = self.page(self.empty, day=day.isoformat())
        self.assertIn(f'No sessions found for PC 03 on {day.strftime("%b")} {day.day}, {day.year}.', html)
        self.assertIn('disabled', self.delete_button(html))

    def test_pc_with_sessions_opens_the_chosen_session(self):
        r, html = self.page(self.busy)
        self.assertEqual(r.context['total_entries'], 3)
        self.assertIn('Showing 1 to 3 of 3 sessions', html)
        self.assertNotIn('disabled', self.delete_button(html))
        self.assertIsNone(re.search(r'<dialog id="palSessionModal"[^>]*open', html))  # closed on load
        keys = [row['session_key'] for row in r.context['timeline']]
        self.assertEqual(len(set(keys)), 3)
        apps = {}
        for key in keys:
            r, html = self.page(self.busy, session=key)
            selected = r.context['selected_session']
            self.assertEqual(selected['key'], key)
            self.assertIn('class="pal-modal-grid"', html)
            apps[key] = {b['app'] if isinstance(b, dict) and 'app' in b else str(b) for b in selected['blocks']}
        self.assertEqual(len({frozenset(v) for v in apps.values()}), 3)   # each View shows its own session
