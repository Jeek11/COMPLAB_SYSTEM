"""Modal footers: detail modals have no "Back to ..." (the header X closes them),
full pages keep it; forms and confirmations keep Cancel; no double arrows."""
import re
from datetime import time, timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from issues.models import Issue
from labs.models import EquipmentIssue, InventoryItem, Lab
from scheduling.models import ClassRoster, SessionRequest

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
BACK = re.compile(r'>\s*(?:<svg[^>]*>.*?</svg>)?\s*Back(?: to [^<]+)?</a>', re.S)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class ModalFooterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21))
        cls.admin = mk(email='mf-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ic = mk(email='mf-ic@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab, email_verified=True)
        cls.inst = mk(email='mf-inst@x.test', password='pw-12345678', role='instructor', email_verified=True,
                      first_name='Ina', last_name='Structor')
        cls.issue = Issue.objects.create(lab=cls.lab, reported_by=cls.inst, title='Monitor dead')
        cls.assigned = Issue.objects.create(lab=cls.lab, reported_by=cls.ic, title='Assigned one',
                                            assigned_technician=cls.inst, status='assigned')
        cls.item = InventoryItem.objects.create(name='UPS', category='UPS', quantity=1, condition='good', lab=cls.lab)
        cls.eq = EquipmentIssue.objects.create(equipment=cls.item, reporter=cls.ic, description='Beeping')
        cls.roster = ClassRoster.objects.create(name='IS 101', course_code='IS101', lab=cls.lab, instructor=cls.inst,
                                                approval_status='approved')
        d = timezone.localdate() + timedelta(days=7)
        cls.req = SessionRequest.objects.create(instructor=cls.inst, requester_name='Ina Structor', lab=cls.lab,
                                                subject='Workshop', date=d, start_time=time(13), end_time=time(14))

    def page(self, user, name, args, modal):
        self.client.force_login(user)
        r = self.client.get(reverse(name, args=args), **(MODAL if modal else {}))
        self.assertEqual(r.status_code, 200, name)
        return r.content.decode()

    def test_detail_modals_have_no_back_but_full_pages_do(self):
        cases = [(self.admin, 'issue_detail', [self.issue.pk]), (self.inst, 'my_issue_detail', [self.issue.pk]),
                 (self.inst, 'my_issue_detail', [self.assigned.pk]), (self.admin, 'inventory_detail', [self.item.pk]),
                 (self.ic, 'equipment_issue_detail', [self.eq.pk]), (self.admin, 'request_detail', [self.req.pk]),
                 (self.admin, 'roster_detail', [self.roster.pk])]
        for user, name, args in cases:
            self.assertIsNone(BACK.search(self.page(user, name, args, modal=True)), f'{name} modal')
            self.assertIsNotNone(BACK.search(self.page(user, name, args, modal=False)), f'{name} full page')

    def test_real_footer_actions_stay_in_the_modal(self):
        body = self.page(self.inst, 'my_issue_detail', [self.issue.pk], modal=True)
        self.assertIn(reverse('my_issue_delete', args=[self.issue.pk]), body)   # Delete report kept
        Issue.objects.filter(pk=self.issue.pk).update(status='resolved', resolved_at=timezone.now())
        body = self.page(self.admin, 'issue_detail', [self.issue.pk], modal=True)
        self.assertIn(reverse('issue_archive', args=[self.issue.pk]), body)     # Archive kept
        self.assertIn(reverse('issue_delete', args=[self.issue.pk]), body)      # Delete kept

    def test_forms_and_confirmations_keep_cancel(self):
        for user, name, args in ((self.admin, 'issue_create', []), (self.admin, 'issue_update', [self.issue.pk]),
                                 (self.admin, 'inventory_create', []), (self.admin, 'roster_create', []),
                                 (self.admin, 'user_create', []), (self.admin, 'request_edit', [self.req.pk]),
                                 (self.admin, 'inventory_delete', [self.item.pk]),
                                 (self.admin, 'user_delete', [self.ic.pk])):
            self.assertIn('Cancel', self.page(user, name, args, modal=True), name)

    def test_no_icon_plus_text_double_arrows(self):
        root = Path(settings.BASE_DIR) / 'compulab' / 'templates'
        double = re.compile(r'icon-arrow-left"/></svg>\s*(←|&larr;)|icon-arrow-right"/></svg>[^<]*→|← ←')
        offenders = [str(p) for p in root.rglob('*.html')
                     if '.backup' not in p.name and double.search(p.read_text(encoding='utf-8', errors='ignore'))]
        self.assertEqual(offenders, [])
