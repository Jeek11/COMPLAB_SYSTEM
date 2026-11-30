"""One close control per modal: the shared header X (it lives in base.html,
not in a modal response). Templates opened as modals must not add their own
Close / Back / x button; the same templates as full pages keep theirs.
Form modals keep Cancel."""
import re
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from labs.models import PC, Lab
from scheduling.models import SessionRequest

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
# any extra close control a template could render inside the modal body
EXTRA_CLOSE = re.compile(
    r'&times;|aria-label="Close|>\s*Close\s*</(a|button)>|</svg>\s*Close\s*</a>'
    r'|>\s*(?:<svg[^>]*>.*?</svg>)?\s*Back(?: to [^<]+)?\s*</a>', re.S)


def extra_close_controls(html):
    return [m.group(0)[-40:] for m in EXTRA_CLOSE.finditer(html)]


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class ModalCloseControlTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab = Lab.objects.create(name='Lab Alpha', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name='Lab Beta', opening_time=time(7), closing_time=time(21))
        cls.pc = PC.objects.create(lab=cls.lab, pc_id='A-01', status='online')
        PC.objects.create(lab=cls.lab, pc_id='A-02', status='online')
        cls.admin = mk(email='cc-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ic = mk(email='cc-ic@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab,
                    email_verified=True)
        cls.inst = mk(email='cc-inst@x.test', password='pw-12345678', role='instructor', email_verified=True,
                      first_name='Ina', last_name='Structor', id_number='INS-9')
        cls.req = SessionRequest.objects.create(
            instructor=cls.inst, requester_name='Ina Structor', lab=cls.lab, subject='Workshop',
            date=timezone.localdate() + timedelta(days=7), start_time=time(13), end_time=time(14))

    def get(self, user, url, modal):
        self.client.force_login(user)
        r = self.client.get(url, **(MODAL if modal else {}))
        self.assertEqual(r.status_code, 200, url)
        return r.content.decode()

    def test_access_tools_have_one_close_control_as_admin_and_incharge(self):
        for name in ('override_checkin', 'manual_unlock'):
            url = reverse(name)
            for user in (self.admin, self.ic):
                body = self.get(user, url, modal=True)
                self.assertEqual(extra_close_controls(body), [], f'{name} modal ({user.role})')
                full = self.get(user, url, modal=False)
                self.assertIn('Close</a>', full, f'{name} full page keeps its Close ({user.role})')
            # Admin picks a lab: the reloaded modal content (same URL + ?lab=)
            # lists the PCs and still adds no close control of its own
            picked = self.get(self.admin, f'{url}?lab={self.lab.pk}', modal=True)
            self.assertIn('A-01', picked, name)
            self.assertEqual(extra_close_controls(picked), [], f'{name} after choosing a lab')
            self.assertIn('Cancel', picked, f'{name} form keeps Cancel')

    def test_lab_picker_and_locked_lab_are_kept(self):
        for name in ('override_checkin', 'manual_unlock'):
            admin = self.get(self.admin, reverse(name), modal=True)
            self.assertIn('id="lab"', admin)                                   # Admin still picks a lab
            self.assertIn("openAppModal(url, this)", admin)                     # ...and it reloads in the modal
            ic = self.get(self.ic, reverse(name), modal=True)
            self.assertNotIn('id="lab"', ic)                                   # In-Charge: locked, no picker
            self.assertIn('data-modal-meta="Lab Alpha"', ic)                   # locked lab shown in the band
            self.assertIn('A-01', ic)                                          # own lab's PCs listed directly
            self.assertNotIn('Lab Beta', ic)

    def test_other_modal_templates_add_no_close_control(self):
        cases = [
            (self.admin, reverse('user_import')),
            (self.admin, reverse('pc_create')),
            (self.admin, reverse('pc_edit', args=[self.pc.pk])),
            (self.admin, reverse('request_edit', args=[self.req.pk])),
            (self.admin, reverse('notification_settings')),
        ]
        for user, url in cases:
            body = self.get(user, url, modal=True)
            self.assertEqual(extra_close_controls(body), [], url)
            self.assertIn('Cancel', body, f'{url}: form modal keeps Cancel')

    def test_full_pages_keep_their_back_links(self):
        self.assertIn('Back to request', self.get(self.admin, reverse('request_edit', args=[self.req.pk]), modal=False))
        settings_page = self.get(self.admin, reverse('notification_settings'), modal=False)
        self.assertRegex(settings_page, r'</svg> Back</a>')
