"""A Lab In-Charge works only in their own lab: no "All labs" option and no
other lab in any filter or dropdown, tampered lab ids ignored/rejected,
exports name their lab, and an In-Charge with no lab sees a notice + nothing."""
import re
from datetime import time, timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from issues.models import Issue
from labs.models import EquipmentIssue, InventoryItem, Lab, PC
from scheduling.models import ClassRoster, Session, SessionRequest

User = get_user_model()
ALL_LABS_OPTION = re.compile(r'<option[^>]*>\s*All [Ll]abs', re.I)
OTHER = 'Zeta Lab'   # the other lab's name: must never show up for the Lab 01 In-Charge
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
# Filter bars that had a Lab / Laboratory filter (Admin keeps it; In-Charge has none).
FILTER_PAGES = ['issues', 'inventory', 'analytics', 'report_lab_utilization', 'report_equipment_status',
                'report_attendance', 'view_schedule', 'manual_unlock', 'override_checkin']
LAB_FILTER = re.compile(r'<label[^>]*>\s*(Lab|Laboratory)\s*</label>\s*<select[^>]*name="lab"', re.I)

IC_PAGES = [  # (url name, needs args) every In-Charge page with a lab filter or dropdown
    # (inventory_status_list is now a redirect to 'inventory'; checked in test_old_equipment_status_url)
    'issues', 'issue_create', 'inventory', 'maintenance_logs', 'repair_history',
    # (equipment_issue_report now redirects to issue_create, which is checked;
    #  equipment_issues now redirects to Manage Issues: test_old_reported_issues_url_...)
    'analytics', 'report_lab_utilization', 'report_equipment_status',
    'report_instructor_usage', 'report_attendance', 'report_maintenance', 'schedule', 'view_schedule',
    'manage_requests', 'request_new', 'roster_list', 'roster_create', 'pc_status', 'pc_activity_log',
    'manual_unlock', 'override_checkin', 'notification_compose', 'incharge_dashboard', 'lab_schedule', 'alerts',
]
IC_EXPORTS = [('report_lab_utilization_export', 'format=excel'), ('report_equipment_status_export', 'format=excel'),
              ('report_instructor_usage_export', 'format=excel'), ('report_attendance_export', 'format=excel'),
              ('report_maintenance_export', 'format=excel'), ('analytics_export', 'format=excel'),
              ('pc_status_export', 'format=excel'), ('export_pc_activity_log', 'format=excel'),
              ('issues_export', 'format=xlsx'), ('view_schedule_export_excel', '')]


