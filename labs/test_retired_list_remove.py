"""Inventory -> Retired Equipment: "Remove Selected" (replaced records only,
list visibility only) and Export Excel / PDF (every retired record in scope).

Chain from the reported Lab 01 case: MON-001 (a keyboard on PC 01) was
retired and replaced by "keyboard 001" (recorded with Replacement For), which
was later retired too and is awaiting its own replacement."""
import re
import zlib
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from labs.models import PC, AssetMovement, InventoryItem, Lab, MaintenanceLog
from labs.pc_restrictions import blockers

User = get_user_model()
AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


def pdf_text(content):
    """Text of a reportlab PDF (its content streams are Flate-compressed)."""
    import base64
    out = []
    for stream in re.findall(rb'stream\r?\n(.*?)endstream', content, re.S):
        data = stream.strip()
        if data.endswith(b'~>'):                       # reportlab: ASCII85 (end marker only) then Flate
            try:
                data = base64.a85decode(data[:-2])
            except ValueError:
                pass
        try:
            out.append(zlib.decompress(data).decode('latin-1'))
        except zlib.error:
            out.append(data.decode('latin-1', 'ignore'))
    # the shown text: every "(...) Tj" run, so a value wrapped over two lines reads as one
    return ' '.join(re.findall(r'\((.*?)\) Tj', ' '.join(out)))


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False,
                   CLOUD_SYNC_ROLE='edge')
