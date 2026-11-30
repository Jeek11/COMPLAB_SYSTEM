"""Deleting a PC (labs.pc_lifecycle): PC Power Status afterwards, and history.

Delete is allowed ONLY for a PC with no history at all; a PC with history is
refused with one sentence and the counts, and offered Deactivate / Retire.
Nothing is silently deleted or unlinked any more.

Runs on Django's isolated test database only. No agent is contacted (no PC
here has an IP address).
"""
import re
from datetime import date, time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.models import ActivityLog
from issues.models import Issue
from labs.models import AssetMovement, InventoryItem, Lab, MaintenanceLog, PC, PCActivityLog
from scheduling.models import Session, SessionCheckIn, SessionPCAllocation

User = get_user_model()
# PC Power Status: In Use / Offline by the automatic monitoring; an online PC
# kept out of use is Blocked instead of Available (none in these fixtures).
DONUT_LABELS = "labels: ['In Use', 'Available', 'Blocked', 'Offline']"


def donut(html):
    match = re.search(re.escape(DONUT_LABELS) + r"\s*,\s*datasets:\s*\[\{[^\]]*?data:\s*\[([^\]]*)\]", html, re.S)
    assert match is not None, 'PC Power Status donut (In Use / Available / Blocked / Offline) not found'
    values = [int(float(x)) for x in match.group(1).split(',')]
    assert values[2] == 0, values                    # no blocked PC in these fixtures
    return [values[0], values[1], values[3]]         # In Use, Available, Offline


class PCDeleteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Del Lab', opening_time=time(7), closing_time=time(21))
        cls.admin = User.objects.create_user(email='del-admin@example.test', password='x', role='admin',
                                             email_verified=True)
        cls.student = User.objects.create_user(email=None, password=None, role='student', id_number='D-1')
        cls.keep = PC.objects.create(lab=cls.lab, pc_id='KEEP-1', status='online')
        cls.offline = PC.objects.create(lab=cls.lab, pc_id='KEEP-2', status='offline')
        cls.target = PC.objects.create(lab=cls.lab, pc_id='DEL-1', status='online')

    def setUp(self):
        self.client.force_login(self.admin)

    def status_page(self):
        response = self.client.get(reverse('pc_status'))
        self.assertEqual(response.status_code, 200)
        return response

    def delete(self, pc, modal=False):
        extra = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'} if modal else {}
        return self.client.post(reverse('pc_delete', args=[pc.pk]), **extra)

    # ---------- a PC with no history: deleted ----------
    def test_power_status_before_and_after_deleting_a_pc(self):
        before = self.status_page()
        self.assertEqual(donut(before.content.decode()), [0, 2, 1])       # 2 online, 1 offline
        self.assertContains(before, 'DEL-1')

        response = self.delete(self.target)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(PC.objects.filter(pk=self.target.pk).exists())

        after = self.status_page()
        self.assertNotContains(after, 'DEL-1')
        self.assertEqual(donut(after.content.decode()), [0, 1, 1])        # counts drop to 1 online
        live = self.client.get(reverse('pc_status_api')).json()['pcs']
        self.assertEqual(sorted(p['pc_id'] for p in live), ['KEEP-1', 'KEEP-2'])
        log = ActivityLog.objects.get(action='pc_delete')
        self.assertIn('DEL-1 (Del Lab) deleted', log.details)
        self.assertIsNone(log.pc)

    def test_in_use_pc_is_refused_until_released(self):
        PC.objects.filter(pk=self.target.pk).update(status='in_use', current_user=self.student)
        response = self.delete(self.target, modal=True)
        self.assertFalse(response.json()['success'])
        self.assertIn('in use right now', response.json()['error'])
        self.assertTrue(PC.objects.filter(pk=self.target.pk).exists())

    def test_equipment_is_unlinked_first_and_kept(self):
        item = InventoryItem.objects.create(name='Keyboard', category='Peripheral', quantity=1, condition='fair',
                                            status='has_issue', lab=self.lab, asset_type='keyboard',
                                            asset_tag='KB-DEL-1', assigned_pc=self.target)
        self.assertEqual(self.delete(self.target).status_code, 302)
        self.assertFalse(PC.objects.filter(pk=self.target.pk).exists())
        item.refresh_from_db()
        self.assertIsNone(item.assigned_pc)
        self.assertEqual((item.lab, item.condition, item.status), (self.lab, 'fair', 'has_issue'))
        move = AssetMovement.objects.get(asset=item)
        self.assertIsNone(move.from_pc)                    # the PC row is gone ...
        self.assertTrue(move.reason.startswith('Allocated to DEL-1 until '))   # ... its name is kept
        self.assertTrue(move.reason.endswith('(PC deleted)'))

    # ---------- a PC with history: refused, nothing changes ----------
    def assert_refused(self, expected_phrase):
        response = self.delete(self.target, modal=True)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['success'])                     # modal JS keeps the modal open
        self.assertIn(expected_phrase, data['error'])
        self.assertIn("so it can't be deleted", data['error'])
        self.assertTrue(PC.objects.filter(pk=self.target.pk).exists())
        # No leftover flash message to pop up later on another page.
        self.assertEqual(list(self.client.get(reverse('lab_list')).context['messages']), [])

    def test_history_blocks_delete_and_nothing_is_lost(self):
        session = Session.objects.create(lab=self.lab, subject='S', date=date.today() - timedelta(days=1),
                                         start_time=time(9), end_time=time(10))
        audit = ActivityLog.objects.create(action='pc_unlock', target_identifier='D-1', pc=self.target)
        checkin = SessionCheckIn.objects.create(session=session, id_number='D-1', pc=self.target)
        issue = Issue.objects.create(lab=self.lab, pc=self.target, title='Broken')
        PCActivityLog.objects.create(pc=self.target, window_title='Browser')

        self.assert_refused('1 attendance record, 1 PC activity record, 1 activity log entry and 1 issue report')
        audit.refresh_from_db(); checkin.refresh_from_db(); issue.refresh_from_db()
        self.assertEqual((audit.pc, checkin.pc, issue.pc), (self.target, self.target, self.target))
        self.assertTrue(PCActivityLog.objects.filter(window_title='Browser', pc=self.target).exists())

    def test_each_kind_of_history_blocks_on_its_own(self):
        session = Session.objects.create(lab=self.lab, subject='Old', date=date.today() - timedelta(days=30),
                                         start_time=time(9), end_time=time(10), reservation_code='DELOLD')
        cases = [
            ('1 past reservation', lambda: SessionPCAllocation.objects.create(session=session, pc=self.target)),
            ('1 maintenance record', lambda: MaintenanceLog.objects.create(pc=self.target, maintenance_date=date.today())),
        ]
        for phrase, make in cases:
            with self.subTest(phrase):
                row = make()
                self.assert_refused(phrase)
                row.delete()

    def test_pinned_reservation_row_keeps_the_pc_name(self):
        session = Session.objects.create(lab=self.lab, subject='B', date=date.today() + timedelta(days=2),
                                         start_time=time(9), end_time=time(10), reservation_code='DELDLG')
        row = SessionPCAllocation.objects.create(session=session, pc=self.target)
        self.assertEqual(row.pc_label, 'DEL-1')
        field = SessionPCAllocation._meta.get_field('pc')
        self.assertTrue(field.null)
        self.assertEqual(field.remote_field.on_delete.__name__, 'SET_NULL')   # no PROTECT any more

    # ---------- the Delete confirm modal ----------
    def confirm(self):
        response = self.client.get(reverse('pc_delete', args=[self.target.pk]), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_blocked_dialog_is_one_sentence_with_counts_and_offers_alternatives(self):
        session = Session.objects.create(lab=self.lab, subject='S', date=date.today() - timedelta(days=1),
                                         start_time=time(9), end_time=time(10))
        for n in range(15):
            s = Session.objects.create(lab=self.lab, subject=f'R{n}', date=date.today() - timedelta(days=2),
                                       start_time=time(9), end_time=time(10), reservation_code=f'RX{n:03}')
            SessionPCAllocation.objects.create(session=s, pc=self.target)
        for n in range(3):
            SessionCheckIn.objects.create(session=session, id_number=f'A-{n}', pc=self.target)
        html = self.confirm()
        self.assertEqual(html.count("so it can't be deleted"), 1)          # said once, not repeated
        self.assertIn("DEL-1 has 15 past reservations and 3 attendance records, so it can't be deleted.", html)
        self.assertIn('Deactivate instead', html)
        self.assertIn('Retire instead', html)
        self.assertNotIn('>Confirm<', html)
        self.assertNotIn('is assigned to', html)                         # the old repeated text is gone

    def test_allowed_dialog_lists_equipment_and_escapes_the_pc_id(self):
        PC.objects.filter(pk=self.target.pk).update(pc_id='<b>X</b>')   # PC ID max length is 10
        InventoryItem.objects.create(name='Mouse <i>', category='Peripheral', quantity=1, condition='good',
                                     lab=self.lab, asset_type='mouse', asset_tag='MS-DEL-1', assigned_pc=self.target)
        html = self.confirm()
        self.assertNotIn('<b>X</b>', html)
        self.assertNotIn('Mouse <i>', html)
        self.assertIn('&lt;b&gt;X&lt;/b&gt; has no history and will be permanently deleted. This item will stay in Del Lab with no PC.', html)
        self.assertIn('>Confirm<', html)

    def test_edit_modal_offers_the_lifecycle_actions(self):
        html = self.client.get(reverse('pc_edit', args=[self.target.pk]), HTTP_X_REQUESTED_WITH='XMLHttpRequest').content.decode()
        for action in ('deactivate', 'retire', 'delete'):
            self.assertIn(reverse('pc_lifecycle', args=[self.target.pk, action]), html)
        self.assertNotIn("This PC can\\'t be deleted", html)
        self.assertNotIn('Yes, delete PC', html)