def xlsx_text(response):
    from openpyxl import load_workbook
    wb = load_workbook(BytesIO(response.content))
    return ' '.join(str(v) for ws in wb.worksheets for row in ws.iter_rows(values_only=True) for v in row if v is not None)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class InchargeLabLockTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab1 = Lab.objects.create(name='Alpha Lab', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name=OTHER, opening_time=time(7), closing_time=time(21))
        cls.admin = mk(email='ll-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ic1 = mk(email='ll-ic1@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab1,
                     email_verified=True, first_name='Ian', last_name='Alpha')
        cls.ic2 = mk(email='ll-ic2@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab2,
                     email_verified=True, first_name='Zed', last_name='Zeta')
        cls.nolab = mk(email='ll-nolab@x.test', password='pw-12345678', role='incharge', email_verified=True)
        cls.inst = mk(email='ll-inst@x.test', password='pw-12345678', role='instructor', email_verified=True,
                      first_name='Ina', last_name='Structor', id_number='INS-L')
        cls.pc1 = PC.objects.create(lab=cls.lab1, pc_id='ALPHA-PC', status='online', ip_address='192.0.2.41')
        cls.pc2 = PC.objects.create(lab=cls.lab2, pc_id='ZETA-PC', status='online', ip_address='192.0.2.42')
        cls.item1 = InventoryItem.objects.create(name='ALPHA-ITEM', asset_type='monitor', category='Monitor', quantity=1, condition='good', lab=cls.lab1)
        cls.item2 = InventoryItem.objects.create(name='ZETA-ITEM', asset_type='monitor', category='Monitor', quantity=1, condition='good', lab=cls.lab2)
        Issue.objects.create(lab=cls.lab2, reported_by=cls.inst, title='ZETA-ISSUE')
        cls.r1 = ClassRoster.objects.create(name='ALPHA-ROSTER', course_code='A1', lab=cls.lab1, instructor=cls.inst,
                                            approval_status='approved')
        cls.r2 = ClassRoster.objects.create(name='ZETA-ROSTER', course_code='Z1', lab=cls.lab2, instructor=cls.inst,
                                            approval_status='approved')
        d = timezone.localdate() + timedelta(days=7)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        cls.day = d
        cls.s1 = Session.objects.create(lab=cls.lab1, instructor=cls.inst, subject='ALPHA-SESSION', date=d,
                                        start_time=time(9), end_time=time(10), reservation_code='LLA1')
        Session.objects.create(lab=cls.lab2, instructor=cls.inst, subject='ZETA-SESSION', date=d,
                               start_time=time(9), end_time=time(10), reservation_code='LLZ1')
        SessionRequest.objects.create(instructor=cls.inst, requester_name='Ina Structor', lab=cls.lab2,
                                      subject='ZETA-REQUEST', date=d, start_time=time(13), end_time=time(14))

    def html(self, name, query='', args=None):
        response = self.client.get(reverse(name, args=args or []) + query)
        self.assertEqual(response.status_code, 200, f'{name}{query}')
        return response.content.decode()

    # ------------------------------------------------------------ 1. no "All labs", no other lab
    def test_incharge_pages_show_only_their_lab(self):
        self.client.force_login(self.ic1)
        for name in IC_PAGES + ['session_edit']:
            args = [self.s1.pk] if name == 'session_edit' else None
            body = self.html(name, args=args)
            self.assertIsNone(ALL_LABS_OPTION.search(body), f'"All labs" option on {name}')
            for leak in (OTHER, 'ZETA-'):
                self.assertNotIn(leak, body, f'{leak} on {name}')
        # Filter bars have no Lab field at all for an In-Charge (one lab only); the
        # lab is named once in the page subtitle instead. (Was: read-only lab text.)
        for name in FILTER_PAGES:
            body = self.html(name)
            self.assertNotIn('class="form-control locked-lab-field"', body, name)
            self.assertIsNone(LAB_FILTER.search(body), f'Lab filter on {name}')
            self.assertIn('Alpha Lab', body, name)
        # Forms keep the read-only lab so they see where the record is saved.
        for name, args in (('issue_create', None), ('roster_create', None), ('request_new', None),
                           ('notification_compose', None), ('session_edit', [self.s1.pk])):
            self.assertIn('<div class="form-control locked-lab-field" aria-readonly="true">Alpha Lab</div>',
                          self.html(name, args=args), name)

    def test_tampered_lab_param_on_pages_and_exports(self):
        self.client.force_login(self.ic1)
        for query in (f'?lab={self.lab2.pk}', '?lab=abc'):
            for name in IC_PAGES:
                body = self.html(name, query)
                self.assertNotIn('ZETA-', body, f'{name}{query}')
            for name, fmt in IC_EXPORTS:
                r = self.client.get(reverse(name) + query + ('&' + fmt if fmt else ''))
                self.assertEqual(r.status_code, 200, f'{name}{query}')
                text = xlsx_text(r)
                self.assertNotIn('ZETA-', text, name)
                self.assertNotIn(OTHER, text, name)

    def test_export_headers_name_their_lab(self):
        self.client.force_login(self.ic1)
        for name, fmt in IC_EXPORTS[:-1]:  # schedule excel has a Lab column instead of a header line
            text = xlsx_text(self.client.get(reverse(name) + '?' + fmt))
            self.assertIn('Laboratory: Alpha Lab', text, name)
        self.client.force_login(self.admin)  # Admin exports unchanged
        self.assertNotIn('Laboratory:', xlsx_text(self.client.get(reverse('report_equipment_status_export') + '?format=excel')))

    # ------------------------------------------------------------ 2. form dropdowns: own lab, read-only; tampered ids rejected
    def test_dependent_dropdowns_are_their_lab_only(self):
        self.client.force_login(self.ic1)
        form = self.client.get(reverse('issue_create')).context['form']
        self.assertEqual(list(form.fields['lab'].queryset), [self.lab1])
        self.assertEqual(list(form.fields['pc'].queryset), [self.pc1])
        self.assertNotIn(self.ic2, form.fields['assigned_technician'].queryset)
        form = self.client.get(reverse('session_edit', args=[self.s1.pk])).context['form']
        self.assertEqual(list(form.fields['roster'].queryset), [self.r1])
        form = self.client.get(reverse('notification_compose')).context['form']
        self.assertEqual(list(form.fields['reminder_lab'].queryset), [self.lab1])
        self.assertEqual(list(form.fields['maintenance_equipment'].queryset), [self.item1])
        # equipment to link a report to (Phase 3: on the issue form)
        assets = list(self.client.get(reverse('issue_create')).context['form'].fields['asset'].queryset)
        self.assertIn(self.item1, assets)
        self.assertFalse([a for a in assets if a.lab_id != self.lab1.pk])

    def test_posting_another_labs_id_is_rejected(self):
        self.client.force_login(self.ic1)
        lab2 = self.lab2.pk
        self.client.post(reverse('issue_create'), {'lab': lab2, 'pc': '', 'title': 'TAMPER-ISSUE', 'description': 'x',
                                                   'issue_type': 'other', 'priority': 'low',
                                                   'assigned_technician': self.inst.pk, 'status': 'open'})
        self.assertFalse(Issue.objects.filter(title='TAMPER-ISSUE').exists())
        self.client.post(reverse('request_new'), {'requester_type': 'instructor', 'requester_name': 'Ina Structor',
                                                  'requester_id_number': 'INS-L', 'lab': lab2, 'subject': 'TAMPER-REQ',
                                                  'date': self.day, 'start_time': '15:00', 'end_time': '16:00',
                                                  'student_count': 1})
        self.assertFalse(SessionRequest.objects.filter(subject='TAMPER-REQ').exists())
        self.client.post(reverse('roster_create'), {'course_code': 'TAMPER', 'lab': lab2, 'status': 'active'})
        self.assertFalse(ClassRoster.objects.filter(course_code='TAMPER').exists())
        self.client.post(reverse('session_edit', args=[self.s1.pk]), {'lab': lab2, 'subject': 'TAMPER-SESSION'})
        self.s1.refresh_from_db()
        self.assertEqual((self.s1.lab_id, self.s1.subject), (self.lab1.pk, 'ALPHA-SESSION'))
        self.client.post(reverse('equipment_issue_report'), {'equipment': self.item2.pk, 'description': 'TAMPER-EQ'})
        self.assertFalse(EquipmentIssue.objects.filter(description='TAMPER-EQ').exists())
        r = self.client.post(reverse('notification_compose'), {'notification_type': 'session_reminder',
                                                               'target_audience': 'all', 'reminder_lab': lab2,
                                                               'reminder_date': self.day, 'reminder_time': '09:00',
                                                               'reminder_event': 'x'})
        self.assertIn('reminder_lab', r.context['form'].errors)
        # the read-only lab is posted as their own lab and saving still works
        self.client.post(reverse('roster_create'), {'course_code': 'OWN1', 'lab': self.lab1.pk, 'status': 'active'})
        self.assertEqual(ClassRoster.objects.get(course_code='OWN1').lab, self.lab1)

    # ------------------------------------------------------------ 5. In-Charge with no lab
    def test_incharge_without_lab_sees_notice_and_nothing(self):
        self.client.force_login(self.nolab)
        for name in IC_PAGES:
            body = self.html(name)
            self.assertNotIn('ZETA-', body, name)
            self.assertNotIn('ALPHA-', body, name)
        body = self.html('inventory')
        self.assertIn('No laboratory is assigned to your account. Contact the Admin.', body)
        self.assertEqual(list(self.client.get(reverse('roster_list')).context['rosters']), [])
        self.assertEqual(list(self.client.get(reverse('manage_requests')).context['pending_requests']), [])
        self.assertEqual(self.client.get(reverse('analytics')).context['total_pcs'], 0)
        for name, fmt in IC_EXPORTS:
            r = self.client.get(reverse(name) + ('?' + fmt if fmt else ''))
            self.assertEqual(r.status_code, 200, name)
            self.assertNotIn('ZETA-', xlsx_text(r), name)
        self.assertEqual(self.client.get(reverse('inventory_detail', args=[self.item1.pk])).status_code, 404)

    def test_old_reported_issues_url_lands_on_the_scoped_equipment_issues_page(self):
        """equipment_issues is a redirect to Manage Issues (equipment reports).
        The destination keeps the In-Charge lab lock, also for a tampered lab
        id and for an In-Charge with no lab."""
        target = reverse('issues') + '?report_type=equipment'
        Issue.objects.create(lab=self.lab2, asset=self.item2, reported_by=self.inst, title='ZETA-EQUIP-ISSUE')
        Issue.objects.create(lab=self.lab1, asset=self.item1, reported_by=self.inst, title='ALPHA-EQUIP-ISSUE')
        self.client.force_login(self.ic1)
        for query in ('', f'?lab={self.lab2.pk}', '?lab=abc'):
            r = self.client.get(reverse('equipment_issues') + query)
            self.assertRedirects(r, target, fetch_redirect_response=False)
            body = self.html('issues', f'?report_type=equipment&lab={self.lab2.pk}' if query else '?report_type=equipment')
            self.assertIn('ALPHA-EQUIP-ISSUE', body)
            self.assertNotIn('ZETA-', body)
            self.assertNotIn(OTHER, body)
            self.assertIsNone(ALL_LABS_OPTION.search(body))
        self.client.force_login(self.nolab)
        body = self.html('issues', '?report_type=equipment')
        self.assertNotIn('ZETA-', body)
        self.assertNotIn('ALPHA-', body)
        self.client.force_login(self.admin)   # Admin still sees every lab
        body = self.html('issues', '?report_type=equipment')
        self.assertIn('ZETA-EQUIP-ISSUE', body)
        self.assertIn('ALPHA-EQUIP-ISSUE', body)

    def test_old_equipment_status_url_lands_on_the_scoped_inventory_table(self):
        self.client.force_login(self.ic1)
        r = self.client.get(reverse('inventory_status_list') + '?type=monitor', follow=True)
        self.assertEqual(r.redirect_chain[-1][0], reverse('inventory') + '?type=monitor')
        self.assertEqual({i.lab_id for i in r.context['items']}, {self.lab1.pk})

    # ------------------------------------------------------------ 7. Admin and Instructor unchanged
    def test_admin_keeps_all_labs_filters(self):
        self.client.force_login(self.admin)
        for name in ('issues', 'inventory', 'analytics', 'report_lab_utilization', 'report_equipment_status',
                     'report_attendance', 'view_schedule'):
            # Inventory filters intentionally appear only after an equipment
            # type (or All Equipment) has been selected.
            body = (self.client.get(reverse('inventory'), {'type': 'all'}).content.decode()
                    if name == 'inventory' else self.html(name))
            self.assertIsNotNone(ALL_LABS_OPTION.search(body), name)
            self.assertIsNotNone(LAB_FILTER.search(body), name)
            self.assertIn(OTHER, body, name)
            self.assertNotIn('class="form-control locked-lab-field"', body, name)
        self.assertEqual(len(self.client.get(reverse('issue_create')).context['form'].fields['lab'].queryset), 2)

    def test_instructor_issue_form_unchanged(self):
        self.client.force_login(self.inst)
        form = self.client.get(reverse('issue_create')).context['form']
        self.assertEqual(set(form.fields['lab'].queryset), {self.lab1, self.lab2})
        self.assertNotIn('class="form-control locked-lab-field"', self.html('issue_create'))
