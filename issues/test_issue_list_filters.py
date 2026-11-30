"""Manage issues page (/issues/): sidebar access, summary cards, the five
filters, pagination, and role/lab scoping. Everything is checked server-side."""
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from issues.models import Issue
from labs.models import Lab, PC

User = get_user_model()


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class ManageIssuesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab_a = Lab.objects.create(name='Lab A', opening_time=time(7), closing_time=time(21))
        cls.lab_b = Lab.objects.create(name='Lab B', opening_time=time(7), closing_time=time(21))
        mk = User.objects.create_user
        cls.admin = mk(email='if-admin@x.test', password='pw-12345678', role='admin', email_verified=True,
                       first_name='Ada', last_name='Admin')
        cls.inch_a = mk(email='if-ia@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab_a,
                        email_verified=True, first_name='Ian', last_name='Charge')
        cls.inch_b = mk(email='if-ib@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab_b,
                        email_verified=True, first_name='Bea', last_name='Charge')
        cls.inst = mk(email='if-in@x.test', password='pw-12345678', role='instructor', email_verified=True,
                      first_name='Juan', last_name='Dela Cruz')
        cls.inst2 = mk(email='if-in2@x.test', password='pw-12345678', role='instructor', email_verified=True,
                       first_name='Maria', last_name='Santos')
        cls.pc = PC.objects.create(lab=cls.lab_a, pc_id='A-07', status='online')

        def issue(title, lab, by, **kw):
            return Issue.objects.create(title=title, lab=lab, reported_by=by, **kw)
        cls.i_inst = issue('Monitor flickers', cls.lab_a, cls.inst, pc=cls.pc, priority='high', issue_type='hardware')
        cls.i_inst2 = issue('No internet', cls.lab_a, cls.inst2, priority='low', issue_type='network',
                            status='in_progress')
        cls.i_inch = issue('Aircon leaking', cls.lab_a, cls.inch_a, issue_type='facility')
        cls.i_admin = issue('Projector dead', cls.lab_a, cls.admin, status='resolved')
        cls.i_b = issue('Lab B keyboard', cls.lab_b, cls.inch_b, description='keys stuck')
        cls.i_b_inst = issue('Lab B mouse', cls.lab_b, cls.inst2, status='assigned')
        Issue.objects.filter(pk=cls.i_inst2.pk).update(created_at=timezone.now() - timedelta(days=10))
        cls.all_pks = {i.pk for i in (cls.i_inst, cls.i_inst2, cls.i_inch, cls.i_admin, cls.i_b, cls.i_b_inst)}
        cls.lab_a_pks = {cls.i_inst.pk, cls.i_inst2.pk, cls.i_inch.pk, cls.i_admin.pk}

    def get(self, user, **params):
        self.client.force_login(user)
        response = self.client.get(reverse('issues'), params)
        self.assertEqual(response.status_code, 200, params)
        return response

    def pks(self, response):
        return {i.pk for i in response.context['issues']}

    def cards(self, response):
        return {c['label']: c for c in response.context['summary_cards']}

    def bulk(self, n, **kw):
        Issue.objects.bulk_create([
            Issue(title=f'Bulk {i}', lab=self.lab_a, reported_by=self.inst, **kw) for i in range(n)])

    # ---------------------------------------------------------- sidebar / access
    def test_admin_issues_management_is_inside_inventory_reported_issues(self):
        response = self.get(self.admin)
        self.assertContains(response, '<h1>Reported issues</h1>', html=True)
        self.assertContains(response, 'aria-label="Inventory"')
        self.assertContains(response, 'name="report_type"')
        self.assertContains(response, 'href="/issues/"')
        self.assertNotContains(response, 'Equipment reports</a>')
        self.assertNotContains(response, '<span class="nav-label">Manage issues</span>', html=True)
        self.assertContains(response, '<span class="nav-label">Inventory</span>', html=True)

    def test_incharge_sees_reported_issues_under_inventory_instructor_cannot_manage(self):
        response = self.get(self.inch_a)
        self.assertContains(response, 'name="report_type"')
        self.assertNotContains(response, '<span class="nav-label">Manage issues</span>', html=True)
        self.client.force_login(self.inst)
        self.assertNotContains(self.client.get(reverse('instructor_dashboard')), 'href="/issues/"')
        self.assertEqual(self.client.get(reverse('issues')).status_code, 403)

    def test_inventory_reported_issues_opens_full_management_view(self):
        self.client.force_login(self.admin)
        inventory_page = self.client.get(reverse('inventory'))
        self.assertContains(inventory_page, 'href="/issues/"')
        self.assertNotContains(inventory_page, '<span class="nav-label">Manage issues</span>', html=True)
        all_reports = self.client.get(reverse('issues'))
        self.assertEqual({issue.pk for issue in all_reports.context['issues']}, self.all_pks)
        self.assertContains(all_reports, 'name="equipment_type"')
        self.assertContains(all_reports, 'All reports')
        self.assertNotContains(all_reports, 'Equipment reports</a>')
        self.assertContains(all_reports, reverse('issue_create'))
        self.assertContains(all_reports, reverse('issues_export'))

    def test_old_equipment_reports_link_redirects_to_unified_filter(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('equipment_issues'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/issues/?report_type=equipment')
        followed = self.client.get(response.url)
        self.assertEqual(followed.status_code, 200)
        self.assertContains(followed, 'Reported issues')

    def test_sidebar_badge_counts_only_the_users_scope(self):
        self.assertEqual(self.get(self.admin).context['open_issues_count'], 3)
        self.assertEqual(self.get(self.inch_a).context['open_issues_count'], 2)

    # ---------------------------------------------------------- summary cards
    def test_summary_cards_count_authorized_records(self):
        admin = {k: c['count'] for k, c in self.cards(self.get(self.admin)).items()}
        self.assertEqual(admin, {'Total Issues': 6, 'Open': 3, 'Assigned': 1, 'In Progress': 1, 'Resolved': 1})
        inch = {k: c['count'] for k, c in self.cards(self.get(self.inch_a)).items()}
        self.assertEqual(inch, {'Total Issues': 4, 'Open': 2, 'Assigned': 0, 'In Progress': 1, 'Resolved': 1})

    def test_summary_cards_ignore_table_filters_and_pagination(self):
        self.bulk(15)
        expected = {'Total Issues': 21, 'Open': 18, 'Assigned': 1, 'In Progress': 1, 'Resolved': 1}
        for params in ({}, {'status': 'resolved'}, {'lab': self.lab_b.pk}, {'page': 2}, {'per_page': 50}):
            got = {k: c['count'] for k, c in self.cards(self.get(self.admin, **params)).items()}
            self.assertEqual(got, expected, params)

    def test_status_cards_apply_status_and_keep_other_filters(self):
        response = self.get(self.admin, lab=self.lab_a.pk, priority='high', per_page=25, page=2, status='resolved')
        cards = self.cards(response)
        open_url = cards['Open']['url']
        self.assertIn('status=open', open_url)
        self.assertIn(f'lab={self.lab_a.pk}', open_url)
        self.assertIn('priority=high', open_url)
        self.assertIn('per_page=25', open_url)
        self.assertNotIn('page=2', open_url.replace('per_page', ''))  # back to page 1
        total_url = cards['Total Issues']['url']
        self.assertNotIn('status=', total_url)  # Total clears only the status filter
        self.assertIn('priority=high', total_url)
        self.assertTrue(cards['Resolved']['active'])
        self.assertFalse(cards['Open']['active'])
        html = response.content.decode()
        self.assertEqual(html.count(' is-active" href='), 1)  # only the selected card
        self.assertRegex(html, r'class="ld-card ld-metric b-green is-active" href="[^"]*" aria-current="page"')
        # following the card link applies that status
        self.client.force_login(self.admin)
        followed = self.client.get(open_url)
        self.assertEqual(self.pks(followed), {self.i_inst.pk})

    def test_summary_card_percentages_and_design(self):
        response = self.get(self.admin)
        pct = {k: c.get('pct') for k, c in self.cards(response).items()}
        # 3/6, 1/6, 1/6, 1/6 of the 6 authorized issues, rounded to whole numbers
        self.assertEqual(pct, {'Total Issues': None, 'Open': 50, 'Assigned': 17, 'In Progress': 17, 'Resolved': 17})
        self.assertContains(response, '<div class="ld-metric-sub">50% of total</div>')
        self.assertContains(response, '<div class="ld-metric-sub">All issues</div>')
        for border in ('b-blue', 'b-red', 'b-amber', 'b-purple', 'b-green'):
            self.assertContains(response, f'class="ld-card ld-metric {border}', count=1)
        # no issues at all -> 0%, never a division error
        lab_c = Lab.objects.create(name='Lab C', opening_time=time(7), closing_time=time(21))
        empty_incharge = User.objects.create_user(email='if-ic@x.test', password='pw-12345678', role='incharge',
                                                  assigned_lab=lab_c, email_verified=True)
        cards = self.cards(self.get(empty_incharge))
        self.assertEqual(cards['Total Issues']['count'], 0)
        self.assertTrue(all(c['pct'] == 0 for k, c in cards.items() if k != 'Total Issues'))

    def test_total_card_is_active_without_a_status(self):
        cards = self.cards(self.get(self.admin))
        self.assertTrue(cards['Total Issues']['active'])
        self.assertEqual(sum(c['active'] for c in cards.values()), 1)

    # ---------------------------------------------------------- filters
    def test_each_filter_on_its_own(self):
        self.assertEqual(self.pks(self.get(self.admin, reporter=self.inst2.pk)), {self.i_inst2.pk, self.i_b_inst.pk})
        self.assertEqual(self.pks(self.get(self.admin, status='in_progress')), {self.i_inst2.pk})
        self.assertEqual(self.pks(self.get(self.admin, status='assigned')), {self.i_b_inst.pk})
        self.assertEqual(self.pks(self.get(self.admin, priority='high')), {self.i_inst.pk})
        self.assertEqual(self.pks(self.get(self.admin, issue_type='facility')), {self.i_inch.pk})
        self.assertEqual(self.pks(self.get(self.admin, lab=self.lab_b.pk)), {self.i_b.pk, self.i_b_inst.pk})

    def test_unified_report_type_filters(self):
        # No linked Inventory assets in these fixtures: PC vs general issues.
        self.assertEqual(self.pks(self.get(self.admin, report_type='pc')), {self.i_inst.pk})
        self.assertEqual(self.pks(self.get(self.admin, report_type='equipment')), set())
        self.assertEqual(self.pks(self.get(self.admin, report_type='general')),
                         self.all_pks - {self.i_inst.pk})
        self.assertContains(self.get(self.admin, report_type='pc'),
                            '<option value="pc" selected>PC Issue</option>')

    def test_unified_equipment_type_filter_does_not_leak_unlinked_reports(self):
        self.assertEqual(self.pks(self.get(self.admin, equipment_type='monitor')), set())
        self.assertEqual(self.pks(self.get(self.inch_a, equipment_type='monitor')), set())
        self.assertContains(self.get(self.admin), 'name="equipment_type"')
        self.assertNotContains(self.get(self.admin), 'Equipment reports</a>')

    def test_filters_combine_and_keep_their_selected_values(self):
        response = self.get(self.admin, reporter=self.inst2.pk, lab=self.lab_b.pk, status='assigned')
        self.assertEqual(self.pks(response), {self.i_b_inst.pk})
        # Reporter is still honoured from the URL (and carried in card/page
        # links and the rows-per-page form) but has no dropdown since the
        # Nov 20 toolbar redesign (see test_toolbar_has_exactly_the_five_filters_in_order).
        self.assertNotContains(response, f'<option value="{self.inst2.pk}" selected>')
        self.assertContains(response, f'<option value="{self.lab_b.pk}" selected>Lab B</option>')
        self.assertContains(response, '<option value="assigned" selected>Assigned</option>')

    def test_toolbar_has_exactly_the_five_filters_in_order(self):
        # Toolbar since the Nov 20 redesign: Report type, Equipment Type,
        # Status, Type, Lab (Lab hidden for a lab-locked In-Charge). Reporter
        # and Priority left the toolbar; they still work from the URL.
        html = self.get(self.admin).content.decode()
        names = ['name="report_type"', 'name="equipment_type"', 'name="status"', 'name="issue_type"', 'name="lab"']
        positions = [html.index(n) for n in names]
        self.assertEqual(positions, sorted(positions))
        for removed in ('name="q"', 'name="reporter_role"', 'name="date_from"', 'name="date_to"',
                        'name="reporter"', 'name="priority"'):
            self.assertNotIn(removed, html)
        for default in ('>All reports<', '>All equipment types<', '>All<', '>All labs<'):
            self.assertIn(default, html)
        self.assertNotIn('name="lab"', self.get(self.inch_a).content.decode())

    def test_removed_filters_are_ignored(self):
        old = {'q': 'Monitor', 'reporter_role': 'admin', 'date_from': '2000-01-01', 'date_to': '2000-01-02'}
        response = self.get(self.admin, **old)
        self.assertEqual(self.pks(response), self.all_pks)
        self.assertFalse(response.context['has_filters'])
        self.assertNotIn('reporter_role', response.context['page_url_prefix'])
        self.assertNotIn('q=', response.context['page_url_prefix'])

    def test_clear_filters_resets_the_five_filters_and_keeps_page_size(self):
        response = self.get(self.admin, status='open', lab=self.lab_a.pk, per_page=25, page=2)
        self.assertEqual(response.context['clear_url'], '/issues/?per_page=25')
        self.assertEqual(self.get(self.admin, status='open').context['clear_url'], '/issues/')

    # ---------------------------------------------------------- pagination
    def test_default_page_size_range_text_and_links_keep_filters(self):
        self.bulk(30, priority='low')
        response = self.get(self.admin, priority='low', lab=self.lab_a.pk)
        self.assertEqual(response.context['per_page'], 10)
        self.assertEqual(len(response.context['issues']), 10)
        self.assertContains(response, 'Showing 1&ndash;10 of 31 issues')
        self.assertContains(response, f'href="/issues/?priority=low&amp;lab={self.lab_a.pk}&amp;page=2"')
        page4 = self.get(self.admin, priority='low', lab=self.lab_a.pk, page=4)
        self.assertContains(page4, 'Showing 31&ndash;31 of 31 issues')
        self.assertContains(page4, '<span class="um-page-btn disabled" aria-disabled="true" title="Next page">')

    def test_page_size_options_preserve_filters_and_reset_page(self):
        self.bulk(30)
        response = self.get(self.admin, per_page=25, status='open', page=2)
        self.assertEqual(response.context['per_page'], 25)
        self.assertEqual(len(response.context['issues']), 8)  # 33 open -> page 2 of 25
        self.assertContains(response, 'href="/issues/?status=open&amp;per_page=25&amp;page=1"')
        # the rows-per-page form carries the filters but not the page
        self.assertContains(response, '<input type="hidden" name="status" value="open">')
        form = response.content.decode().split('name="per_page" class="um-per-page"')[0].rsplit('<form', 1)[1]
        self.assertNotIn('name="page"', form)
        for bad in ('7', 'abc', '1000'):
            self.assertEqual(self.get(self.admin, per_page=bad).context['per_page'], 10)

    def test_long_ranges_use_ellipses_and_ordering_is_stable(self):
        self.bulk(60)
        response = self.get(self.admin)  # page 1 of 7 -> 1 2 … 7
        ellipsis = response.context['ellipsis']
        self.assertEqual(response.context['page_range'], [1, 2, ellipsis, 7])
        self.assertContains(response, '&hellip;')
        self.assertContains(self.get(self.admin, page=4), 'aria-current="page" aria-label="Page 4"')
        seen = []
        for page in range(1, 8):
            seen += [i.pk for i in self.get(self.admin, page=page).context['issues']]
        self.assertEqual(len(seen), 66)
        self.assertEqual(len(set(seen)), 66)  # no row repeated or skipped across pages
        issues = Issue.objects.in_bulk(seen)
        keys = [(issues[pk].created_at, pk) for pk in seen]
        self.assertEqual(keys, sorted(keys, reverse=True))

    def test_invalid_pages_and_empty_results(self):
        for page in ('abc', '999', '-1', '0'):
            self.assertTrue(self.pks(self.get(self.admin, page=page)))
        response = self.get(self.admin, status='assigned', lab=self.lab_a.pk)
        self.assertEqual(self.pks(response), set())
        self.assertContains(response, 'Showing 0 of 0 issues')
        self.assertContains(response, 'No issues match these filters.')
        self.assertContains(response, 'class="um-page-btns"')  # controls stay visible
        self.assertContains(response, 'title="Previous page">&lsaquo;</span>')
        self.assertContains(response, 'title="Next page">&rsaquo;</span>')

    def test_single_page_still_shows_disabled_controls(self):
        response = self.get(self.admin)
        self.assertContains(response, 'Showing 1&ndash;6 of 6 issues')
        self.assertContains(response, '<span class="um-page-btn disabled" aria-disabled="true" title="Previous page">')
        self.assertContains(response, '<span class="um-page-btn active" aria-current="page" aria-label="Page 1">1</span>')

    # ---------------------------------------------------------- table rows
    def test_row_details(self):
        response = self.get(self.admin, lab=self.lab_a.pk)
        self.assertContains(response, '<span class="status-pill pill-instructor">Instructor</span>')
        self.assertContains(response, 'A-07')
        self.assertContains(response, '<span class="mi-sub">No PC</span>')  # issue without a PC
        local = timezone.localtime(self.i_inst.created_at)
        self.assertContains(response, f'datetime="{local.isoformat()[:19]}')  # exact time, local zone
        self.assertContains(response, f'title="{local:%b} {local.day}, {local.year}')
        self.assertContains(response, f'href="/issues/{self.i_inst.pk}/"')

    # ---------------------------------------------------------- scope
    def test_incharge_is_locked_to_their_scope(self):
        for params in ({}, {'lab': self.lab_b.pk}, {'reporter': self.inch_b.pk}, {'lab': 'abc'}, {'reporter': 'x'}):
            response = self.get(self.inch_a, **params)
            self.assertEqual(self.pks(response), self.lab_a_pks, params)
            self.assertNotContains(response, 'Lab B keyboard')
        response = self.get(self.inch_a)
        self.assertEqual(list(response.context['labs']), [self.lab_a])
        self.assertNotIn(self.inch_b, set(response.context['reporters']))
        # inst2 reported in both labs: only the Lab A report shows
        self.assertEqual(self.pks(self.get(self.inch_a, reporter=self.inst2.pk)), {self.i_inst2.pk})

    def test_incharge_lab_list_includes_labs_of_issues_assigned_to_them(self):
        Issue.objects.filter(pk=self.i_b.pk).update(assigned_technician=self.inch_a)
        response = self.get(self.inch_a)
        self.assertEqual(list(response.context['labs']), [self.lab_a, self.lab_b])
        self.assertEqual(self.pks(self.get(self.inch_a, lab=self.lab_b.pk)), {self.i_b.pk})  # not i_b_inst

    def test_admin_lab_list_has_every_lab(self):
        self.assertEqual(list(self.get(self.admin).context['labs']), [self.lab_a, self.lab_b])
