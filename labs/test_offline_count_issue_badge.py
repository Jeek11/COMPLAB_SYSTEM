"""PC Power Status vs Manage Labs: one Offline count, and a stable "Has issue"
badge.

Reproduces the reported case with isolated data: Lab 01 has PC 01 (offline,
PC Condition "Has issue", an unresolved issue) and PC 02 (offline, never
reported by its agent -> "No agent data"). Both pages must count Offline = 2
(Manage Labs used to put PC 01 under the condition instead of Offline), and
the "Has issue" badge must be the same on the first render, every
auto-refresh (pc_status_api) and after "Check now", then clear when the last
applicable issue is resolved."""
import re
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cloud_sync.models import AgentState
from issues.models import Issue
from labs.models import PC, InventoryItem, Lab
from labs.pc_state import active_issues_by_pc, connectivity_counts

User = get_user_model()
AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


def row_html(page, pc_id):
    match = re.search(rf'<tr data-pc="{re.escape(pc_id)}">(.*?)</tr>', page, re.S)
    assert match, f'row for {pc_id} not rendered'
    return match.group(1)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   CLOUD_SYNC_ROLE='edge')
class OfflineCountAndIssueBadgeTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email='oc-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.lab = Lab.objects.create(name='Lab 01')
        self.pc1 = PC.objects.create(lab=self.lab, pc_id='PC 01', ip_address='192.0.2.11', status='offline',
                                     condition='issue', condition_reason='[Inventory sync] stale restriction')
        self.pc2 = PC.objects.create(lab=self.lab, pc_id='PC 02', ip_address='192.0.2.12', status='offline')
        # PC 01's agent reported once, long ago; PC 02's never did ("No agent data").
        AgentState.objects.create(pc=self.pc1, last_heartbeat=timezone.now() - timedelta(days=18))
        self.issue = Issue.objects.create(lab=self.lab, pc=self.pc1, reported_by=self.admin,
                                          title='No display', status='open')
        # Retired, unassigned keyboard in the same lab with its own open report:
        # must not flag any workstation.
        self.kb = InventoryItem.objects.create(asset_type='keyboard', asset_tag='KB-001', name='Keyboard',
                                               category='Keyboard', quantity=1, condition='poor',
                                               status='retired', lab=self.lab)
        Issue.objects.create(lab=self.lab, asset=self.kb, reported_by=self.admin, title='Broken keys',
                             status='open')
        # Another lab, online, so system-wide totals are checked too.
        self.lab2 = Lab.objects.create(name='Lab 02')
        PC.objects.create(lab=self.lab2, pc_id='PC 09', ip_address='192.0.2.19', status='online')
        self.client.force_login(self.admin)

    # ---------------------------------------------------------------- helpers
    def pc_status(self, **params):
        return self.client.get(reverse('pc_status'), params)

    def api_rows(self):
        return {r['pc_id']: r for r in self.client.get(reverse('pc_status_api')).json()['pcs']}

    def manage_labs(self):
        r = self.client.get(reverse('lab_list'))
        card = next(c for c in r.context['lab_cards'] if c['lab'].pk == self.lab.pk)
        return r, card

    def check_now(self):
        # "Check now" pings every PC; nothing answers, so connectivity is unchanged.
        with patch('labs.views.refresh_pc_statuses', return_value={'checked': 3, 'online': 1, 'offline': 2}):
            r = self.client.post(reverse('pc_status_refresh'), **AJAX)
        self.assertEqual(r.json()['ok'], True)

    def assert_offline_two_everywhere(self):
        ps = self.pc_status(lab=self.lab.pk)
        self.assertEqual(ps.context['offline_count'], 2)                       # PC Power Status, Lab 01
        self.assertEqual(ps.context['total_pcs'], 2)
        everywhere = self.pc_status()
        self.assertEqual(everywhere.context['offline_count'], 2)               # PC Power Status, all labs
        lab_list, card = self.manage_labs()
        self.assertEqual(lab_list.context['offline_count'], 2)                 # Manage Labs top summary
        self.assertEqual((card['offline'], card['online'], card['total']), (2, 0, 2))   # Lab 01 card
        self.assertEqual(lab_list.context['total_computers'], everywhere.context['total_pcs'])
        self.assertEqual(lab_list.context['available_count'], everywhere.context['available_count'])
        self.assertEqual(lab_list.context['in_use_count'], everywhere.context['in_use_count'])

    def assert_badge(self, present):
        page = self.pc_status(lab=self.lab.pk).content.decode()
        self.assertEqual('Has issue' in row_html(page, 'PC 01'), present)        # first render
        self.assertNotIn('Has issue', row_html(page, 'PC 02'))
        rows = self.api_rows()                                                  # auto-refresh data
        self.assertEqual(rows['PC 01']['has_issue'], present)
        self.assertFalse(rows['PC 02']['has_issue'])

    # ---------------------------------------------------------------- the reported case
    def test_both_pages_count_offline_two_including_issue_and_no_agent_data(self):
        self.assert_offline_two_everywhere()
        page = self.pc_status(lab=self.lab.pk).content.decode()
        self.assertIn('Offline', row_html(page, 'PC 01'))
        self.assertIn('Offline', row_html(page, 'PC 02'))
        self.assertIn('No agent data', row_html(page, 'PC 02'))

    def test_badge_persists_on_render_refresh_and_check_now_then_clears(self):
        self.assert_badge(True)
        self.assertEqual(self.api_rows()['PC 01']['issue_title'], f'Workstation: unresolved issue #{self.issue.pk} "No display"')
        self.check_now()
        self.assert_badge(True)
        self.assert_offline_two_everywhere()

        # resolve the only applicable issue -> badge gone everywhere, Offline still 2
        self.issue.status = 'resolved'
        self.issue.save()
        self.assert_badge(False)
        self.check_now()
        self.assert_badge(False)
        self.assert_offline_two_everywhere()
        self.pc1.refresh_from_db()
        self.assertEqual(self.pc1.status, 'offline')          # automatic status never touched

    def test_issue_on_equipment_assigned_to_the_pc_flags_it(self):
        self.issue.status = 'resolved'
        self.issue.save()
        monitor = InventoryItem.objects.create(asset_type='monitor', asset_tag='MON-777', name='Monitor',
                                               category='Monitor', quantity=1, condition='good',
                                               lab=self.lab, assigned_pc=self.pc1)
        via_asset = Issue.objects.create(lab=self.lab, asset=monitor, reported_by=self.admin,
                                         title='Flickering', status='in_progress')
        self.assert_badge(True)
        self.assertIn('Flickering', self.api_rows()['PC 01']['issue_title'])
        # equipment moved off the PC: no longer this workstation's issue
        InventoryItem.objects.filter(pk=monitor.pk).update(assigned_pc=None)
        self.assert_badge(False)
        via_asset.refresh_from_db()
        self.assertEqual(via_asset.status, 'in_progress')

    def test_retired_unassigned_keyboard_does_not_flag_pcs_in_its_lab(self):
        self.issue.status = 'resolved'
        self.issue.save()
        self.assertEqual(active_issues_by_pc([self.pc1.pk, self.pc2.pk]), {})
        self.assert_badge(False)

    def test_a_lab_level_issue_without_pc_or_equipment_flags_nothing(self):
        Issue.objects.create(lab=self.lab, reported_by=self.admin, title='Aircon broken', status='open')
        self.assertNotIn(self.pc2.pk, active_issues_by_pc([self.pc1.pk, self.pc2.pk]))

    def test_connectivity_counts_count_every_pc_once(self):
        PC.objects.filter(pk=self.pc2.pk).update(condition='maintenance')
        c = connectivity_counts(PC.objects.all())
        self.assertEqual((c['online'], c['in_use'], c['offline'], c['total']), (1, 0, 2, 3))
        self.assertEqual(c['online'] + c['in_use'] + c['offline'], c['total'])

    def test_incharge_scope_matches(self):
        incharge = User.objects.create_user(email='oc-ic@x.test', password='pw-12345678', role='incharge',
                                            assigned_lab=self.lab, email_verified=True)
        self.client.force_login(incharge)
        r = self.client.get(reverse('pc_status'))
        self.assertEqual((r.context['offline_count'], r.context['total_pcs']), (2, 2))


@override_settings(CLOUD_SYNC_ROLE='cloud', AGENT_HEARTBEAT_TIMEOUT_SECONDS=45)
class CloudStaleHeartbeatTests(TestCase):
    """On the cloud, PC Power Status first marks PCs whose direct heartbeats
    stopped as offline; Manage Labs now does the same before counting, so
    the two pages agree whichever one is opened first."""

    def test_manage_labs_opened_first_agrees_with_pc_status(self):
        admin = User.objects.create_user(email='oc-cloud@x.test', password='pw-12345678', role='admin',
                                         email_verified=True)
        lab = Lab.objects.create(name='Cloud Lab')
        stale = PC.objects.create(lab=lab, pc_id='PC 21', status='online')
        AgentState.objects.create(pc=stale, via='direct', last_heartbeat=timezone.now() - timedelta(minutes=5))
        self.client.force_login(admin)
        lab_list = self.client.get(reverse('lab_list'))
        self.assertEqual(lab_list.context['offline_count'], 1)
        self.assertEqual(self.client.get(reverse('pc_status')).context['offline_count'], 1)
