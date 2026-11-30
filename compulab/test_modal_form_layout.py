"""Layout fix for four Admin form modals (Add laboratory, Reset password,
Add equipment, Log a reservation from the calendar): same fields, forms
still submit, one close control in the reservation modal, full pages work."""
import re
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from labs.models import PC, InventoryItem, Lab
from scheduling.models import SessionRequest

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class ModalFormLayoutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21))
        for i in range(1, 7):
            PC.objects.create(lab=cls.lab, pc_id=f'L01-{i}')
        cls.admin = User.objects.create_user(email='mfl-admin@x.test', password='pw-12345678', role='admin',
                                             email_verified=True)
        cls.inst = User.objects.create_user(email='mfl-inst@x.test', password='pw-12345678', role='instructor',
                                            email_verified=True, first_name='Ina', last_name='Structor',
                                            id_number='INS-0001')
        cls.throwaway = User.objects.create_user(email='mfl-throw@x.test', password='old-pass-123',
                                                 role='instructor', email_verified=True)

    def setUp(self):
        self.client.force_login(self.admin)

    def urls(self):
        return {
            'add_lab': reverse('lab_create'),
            'reset_pw': reverse('user_reset_password', args=[self.throwaway.pk]),
            'add_equipment': reverse('inventory_create'),
            'reservation': reverse('request_new') + '?date=' + (timezone.localdate() + timedelta(days=7)).isoformat(),
        }

    def test_modals_and_full_pages_load_with_every_form_field(self):
        for key, url in self.urls().items():
            for headers in (MODAL, {}):
                r = self.client.get(url, **headers)
                self.assertEqual(r.status_code, 200, key)
                body = r.content.decode()
                for bound in r.context['form']:
                    if bound.is_hidden:
                        continue
                    self.assertIn(f'name="{bound.html_name}"', body, f'{key}: {bound.html_name}')
                    self.assertIn(f'id="{bound.auto_id}"', body, f'{key}: {bound.auto_id}')
                self.assertIn('Cancel', body, key)

    def test_reservation_modal_has_one_close_control(self):
        modal = self.client.get(self.urls()['reservation'], **MODAL).content.decode()
        # the shared band X lives in base.html (not in this response): the
        # loaded template itself has no close button or X icon any more
        self.assertNotIn('#icon-x', modal)
        self.assertNotIn('aria-label="Close', modal)
        self.assertIsNone(re.search(r'>\s*Close\s*</a>', modal))
        self.assertIn('id="request-form-heading"', modal)          # kept for the Walk-in label script
        full = self.client.get(self.urls()['reservation']).content.decode()
        self.assertIn('Back to requests', full)                      # full page: Back, not an X
        self.assertNotIn('aria-label="Close reservation form"', full)

    def test_sizes_and_full_width_cards(self):
        reset = self.client.get(self.urls()['reset_pw'], **MODAL).content.decode()
        self.assertIn('data-modal-size="sm"', reset)
        for key in ('add_lab', 'reset_pw', 'add_equipment'):
            modal = self.client.get(self.urls()[key], **MODAL).content.decode()
            self.assertNotIn('class="card" style="max-width', modal, key)   # fills the modal
            full = self.client.get(self.urls()[key]).content.decode()
            self.assertIn('class="card" style="max-width', full, key)       # readable width on the page
            self.assertIn('<h1>', full, key)

    def test_forms_still_submit_from_the_modal(self):
        u = self.urls()
        r = self.client.post(u['add_lab'], {'name': 'Lab 99', 'location': 'Bldg B', 'opening_time': '07:00',
                                             'closing_time': '20:00'}, **MODAL)
        self.assertEqual(r.json().get('success'), True)
        self.assertTrue(Lab.objects.filter(name='Lab 99').exists())

        r = self.client.post(u['reset_pw'], {'password1': 'N3w-Strong-pass!', 'password2': 'N3w-Strong-pass!'}, **MODAL)
        self.assertEqual(r.json().get('success'), True)
        self.throwaway.refresh_from_db()
        self.assertTrue(self.throwaway.check_password('N3w-Strong-pass!'))

        r = self.client.post(u['add_equipment'], {'name': 'Projector X', 'category': 'Display', 'quantity': 2,
                                                  'asset_type': 'other',
                                                  'condition': 'good', 'lab': self.lab.pk, 'last_checked': ''}, **MODAL)
        self.assertEqual(r.json().get('success'), True)
        self.assertTrue(InventoryItem.objects.filter(name='Projector X').exists())

        day = timezone.localdate() + timedelta(days=7)
        r = self.client.post(u['reservation'], {
            'requester_type': 'instructor', 'requester_id_number': 'INS-0001', 'requester_name': 'Ina Structor',
            'lab': self.lab.pk, 'subject': 'Calendar booking', 'date': day.isoformat(), 'start_time': '13:00',
            'end_time': '14:00', 'student_count': 5, 'notes': ''}, **MODAL)
        self.assertEqual(r.json().get('success'), True)   # JSON success -> the page reloads (calendar refresh)
        self.assertTrue(SessionRequest.objects.filter(subject='Calendar booking', date=day).exists())

    def test_walk_in_from_the_calendar_modal_still_saves(self):
        day = timezone.localdate() + timedelta(days=7)
        r = self.client.post(self.urls()['reservation'], {
            'requester_type': 'walk_in', 'requester_id_number': 'INS-0001', 'requester_name': 'Ina Structor',
            'lab': self.lab.pk, 'subject': 'Walk-in use', 'date': day.isoformat(), 'start_time': '15:00',
            'end_time': '16:00', 'student_count': 0, 'pcs_requested': 2, 'notes': 'two PCs'}, **MODAL)  # hidden field still posts 0
        self.assertEqual(r.json().get('success'), True)
        self.assertTrue(SessionRequest.objects.filter(subject='Walk-in use', requester_type='walk_in').exists())

    def test_reservation_modal_footer_is_outside_the_scrolling_fields(self):
        modal = self.client.get(self.urls()['reservation'], **MODAL).content.decode()
        self.assertNotIn('{#', modal)
        self.assertNotIn('#}', modal)
        # walk the markup: the button bar is a direct child of the <form>,
        # after the scrolling .cl-res-fields area (which holds every field)
        from html.parser import HTMLParser

        class Walk(HTMLParser):
            VOID = {'input', 'br', 'img', 'hr', 'meta', 'link', 'source', 'use', 'path'}

            def __init__(self):
                super().__init__()
                self.stack, self.found = [], {}

            def handle_starttag(self, tag, attrs):
                cls = dict(attrs).get('class') or ''
                classes = [c for (t, c) in self.stack]
                if 'form-actions' in cls.split():
                    self.found['actions_ancestors'] = classes[:]
                for name in ('id_notes', 'id_end_time'):
                    if dict(attrs).get('id') == name:
                        self.found[name] = classes[:]
                if tag in self.VOID:
                    return
                self.stack.append((tag, cls))

            def handle_endtag(self, tag):
                if tag in self.VOID:
                    return
                for i in range(len(self.stack) - 1, -1, -1):
                    if self.stack[i][0] == tag:
                        del self.stack[i:]
                        break

        w = Walk()
        w.feed(modal)
        self.assertNotIn('cl-res-fields', w.found['actions_ancestors'])
        self.assertIn('card cl-reservation-card', w.found['actions_ancestors'])   # still inside the form card
        self.assertIn('cl-res-fields', w.found['id_notes'])
        self.assertIn('cl-res-fields', w.found['id_end_time'])
        self.assertEqual(modal.count('type="submit"'), 1)
        self.assertIn('>Cancel</a>', modal)
        # full page keeps its heading, Back link and buttons
        full = self.client.get(self.urls()['reservation']).content.decode()
        self.assertIn('Back to requests', full)
        self.assertIn('id="request-form-heading"', full)
        self.assertIn('Log reservation', full)
