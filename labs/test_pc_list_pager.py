"""PC Power Status — PC List: every filtered row is rendered (pages are shown
client-side by static/js/pc_list_pager.js), checkboxes always visible, the
query count does not grow with the number of PCs, and the bulk lifecycle
redirect keeps the list filters."""
import re

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from issues.models import Issue
from labs.models import InventoryItem, Lab, PC

User = get_user_model()


class PCListPagerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(email='pager-admin@x.test', password='pw-12345678',
                                             role='admin', email_verified=True)
        cls.lab = Lab.objects.create(name='Pager Lab A')
        cls.lab_b = Lab.objects.create(name='Pager Lab B')
        cls.student = User.objects.create_user(email='pager-student@x.test', password='pw-12345678',
                                               role='student', first_name='Ana', last_name='Cruz')

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse('pc_status')

    def make_pcs(self, count, start=0, lab=None):
        """PCs with the per-row data the list shows: some in use by a user,
        a linked system unit each, and an open issue on some."""
        lab = lab or self.lab
        pcs = []
        for i in range(start, start + count):
            in_use = i % 3 == 0
            pc = PC.objects.create(
                lab=lab, pc_id=f'PGR-{i:03d}', ip_address=f'10.{i // 250}.{i % 250}.{lab.pk % 250}',
                status='in_use' if in_use else 'online', current_user=self.student if in_use else None)
            InventoryItem.objects.create(lab=lab, name=f'Unit {i}', category='System unit', quantity=1,
                                         condition='good', asset_type='system_unit', asset_tag=f'SU-{lab.pk}-{i}',
                                         assigned_pc=pc)
            if i % 4 == 0:
                Issue.objects.create(lab=lab, pc=pc, title=f'Keyboard sticky {i}', status='open')
            pcs.append(pc)
        return pcs

    def test_checkbox_column_always_visible_and_pager_container_present(self):
        self.make_pcs(3)
        html = self.client.get(self.url).content.decode()
        self.assertNotIn(':not(.sel-active) .pc-select-col{display:none', html.replace(' ', ''))
        self.assertNotIn('sel-active', html.split('<div class="ld">')[0])         # no hide rule in page CSS
        self.assertIn('<th class="pc-select-col"><input type="checkbox" id="selectAllPCs"', html)
        self.assertEqual(html.count('class="pc-select-checkbox"'), 3)
        self.assertIn('js/pc_list_pager.js', html)
        self.assertIn('id="pcClearSelection"', html)
        self.assertNotIn('class="ld-pagination"', html)                       # old server pager markup gone

    def test_pager_markup_matches_user_management_style(self):
        self.make_pcs(3)
        html = self.client.get(self.url).content.decode()
        # Same classes as accounts/users.html (shared look in base.html); hidden until JS runs.
        self.assertIn('<div id="pcPager" class="um-pagination" hidden>', html)
        self.assertIn('<span id="pcPagerSummary" aria-live="polite">Showing 1 to 3 of 3 PCs</span>', html)
        self.assertIn('<nav class="um-page-btns" id="pcPageBtns" aria-label="PC list pages"></nav>', html)
        self.assertIn('#pcPager[hidden]{display:none !important;}', html)       # beats the shared display:flex
        select = html.split('<select id="pcPerPage" class="um-per-page"', 1)[1].split('</select>', 1)[0]
        self.assertEqual(re.findall(r'<option value="(\d+)">([^<]+)</option>', select),
                         [('10', '10 per page'), ('25', '25 per page'), ('50', '50 per page'), ('0', 'All')])
        self.assertNotIn('lp-bar', html)

    def test_row_number_column_after_checkbox(self):
        self.make_pcs(12)
        html = self.client.get(self.url).content.decode()
        self.assertIn('<th class="pc-select-col">', html)
        head = html.split('<table class="ld-table" id="pcTable">', 1)[1].split('</thead>', 1)[0]
        self.assertRegex(head, r'</th>\s*<th class="pc-num-col">#</th>\s*<th>PC ID</th>')
        # Without JS the server numbering already runs 1..N in list order.
        self.assertEqual(re.findall(r'<td class="pc-num-col">(\d+)</td>', html), [str(n) for n in range(1, 13)])

    def test_no_template_comment_text_leaks_onto_the_page(self):
        self.make_pcs(2)
        html = self.client.get(self.url).content.decode()
        self.assertNotIn('{#', html)
        self.assertNotIn('#}', html)
        self.assertNotIn('{% comment', html)
        self.assertNotIn('the server renders', html)

    def test_every_filtered_row_is_rendered_and_old_page_param_ignored(self):
        self.make_pcs(25)
        for params in ({}, {'page': '3'}, {'page': 'abc'}):
            with self.subTest(params=params):
                response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(response.context['pc_rows']), 25)
                self.assertEqual(response.content.decode().count('<tr data-pc="PGR-'), 25)
                self.assertNotIn('page_obj', response.context)

    def test_lab_filter_still_limits_the_rendered_rows(self):
        self.make_pcs(4)
        self.make_pcs(3, start=100, lab=self.lab_b)
        rows = self.client.get(self.url, {'lab': self.lab_b.pk}).context['pc_rows']
        self.assertEqual(sorted(pc.pc_id for pc in rows), ['PGR-100', 'PGR-101', 'PGR-102'])

    def test_summary_cards_still_cover_all_pcs(self):
        self.make_pcs(25)
        ctx = self.client.get(self.url).context
        self.assertEqual(ctx['in_use_count'] + ctx['available_count'] + ctx['blocked_count'] + ctx['offline_count'], 25)

    def test_query_count_does_not_grow_with_number_of_pcs(self):
        self.make_pcs(10)
        self.client.get(self.url)                                   # warm-up (caches, sessions)
        with CaptureQueriesContext(connection) as ten:
            self.assertEqual(len(self.client.get(self.url).context['pc_rows']), 10)
        self.make_pcs(30, start=10)
        with CaptureQueriesContext(connection) as forty:
            self.assertEqual(len(self.client.get(self.url).context['pc_rows']), 40)
        self.assertEqual(len(forty), len(ten),
                         'queries grew with the number of PCs:\n'
                         + '\n'.join(q['sql'][:160] for q in forty.captured_queries[len(ten):]))


class BulkLifecycleRedirectTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(email='pager-bulk@x.test', password='pw-12345678',
                                             role='admin', email_verified=True)
        cls.lab = Lab.objects.create(name='Bulk Redirect Lab')
        cls.pc = PC.objects.create(lab=cls.lab, pc_id='BR-01', ip_address='10.99.0.1', status='online')

    def setUp(self):
        self.client.force_login(self.admin)

    def post(self, **extra):
        data = {'action': 'deactivate', 'pc_ids': str(self.pc.pk), 'inactive': '', **extra}
        return self.client.post(reverse('pc_bulk_lifecycle'), data)

    def test_redirect_keeps_lab_status_search_and_inactive(self):
        response = self.post(inactive='1', lab=str(self.lab.pk), status='online', q='BR')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'],
                         f"{reverse('pc_status')}?inactive=1&lab={self.lab.pk}&status=online&q=BR")

    def test_redirect_drops_invalid_filters(self):
        response = self.post(lab='abc', status='nonsense', q='')
        self.assertEqual(response['Location'], reverse('pc_status'))
