"""PC lifecycle (labs.pc_lifecycle): Deactivate, Retire, Reactivate, bulk,
permissions, counts, agent login and old records.

Test database only; no agent is contacted (unlock_pc is patched) and no
email leaves the process (locmem backend)."""
import json
from datetime import date, time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog
from issues.models import Issue
from labs.models import AssetMovement, InventoryItem, Lab, PC
from labs.pc_restrictions import component_gaps
from labs.pc_state import connectivity_counts, reservable, unusable_reason
from scheduling.allocation import eligible_pc_ids
from scheduling.models import Session, SessionCheckIn

User = get_user_model()
SECRET = 'test-agent-secret-1234567890'


def item(lab, pc, tag, kind='keyboard', condition='good', status='in_service'):
    return InventoryItem.objects.create(name=f'{kind} {tag}', category='Peripheral', quantity=1, condition=condition,
                                        status=status, lab=lab, asset_type=kind, asset_tag=tag, assigned_pc=pc)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   PC_AGENT_SHARED_SECRET=SECRET, PC_AGENT_PREVIOUS_SECRETS=[], CLOUD_SYNC_ROLE='edge')
class LifecycleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Lab 01', opening_time=time(0), closing_time=time(23, 59, 59))
        cls.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(0), closing_time=time(23, 59, 59))
        cls.admin = User.objects.create_user(email='lc-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.incharge = User.objects.create_user(email='lc-ic@x.test', password='pw-12345678', role='incharge',
                                                email_verified=True, assigned_lab=cls.lab)
        cls.instructor = User.objects.create_user(email='lc-inst@x.test', password='pw-12345678', role='instructor',
                                                  email_verified=True, id_number='INS-9')
        cls.pc01 = PC.objects.create(lab=cls.lab, pc_id='PC 01', ip_address='192.0.2.11', status='online')
        cls.pc02 = PC.objects.create(lab=cls.lab, pc_id='PC 02', ip_address='192.0.2.12', status='online')
        cls.other = PC.objects.create(lab=cls.lab2, pc_id='PC 99', ip_address='192.0.2.99', status='online')

    def setUp(self):
        self.client.force_login(self.admin)

    def act(self, pc, action, user=None, reason=''):
        if user is not None:
            self.client.force_login(user)
        return self.client.post(reverse('pc_lifecycle', args=[pc.pk, action]), {'reason': reason},
                                HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def refresh(self, *objs):
        for obj in objs:
            obj.refresh_from_db()

    # ------------------------------------------------------------- Deactivate
    def test_deactivate_keeps_equipment_and_hides_the_pc(self):
        kb = item(self.lab, self.pc01, 'KB-1')
        self.assertEqual(len(eligible_pc_ids(self.lab)), 2)
        r = self.act(self.pc01, 'deactivate', reason='Monitor flickers')
        self.assertTrue(r.json()['success'], r.content)
        self.refresh(self.pc01, kb)
        self.assertEqual(self.pc01.lifecycle, 'inactive')
        self.assertEqual(self.pc01.lifecycle_changed_by, self.admin)
        self.assertEqual(kb.assigned_pc, self.pc01)                         # equipment stays linked
        self.assertFalse(AssetMovement.objects.exists())
        # excluded from allocation / capacity / check-in
        self.assertEqual(eligible_pc_ids(self.lab), [self.pc02.pk])
        self.assertFalse(reservable(PC.objects.filter(pk=self.pc01.pk)).exists())
        self.assertIn('deactivated', unusable_reason(self.pc01))
        # hidden from PC Power Status counts, cards and Live Lab Usage
        page = self.client.get(reverse('pc_status'))
        self.assertEqual(page.context['total_pcs'], 2)                      # pc02 + Lab 02's PC
        self.assertEqual([u['total'] for u in page.context['lab_usage'] if u['lab'] == self.lab], [1])
        self.assertNotIn(self.pc01, list(page.context['page_obj'].object_list))
        self.assertEqual(self.client.get(reverse('pc_status_api')).json()['summary']['total'], 2)
        # "Show inactive" lists it, badged, without counting it
        shown = self.client.get(reverse('pc_status') + '?inactive=1')
        self.assertIn(self.pc01, list(shown.context['page_obj'].object_list))
        self.assertEqual(shown.context['total_pcs'], 2)
        self.assertContains(shown, 'pc-life-badge pc-life-inactive')
        self.assertTrue(ActivityLog.objects.filter(action='pc_deactivate', pc=self.pc01,
                                                   details__contains='Monitor flickers').exists())

    def test_reactivate_restores(self):
        self.act(self.pc01, 'deactivate')
        r = self.act(self.pc01, 'reactivate')
        self.assertTrue(r.json()['success'])
        self.refresh(self.pc01)
        self.assertEqual(self.pc01.lifecycle, 'active')
        self.assertEqual(len(eligible_pc_ids(self.lab)), 2)
        self.assertIsNone(unusable_reason(self.pc01))
        self.assertTrue(ActivityLog.objects.filter(action='pc_reactivate', pc=self.pc01).exists())

    @patch('labs.network.unlock_pc', return_value=(True, 'ok'))
    def test_agent_refuses_login_on_an_inactive_pc_with_a_clear_message(self, _unlock):
        Session.objects.create(lab=self.lab, instructor=self.instructor, requester_type='group', requester_name='I',
                               requester_id_number='INS-9', reservation_code='LCG001', subject='Group',
                               date=timezone.localdate(), start_time=time(0), end_time=time(23, 59, 59), student_count=5)
        self.act(self.pc01, 'deactivate')
        r = self.client.post(reverse('pc_agent_login_api'), json.dumps({
            'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': 'PC 01', 'id_number': 'S-1', 'reservation_code': 'LCG001'}),
            content_type='application/json', REMOTE_ADDR='192.0.2.11')
        self.assertFalse(r.json()['ok'])
        self.assertIn("PC 01 has been deactivated and can't be used", r.json()['error'])
        self.assertFalse(SessionCheckIn.objects.exists())
        # the other (active) PC still works with the same code
        ok = self.client.post(reverse('pc_agent_login_api'), json.dumps({
            'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': 'PC 02', 'id_number': 'S-1', 'reservation_code': 'LCG001'}),
            content_type='application/json', REMOTE_ADDR='192.0.2.12')
        self.assertTrue(ok.json()['ok'], ok.json())

    # ------------------------------------------------------------- Retire
    def test_retire_unlinks_all_equipment_without_touching_condition_or_status(self):
        kb = item(self.lab, self.pc01, 'KB-2', 'keyboard', 'damaged', 'has_issue')
        mon = item(self.lab, self.pc01, 'MON-2', 'monitor', 'fair', 'in_service')
        ups = item(self.lab, self.pc01, 'UPS-2', 'ups', 'good', 'under_maintenance')
        issue = Issue.objects.create(lab=self.lab, asset=kb, pc=self.pc01, title='Sticky keys', status='open')
        html = self.client.get(reverse('pc_lifecycle', args=[self.pc01.pk, 'retire']),
                               HTTP_X_REQUESTED_WITH='XMLHttpRequest').content.decode()
        self.assertIn('PC 01 will be retired permanently, and these 3 items will stay in Lab 01 with no PC.', html)
        r = self.act(self.pc01, 'retire')
        self.assertTrue(r.json()['success'], r.content)
        self.refresh(self.pc01, kb, mon, ups, issue)
        self.assertEqual(self.pc01.lifecycle, 'retired')
        for it, cond, status in ((kb, 'damaged', 'has_issue'), (mon, 'fair', 'in_service'), (ups, 'good', 'under_maintenance')):
            self.assertIsNone(it.assigned_pc)
            self.assertEqual((it.lab, it.condition, it.status), (self.lab, cond, status))
            move = AssetMovement.objects.get(asset=it)
            self.assertEqual((move.from_pc, move.to_pc, move.to_lab), (self.pc01, None, self.lab))
            self.assertEqual(move.reason, f'Allocated to PC 01 until {timezone.localdate():%Y-%m-%d} (PC retired)')
        self.assertEqual(issue.status, 'open')                              # the open issue follows the item
        self.assertEqual(issue.asset, kb)
        self.assertEqual(ActivityLog.objects.filter(action='equipment_unlink', pc=self.pc01).count(), 3)
        self.assertTrue(ActivityLog.objects.filter(action='pc_retire', pc=self.pc01).exists())
        self.assertEqual(component_gaps(self.pc01.pk), [])                  # no "Missing keyboard"
        self.assertNotIn(self.pc01.pk, eligible_pc_ids(self.lab))

    def test_required_component_rules_do_not_apply_to_a_retired_pc(self):
        old = item(self.lab, self.pc01, 'KB-3', 'keyboard')
        from labs.asset_workflows import retire_asset
        retire_asset(old, self.admin, 'worn out')            # PC 01 now "Missing required keyboard"
        self.assertTrue(component_gaps(self.pc01.pk))
        self.act(self.pc01, 'retire')
        self.refresh(self.pc01)
        self.assertEqual(component_gaps(self.pc01.pk), [])
        self.assertEqual(self.pc01.condition, '')                           # managed restriction cleared

    def test_reactivate_after_retire_does_not_relink(self):
        kb = item(self.lab, self.pc01, 'KB-4')
        self.act(self.pc01, 'retire')
        r = self.act(self.pc01, 'reactivate')
        self.assertIn('not re-linked', ''.join(str(m) for m in self.client.get(reverse('pc_status')).context['messages']))
        self.assertTrue(r.json()['success'])
        self.refresh(self.pc01, kb)
        self.assertEqual(self.pc01.lifecycle, 'active')
        self.assertIsNone(kb.assigned_pc)

    def test_retired_pc_keeps_its_name_in_old_records(self):
        session = Session.objects.create(lab=self.lab, subject='Old class', date=date.today() - timedelta(days=3),
                                         start_time=time(9), end_time=time(10), reservation_code='OLD001')
        SessionCheckIn.objects.create(session=session, id_number='S-7', pc=self.pc01)
        issue = Issue.objects.create(lab=self.lab, pc=self.pc01, title='Old report')
        self.act(self.pc01, 'retire')
        self.refresh(self.pc01)
        self.assertEqual(self.pc01.label, 'PC 01 (Retired)')
        self.assertEqual(SessionCheckIn.objects.get(id_number='S-7').pc, self.pc01)
        issues_page = self.client.get(reverse('issues'))
        self.assertContains(issues_page, 'PC 01 <span class="pc-life-badge pc-life-retired">Retired</span>', html=False)
        from scheduling.models import SessionRequest
        req = SessionRequest.objects.create(lab=self.lab, subject='Old class', date=session.date, start_time=time(9),
                                            end_time=time(10), status='approved', reservation_code='OLD001')
        detail = self.client.get(reverse('request_detail', args=[req.pk]))
        self.assertContains(detail, 'PC 01 (Retired)')
        self.assertTrue(Issue.objects.filter(pk=issue.pk, pc=self.pc01).exists())

    # ------------------------------------------------------------- guards
    def test_in_use_blocks_every_action(self):
        PC.objects.filter(pk=self.pc01.pk).update(status='in_use')
        for action in ('deactivate', 'retire', 'delete'):
            r = self.act(self.pc01, action)
            self.assertFalse(r.json()['success'], action)
            self.assertIn('in use right now', r.json()['error'])
        self.refresh(self.pc01)
        self.assertEqual(self.pc01.lifecycle, 'active')

    def test_incharge_own_lab_only_and_instructor_never(self):
        self.assertTrue(self.act(self.pc01, 'deactivate', user=self.incharge).json()['success'])
        # URL tampering: another lab's PC
        self.assertEqual(self.act(self.other, 'deactivate', user=self.incharge).status_code, 403)
        self.assertEqual(self.client.get(reverse('pc_lifecycle', args=[self.other.pk, 'retire'])).status_code, 403)
        self.assertEqual(self.act(self.pc02, 'retire', user=self.instructor).status_code, 403)
        self.refresh(self.other, self.pc02)
        self.assertEqual((self.other.lifecycle, self.pc02.lifecycle), ('active', 'active'))

    def test_bulk_skips_pcs_that_cannot_change_and_says_why(self):
        PC.objects.filter(pk=self.pc02.pk).update(status='in_use')
        self.client.force_login(self.incharge)
        r = self.client.post(reverse('pc_bulk_lifecycle'), {
            'action': 'deactivate', 'pc_ids': f'{self.pc01.pk},{self.pc02.pk},{self.other.pk}'})
        self.assertEqual(r.status_code, 302)
        self.refresh(self.pc01, self.pc02, self.other)
        self.assertEqual([p.lifecycle for p in (self.pc01, self.pc02, self.other)], ['inactive', 'active', 'active'])
        texts = [str(m) for m in self.client.get(reverse('pc_status')).context['messages']]
        self.assertTrue(any('Skipped 2 PCs' in t and 'PC 02 (PC 02 is in use right now' in t
                            and 'PC 99 (not in your laboratory)' in t for t in texts), texts)

    def test_lifecycle_log_entries_do_not_count_as_delete_blocking_history(self):
        self.act(self.pc01, 'deactivate')
        self.act(self.pc01, 'reactivate')
        r = self.client.post(reverse('pc_delete', args=[self.pc01.pk]), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertTrue(r.json()['success'], r.content)
        self.assertFalse(PC.objects.filter(pk=self.pc01.pk).exists())

    def test_manage_labs_and_dashboard_counts_skip_inactive(self):
        self.act(self.pc01, 'retire')
        labs = self.client.get(reverse('lab_list'))
        self.assertEqual(labs.context['total_computers'], 2)
        card = next(c for c in labs.context['lab_cards'] if c['lab'] == self.lab)
        self.assertEqual(card['total'], 1)
        counts = connectivity_counts(PC.objects.active())
        self.assertEqual(counts['total'], 2)

    def test_retired_row_shows_only_the_retired_badge_inactive_keeps_its_pill(self):
        self.act(self.pc01, 'retire')
        self.act(self.pc02, 'deactivate')
        html = self.client.get(reverse('pc_status') + '?inactive=1').content.decode()
        import re
        rows = {m.group(1): m.group(2) for m in re.finditer(r'<tr data-pc="([^"]+)">(.*?)</tr>', html, re.S)}
        retired, inactive = rows['PC 01'], rows['PC 02']
        status_retired = retired.split('pc-status-cell', 1)[1].split('</td>', 1)[0]
        self.assertIn('pc-life-badge pc-life-retired', status_retired)
        self.assertNotIn('data-role="pc-badges"', status_retired)        # no automatic status pill
        self.assertNotIn('ld-pill', status_retired)
        self.assertIn('data-role="pc-badges"', inactive)                 # inactive keeps its pill