class RetiredListRemoveTests(TestCase):
    ORIGINAL, FIRST = 'MON-001', 'keyboard 001'

    def setUp(self):
        self.admin = User.objects.create_user(email='rl-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.lab = Lab.objects.create(name='Lab 01')
        self.lab2 = Lab.objects.create(name='Lab 02')
        self.incharge = User.objects.create_user(email='rl-ic@x.test', password='pw-12345678', role='incharge',
                                                 assigned_lab=self.lab, email_verified=True)
        self.other_ic = User.objects.create_user(email='rl-ic2@x.test', password='pw-12345678', role='incharge',
                                                 assigned_lab=self.lab2, email_verified=True)
        self.instructor = User.objects.create_user(email='rl-in@x.test', password='pw-12345678',
                                                   role='instructor', email_verified=True)
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC 01', ip_address='192.0.2.81', status='offline')
        self.client.force_login(self.admin)

        # MON-001 on PC 01 -> retired -> replaced by keyboard 001 -> keyboard 001 retired
        self.original = InventoryItem.objects.create(
            asset_type='keyboard', asset_tag=self.ORIGINAL, name='Apple', category='Keyboard', quantity=1,
            condition='good', lab=self.lab, assigned_pc=self.pc)
        MaintenanceLog.objects.create(equipment=self.original, pc=self.pc, maintenance_date=timezone.localdate(),
                                      problem='Sticky keys', completed=True, outcome='not_fixed')
        self.retire(self.original)
        r = self.client.post(reverse('inventory_create'), {
            'asset_type': 'keyboard', 'asset_tag': self.FIRST, 'name': 'Keyboard', 'lab': str(self.lab.pk),
            'assigned_pc': str(self.pc.pk), 'quantity': '1', 'condition': 'good', 'registration_token': 'kb1',
            'replacement_for': str(self.original.pk)}, **AJAX)
        self.assertTrue(r.json()['success'])
        self.first = InventoryItem.objects.get(asset_tag=self.FIRST)
        self.retire(self.first)
        # a retired record in another laboratory (scope checks)
        self.far = InventoryItem.objects.create(
            asset_type='mouse', asset_tag='MS-FAR', name='Mouse', category='Mouse', quantity=1, condition='good',
            lab=self.lab2, status='retired', retired_at=timezone.now())
        self.original.refresh_from_db()

    # ------------------------------------------------------------------ helpers
    def retire(self, item):
        r = self.client.post(reverse('inventory_status_update', args=[item.pk]),
                             {'status': 'retired', 'reason': 'Broken', 'next': 'detail'}, **AJAX)
        self.assertTrue(r.json()['success'])

    def page(self, **params):
        return self.client.get(reverse('inventory_retired'), params)

    def checkbox(self, html, item):
        match = re.search(rf'<input class="retired-row-check" type="checkbox" value="{item.pk}"[^>]*>', html)
        self.assertIsNotNone(match, item)
        return match.group(0)

    def remove(self, *items, user=None, **extra):
        if user:
            self.client.force_login(user)
        return self.client.post(reverse('inventory_retired_remove'),
                                {'selected': [str(i.pk) for i in items], **extra})

    def messages_of(self, response):
        from django.contrib.messages import get_messages
        return ' '.join(str(m) for m in get_messages(response.wsgi_request))

    def restriction_snapshot(self):
        self.pc.refresh_from_db()
        rows = {r['pc_id']: r for r in self.client.get(reverse('pc_status_api')).json()['pcs']}
        return (self.pc.condition, self.pc.condition_reason, blockers(self.pc.pk),
                [b['label'] for b in rows['PC 01']['restrictions']], self.pc.status)

    def history_snapshot(self, item):
        item.refresh_from_db()
        return (item.status, item.retired_at, item.retired_by_id, item.retirement_reason, item.updated_at,
                list(item.movements.order_by('pk').values_list('pk', 'kind', 'from_pc_id', 'related_asset_id')),
                list(item.maintenance_logs.order_by('pk').values_list('pk', 'completed', 'outcome')))

    # ------------------------------------------------------------------ eligibility on the page
    def test_only_replaced_records_are_selectable(self):
        html = self.page().content.decode()
        original_cb = self.checkbox(html, self.original)
        first_cb = self.checkbox(html, self.first)
        self.assertNotIn('disabled', original_cb)                         # MON-001: replaced -> eligible
        self.assertIn(f'data-tag="{self.ORIGINAL}"', original_cb)
        self.assertIn('disabled', first_cb)                               # keyboard 001: awaiting
        self.assertIn('Awaiting replacement', html[html.index(first_cb):html.index(first_cb) + 400])
        enabled = re.findall(r'<input class="retired-row-check" type="checkbox" value="\d+" data-tag', html)
        self.assertEqual(len(enabled), 1)                                 # "Select all" can only pick MON-001
        self.assertIn('id="retired-remove-btn" disabled', html)           # off until something is selected
        self.assertIn('Replaced by keyboard 001', html)

    # ------------------------------------------------------------------ the chain
    def test_remove_hides_only_the_row_and_keeps_everything_else(self):
        before_restriction = self.restriction_snapshot()
        self.assertEqual(before_restriction[3], ['Missing required keyboard'])
        before_history = self.history_snapshot(self.original)

        r = self.remove(self.original)
        self.assertEqual(r.status_code, 302)
        self.assertIn(f'Removed from this list: {self.ORIGINAL}', self.messages_of(r))

        listed = list(self.page().context['items'])
        self.assertEqual([i.pk for i in listed if i.lab_id == self.lab.pk], [self.first.pk])   # only keyboard 001
        self.assertEqual(self.page().context['removed_count'], 1)

        self.assertEqual(self.history_snapshot(self.original), before_history)  # record + history untouched
        self.assertTrue(AssetMovement.objects.filter(asset=self.original, kind='replaced', related_asset=self.first).exists())
        self.assertTrue(AssetMovement.objects.filter(asset=self.first, kind='replacement', related_asset=self.original).exists())
        self.assertEqual(self.client.get(reverse('inventory_detail', args=[self.original.pk]), **AJAX).status_code, 200)
        self.assertEqual(self.restriction_snapshot(), before_restriction)       # still one keyboard warning

    # ------------------------------------------------------------------ server-side rechecks
    def test_awaiting_or_mixed_selection_changes_nothing(self):
        for selection in ((self.first,), (self.original, self.first)):
            r = self.remove(*selection, q='x', type='keyboard')
            self.assertIn('awaiting replacement', self.messages_of(r))
            self.assertIn('Nothing was removed', self.messages_of(r))
            self.assertIn('selected=', r.url)                                   # selection kept on the page
            self.assertIn('q=x', r.url)
        self.assertFalse(InventoryItem.objects.filter(retired_list_hidden=True).exists())

    def test_scope_and_stale_selections_are_refused(self):
        r = self.remove(self.original, user=self.other_ic)                     # other lab's In-Charge
        self.assertIn('outside your laboratory', self.messages_of(r))
        r = self.remove(self.far, user=self.incharge)                          # other lab's record
        self.assertIn('Nothing was removed', self.messages_of(r))
        self.assertFalse(InventoryItem.objects.filter(retired_list_hidden=True).exists())
        self.client.force_login(self.instructor)
        self.assertEqual(self.client.post(reverse('inventory_retired_remove'), {'selected': [self.original.pk]})
                         .status_code, 403)
        self.assertEqual(self.client.get(reverse('inventory_retired_remove')).status_code, 405)
        # own lab In-Charge may remove; a second submit of the same row is refused
        self.assertIn('Removed from this list', self.messages_of(self.remove(self.original, user=self.incharge)))
        r = self.remove(self.original)
        self.assertIn('no longer listed', self.messages_of(r))
        r = self.client.post(reverse('inventory_retired_remove'), {'selected': ['abc']})
        self.assertIn('Select at least one', self.messages_of(r))

    # ------------------------------------------------------------------ exports
    def test_exports_include_every_retired_record_in_scope(self):
        self.remove(self.original)
        params = {'q': 'nothing-matches', 'type': 'mouse', 'lab': str(self.lab2.pk), 'page': '3',
                  'ids': [str(self.far.pk)]}                                     # all must be ignored

        from openpyxl import load_workbook
        xlsx = self.client.get(reverse('inventory_retired_export'), {**params, 'format': 'xlsx'})
        rows = list(load_workbook(BytesIO(xlsx.content)).active.iter_rows(min_row=4, values_only=True))
        by_tag = {row[0]: row for row in rows}
        self.assertEqual(set(by_tag), {self.ORIGINAL, self.FIRST, 'MS-FAR'})    # admin: every lab, removed row too
        self.assertEqual(by_tag[self.ORIGINAL][8], self.FIRST)                  # Replaced By
        self.assertEqual(by_tag[self.FIRST][8], 'Awaiting replacement')

        pdf = self.client.get(reverse('inventory_retired_export'), {**params, 'format': 'pdf'})
        self.assertTrue(pdf.content.startswith(b'%PDF'))
        text = pdf_text(pdf.content)
        for tag in (self.ORIGINAL, self.FIRST, 'MS-FAR'):
            self.assertIn(tag, text)

        # a Lab In-Charge exports their own laboratory only
        self.client.force_login(self.incharge)
        xlsx = self.client.get(reverse('inventory_retired_export'), {'format': 'xlsx'})
        tags = {row[0] for row in load_workbook(BytesIO(xlsx.content)).active.iter_rows(min_row=4, values_only=True)}
        self.assertEqual(tags, {self.ORIGINAL, self.FIRST})
        self.assertNotIn('MS-FAR', pdf_text(self.client.get(reverse('inventory_retired_export'), {'format': 'pdf'}).content))
