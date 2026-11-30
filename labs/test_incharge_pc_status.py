"""Lab In-Charge -> PC power status: sidebar item (Lab section, above PC
activity log) and the existing page, scoped on the server to the In-Charge's
assigned lab for every part of the page and every action reachable from it.

Lab 01 belongs to the In-Charge; Lab 02 has PCs too and must never leak."""
from io import BytesIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import ActivityLog
from labs.models import PC, Lab

User = get_user_model()
AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   CLOUD_SYNC_ROLE='edge')
class InchargePcStatusTests(TestCase):
    def setUp(self):
        self.lab1 = Lab.objects.create(name='Lab 01')
        self.lab2 = Lab.objects.create(name='Lab 02')
        mk = lambda lab, pc_id, ip, status: PC.objects.create(lab=lab, pc_id=pc_id, ip_address=ip, status=status)
        # Lab 01: 1 available, 1 in use, 2 offline
        self.l1 = [mk(self.lab1, 'PC 01', '192.0.2.11', 'online'), mk(self.lab1, 'PC 02', '192.0.2.12', 'in_use'),
                   mk(self.lab1, 'PC 03', '192.0.2.13', 'offline'), mk(self.lab1, 'PC 04', None, 'offline')]
        # Lab 02: 3 in use, 1 available (any leak changes the numbers)
        self.l2 = [mk(self.lab2, 'PC 21', '192.0.2.21', 'in_use'), mk(self.lab2, 'PC 22', '192.0.2.22', 'in_use'),
                   mk(self.lab2, 'PC 23', '192.0.2.23', 'in_use'), mk(self.lab2, 'PC 24', '192.0.2.24', 'online')]
        user = lambda email, role, **kw: User.objects.create_user(email=email, password='pw-12345678', role=role,
                                                                   email_verified=True, **kw)
        self.incharge = user('ps-ic@x.test', 'incharge', assigned_lab=self.lab1)
        self.no_lab = user('ps-nolab@x.test', 'incharge')
        self.admin = user('ps-admin@x.test', 'admin')
        self.instructor = user('ps-inst@x.test', 'instructor')
        ActivityLog.objects.create(actor=self.admin, action='pc_unlock', pc=self.l2[0], details='Lab 02 unlock')

    def page(self, user, **params):
        self.client.force_login(user)
        r = self.client.get(reverse('pc_status'), params)
        self.assertEqual(r.status_code, 200)
        return r

    # ------------------------------------------------------------------ sidebar
    def test_incharge_sidebar_has_the_item_above_pc_activity_log(self):
        html = self.page(self.incharge).content.decode()
        lab = html.index('<div class="nav-section">Lab</div>')
        item = html.index('<span class="nav-label">PC power status</span>', lab)
        log = html.index('<span class="nav-label">PC activity log</span>', lab)
        self.assertLess(item, log)
        anchor = html[html.rindex('<a class="nav-item', 0, item):item]
        self.assertIn('active', anchor)                                     # highlighted on its page
        self.assertIn(f'href="{reverse("pc_status")}"', anchor)
        self.assertIn('href="#icon-power"', anchor)                         # same icon as Admin
        # elsewhere it is not highlighted
        self.client.force_login(self.incharge)
        html = self.client.get(reverse('pc_activity_log')).content.decode()
        item = html.index('<span class="nav-label">PC power status</span>')
        self.assertNotIn('active', html[html.rindex('<a class="nav-item', 0, item):item])

    def test_admin_and_instructor_navigation_unchanged(self):
        html = self.page(self.admin).content.decode()
        self.assertEqual(html.count('<span class="nav-label">PC power status</span>'), 1)
        overview = html.index('<div class="nav-section">Overview</div>')
        self.assertLess(overview, html.index('<span class="nav-label">PC power status</span>'))
        self.assertLess(html.index('<span class="nav-label">PC power status</span>'),
                        html.index('<div class="nav-section">Management</div>'))
        self.client.force_login(self.instructor)
        self.assertEqual(self.client.get(reverse('pc_status')).status_code, 403)
        html = self.client.get(reverse('instructor_dashboard')).content.decode()
        self.assertNotIn('PC power status', html)

    # ------------------------------------------------------------------ the page
    def test_cards_usage_distribution_and_list_are_lab_01_only(self):
        for params in ({}, {'lab': self.lab2.pk}, {'lab': 'abc'}):           # a tampered ?lab= is ignored
            r = self.page(self.incharge, **params)
            c = r.context
            self.assertEqual((c['total_pcs'], c['available_count'], c['in_use_count'], c['offline_count']), (4, 1, 1, 2))
            self.assertEqual(c['online_pcs_count'], 2)
            self.assertEqual((c['in_use_pct'], c['available_pct'], c['offline_pct']), (25, 25, 50))  # distribution
            self.assertEqual([(u['lab'].name, u['in_use'], u['total']) for u in c['lab_usage']], [('Lab 01', 1, 4)])
            self.assertEqual(c['total_filtered'], 4)
            self.assertEqual(sorted(pc.pc_id for pc in c['page_obj'].object_list), ['PC 01', 'PC 02', 'PC 03', 'PC 04'])
            self.assertEqual(list(c['recent_activities']), [])
            html = r.content.decode()
            self.assertNotIn('PC 21', html)
            self.assertNotIn('Lab 02', html)
            self.assertNotIn('No laboratory assigned.', html)

    def test_no_lab_assigned_shows_the_message_and_nothing_else(self):
        r = self.page(self.no_lab)
        self.assertContains(r, 'No laboratory assigned.')
        c = r.context
        self.assertEqual((c['total_pcs'], c['total_filtered'], c['lab_usage']), (0, 0, []))
        self.assertEqual(list(c['recent_activities']), [])
        r = self.page(self.no_lab, day='2026-11-25')                           # day lookup is empty too
        self.assertEqual(r.context['total_filtered'], 0)

    def test_live_api_is_lab_01_only(self):
        self.client.force_login(self.incharge)
        rows = self.client.get(reverse('pc_status_api')).json()['pcs']
        self.assertEqual(sorted(r['pc_id'] for r in rows), ['PC 01', 'PC 02', 'PC 03', 'PC 04'])

    # ------------------------------------------------------------------ actions
    def test_check_all_pcs_checks_only_lab_01(self):
        seen = []
        fake = lambda qs: seen.append(sorted(qs.values_list('pc_id', flat=True))) or {'checked': 0, 'online': 0, 'offline': 0}
        with mock.patch('labs.views.refresh_pc_statuses', side_effect=fake):
            self.client.force_login(self.incharge)
            r = self.client.post(reverse('pc_status_refresh'), {'lab': self.lab2.pk}, **AJAX)
            self.assertTrue(r.json()['ok'])
            self.client.force_login(self.no_lab)
            self.client.post(reverse('pc_status_refresh'), **AJAX)
            self.client.force_login(self.admin)
            self.client.post(reverse('pc_status_refresh'), **AJAX)
        self.assertEqual(seen[0], ['PC 01', 'PC 02', 'PC 03', 'PC 04'])        # every Lab 01 PC (heartbeat: no IP needed)
        self.assertEqual(seen[1], [])                                          # no lab: nothing checked
        self.assertEqual(len(seen[2]), 8)                                      # Admin: every lab

    def test_export_contains_only_lab_01(self):
        from openpyxl import load_workbook
        self.client.force_login(self.incharge)
        r = self.client.get(reverse('pc_status_export'), {'lab': self.lab2.pk, 'format': 'excel'})
        self.assertEqual(r.status_code, 200)
        cells = [str(v) for row in load_workbook(BytesIO(r.content)).active.iter_rows(values_only=True) for v in row if v]
        for pc in self.l1:
            self.assertIn(pc.pc_id, cells)
        for pc in self.l2:
            self.assertNotIn(pc.pc_id, cells)
        self.assertNotIn('Lab 02', cells)
        r = self.client.get(reverse('pc_status_export'), {'format': 'pdf'})
        self.assertEqual(r.status_code, 200)

    def test_row_actions_refuse_another_labs_pc(self):
        self.client.force_login(self.incharge)
        own, other = self.l1[0], self.l2[0]
        self.assertEqual(self.client.get(reverse('pc_linked_equipment', args=[own.pk]), **AJAX).status_code, 200)
        self.assertEqual(self.client.get(reverse('pc_linked_equipment', args=[other.pk]), **AJAX).status_code, 403)
        self.assertEqual(self.client.get(reverse('pc_force_release', args=[other.pk]), **AJAX).status_code, 403)
        with mock.patch('labs.network.shutdown_pc', return_value=(True, '')) as sent:
            self.assertEqual(self.client.post(reverse('pc_shutdown', args=[other.pk])).status_code, 403)
            self.client.post(reverse('pc_bulk_power_action'),
                             {'action': 'shutdown', 'pc_ids': ','.join(str(p.pk) for p in self.l2 + [own])})
            self.assertEqual([c.args[0].pk for c in sent.call_args_list], [own.pk])   # Lab 02 PCs skipped
        # View (activity log) never opens another lab's PC
        r = self.client.get(reverse('pc_activity_log'), {'detail_pc': other.pk})
        self.assertIsNone(r.context['opened_pc'])
        r = self.client.get(reverse('pc_activity_log'), {'detail_pc': own.pk})
        self.assertEqual(r.context['opened_pc']['pc'].pk, own.pk)

    def test_page_offers_no_admin_only_links(self):
        html = self.page(self.incharge).content.decode()
        self.assertNotIn(reverse('lab_list'), html)                           # Manage Labs is admin-only
        self.assertNotIn(reverse('pc_edit', args=[self.l1[0].pk]), html)      # Edit PC is admin-only
