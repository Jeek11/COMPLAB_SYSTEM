"""Phase A: a Lab In-Charge only sees/acts on their own lab in Scheduling;
decline only while pending; the pending-requests badge counts their lab."""
from datetime import time, timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from labs.models import Lab, PC
from notifications.models import Notification
from scheduling.models import ClassRoster, RosterStudent, Session, SessionRequest

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


def next_weekday(days=7):
    d = timezone.localdate() + timedelta(days=days)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class InchargeSchedulingScopeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab1 = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(7), closing_time=time(21))
        for lab, n in ((cls.lab1, 1), (cls.lab2, 2)):
            for j in range(3):
                PC.objects.create(lab=lab, pc_id=f'L{n}-{j}', status='online', ip_address=f'192.0.2.{n * 10 + j}')
        cls.admin = mk(email='sc-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ic1 = mk(email='sc-ic1@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab1, email_verified=True)
        cls.ic2 = mk(email='sc-ic2@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab2, email_verified=True)
        cls.inst1 = mk(email='sc-inst1@x.test', password='pw-12345678', role='instructor', email_verified=True,
                       first_name='Maria', last_name='Santos', id_number='INS-1')
        cls.inst2 = mk(email='sc-inst2@x.test', password='pw-12345678', role='instructor', email_verified=True,
                       first_name='Jose', last_name='Reyes', id_number='INS-2')
        cls.stu = mk(email=None, password=None, role='student', first_name='Stu', last_name='Dent', id_number='2026-1')
        cls.day = next_weekday()

    def setUp(self):
        d = self.day
        self.r1 = ClassRoster.objects.create(name='Lab1 roster', course_code='C1', lab=self.lab1, instructor=self.inst1,
                                             approval_status='approved')
        self.r2 = ClassRoster.objects.create(name='Lab2 roster', course_code='C2', lab=self.lab2, instructor=self.inst2,
                                             approval_status='pending', schedule_days='mon', schedule_start_time=time(8),
                                             schedule_end_time=time(9), schedule_valid_from=d, schedule_valid_until=d + timedelta(days=7))
        self.rs2 = RosterStudent.objects.create(roster=self.r2, student=self.stu, id_number='2026-1', full_name='Stu Dent')
        self.s1 = Session.objects.create(lab=self.lab1, instructor=self.inst1, subject='Lab1 class', date=d,
                                         start_time=time(9), end_time=time(10), reservation_code='SCOPE1')
        self.s2 = Session.objects.create(lab=self.lab2, instructor=self.inst2, subject='Lab2 class', date=d,
                                         start_time=time(9), end_time=time(10), reservation_code='SCOPE2')
        req = SessionRequest.objects.create
        self.q1 = req(instructor=self.inst1, requester_name='Maria Santos', lab=self.lab1, subject='Lab1 request',
                      date=d, start_time=time(13), end_time=time(14), student_count=2)
        self.q2 = req(instructor=self.inst2, requester_name='Jose Reyes', lab=self.lab2, subject='Lab2 request',
                      date=d, start_time=time(13), end_time=time(14), student_count=2)

    def login(self, user):
        self.client.force_login(user)

    def snapshot(self):
        return (
            list(SessionRequest.objects.filter(lab=self.lab2).order_by('pk').values_list('pk', 'status', 'subject')),
            list(Session.objects.filter(lab=self.lab2).order_by('pk').values_list('pk', 'subject', 'date')),
            list(ClassRoster.objects.filter(lab=self.lab2).order_by('pk').values_list('pk', 'approval_status', 'status', 'name')),
            RosterStudent.objects.filter(roster=self.r2).count(),
            Notification.objects.count(),
        )

    # ------------------------------------------------------------ other lab: 404, nothing changes
    def test_incharge_gets_404_on_every_other_lab_view_and_action(self):
        self.login(self.ic1)
        before = self.snapshot()
        gets = [('session_edit', [self.s2.pk]), ('request_detail', [self.q2.pk]), ('request_edit', [self.q2.pk]),
                ('request_export_pdf', [self.q2.pk]), ('roster_detail', [self.r2.pk]), ('roster_edit', [self.r2.pk]),
                ('roster_delete', [self.r2.pk]), ('roster_search_students', [self.r2.pk]),
                ('roster_import_students', [self.r2.pk])]
        for name, args in gets:
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 404, name)
        posts = [('approve_request', [self.q2.pk], {}), ('decline_request', [self.q2.pk], {}),
                 ('session_delete', [self.s2.pk], {}), ('session_edit', [self.s2.pk], {'subject': 'hacked'}),
                 ('request_edit', [self.q2.pk], {'subject': 'hacked'}), ('roster_approve', [self.r2.pk], {}),
                 ('roster_reject', [self.r2.pk], {'reason': 'x'}), ('roster_archive', [self.r2.pk], {}),
                 ('roster_generate_sessions', [self.r2.pk], {}), ('roster_delete', [self.r2.pk], {}),
                 ('roster_edit', [self.r2.pk], {'course_code': 'HACK'}),
                 ('roster_add_student', [self.r2.pk], {'id_number': '2026-1'}),
                 ('roster_remove_student', [self.r2.pk, self.rs2.pk], {})]
        for name, args, data in posts:
            self.assertEqual(self.client.post(reverse(name, args=args), data).status_code, 404, name)
        self.client.post(reverse('rosters_bulk_delete'), {'selected_ids': [self.r2.pk]})
        self.assertEqual(self.snapshot(), before)  # Lab 2's records untouched

    def test_incharge_own_lab_still_works(self):
        self.login(self.ic1)
        for name, args in (('session_edit', [self.s1.pk]), ('request_detail', [self.q1.pk]),
                           ('request_edit', [self.q1.pk]), ('roster_detail', [self.r1.pk]),
                           ('roster_edit', [self.r1.pk]), ('request_export_pdf', [self.q1.pk])):
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200, name)
        self.client.post(reverse('approve_request', args=[self.q1.pk]))
        self.q1.refresh_from_db()
        self.assertEqual(self.q1.status, 'approved')
        self.client.post(reverse('session_delete', args=[self.s1.pk]))
        self.assertFalse(Session.objects.filter(pk=self.s1.pk).exists())

    def test_lists_calendar_and_exports_are_scoped(self):
        self.login(self.ic1)
        rosters = self.client.get(reverse('roster_list'))
        self.assertEqual([r.pk for r in rosters.context['rosters']], [self.r1.pk])
        self.assertEqual(rosters.context['total_rosters'], 1)
        pending = self.client.get(reverse('manage_requests')).context['pending_requests']
        self.assertEqual([r.pk for r in pending], [self.q1.pk])
        cal = self.client.get(reverse('view_schedule') + f'?lab={self.lab2.pk}')
        self.assertNotIn('Lab2 class', cal.context['calendar_events_json'])
        self.assertEqual([lab.pk for lab in cal.context['labs']], [self.lab1.pk])
        cal = self.client.get(reverse('view_schedule'))
        self.assertIn('Lab1 class', cal.context['calendar_events_json'])
        self.assertEqual(self.client.get(reverse('schedule')).context['pending_count'], 1)
        from openpyxl import load_workbook
        x = self.client.get(reverse('view_schedule_export_excel') + f'?lab={self.lab2.pk}')
        values = [str(v) for row in load_workbook(BytesIO(x.content)).active.iter_rows(values_only=True) for v in row]
        self.assertFalse(any('Lab2 class' in v for v in values))
        pdf = self.client.get(reverse('view_schedule_export_pdf') + f'?lab={self.lab2.pk}')
        self.assertTrue(pdf.content.startswith(b'%PDF'))

    def test_form_dropdowns_and_tampered_lab_id(self):
        self.login(self.ic1)
        form = self.client.get(reverse('request_new')).context['form']
        self.assertEqual(list(form.fields['lab'].queryset), [self.lab1])
        form = self.client.get(reverse('roster_create')).context['form']
        self.assertEqual(list(form.fields['lab'].queryset), [self.lab1])
        form = self.client.get(reverse('session_edit', args=[self.s1.pk])).context['form']
        self.assertEqual(list(form.fields['lab'].queryset), [self.lab1])
        self.assertEqual(list(form.fields['roster'].queryset), [self.r1])
        # tampered lab id is rejected server-side
        r = self.client.post(reverse('request_new'), {
            'requester_type': 'instructor', 'requester_name': 'Jose Reyes', 'requester_id_number': 'INS-2',
            'lab': self.lab2.pk, 'subject': 'Tampered', 'date': self.day, 'start_time': '15:00', 'end_time': '16:00',
            'student_count': 1, 'notes': ''})
        self.assertIn('lab', r.context['form'].errors)
        self.assertFalse(SessionRequest.objects.filter(subject='Tampered').exists())
        r = self.client.post(reverse('roster_create'), {'course_code': 'T1', 'lab': self.lab2.pk, 'status': 'active'})
        self.assertIn('lab', r.context['form'].errors)
        self.assertFalse(ClassRoster.objects.filter(course_code='T1').exists())

    def test_admin_still_sees_and_acts_on_every_lab(self):
        self.login(self.admin)
        for name, args in (('session_edit', [self.s2.pk]), ('request_detail', [self.q2.pk]),
                           ('roster_detail', [self.r2.pk]), ('request_export_pdf', [self.q2.pk])):
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200, name)
        self.assertEqual({r.pk for r in self.client.get(reverse('roster_list')).context['rosters']}, {self.r1.pk, self.r2.pk})
        self.assertEqual(len(self.client.get(reverse('manage_requests')).context['pending_requests']), 2)
        self.client.post(reverse('roster_approve', args=[self.r2.pk]))
        self.r2.refresh_from_db()
        self.assertEqual(self.r2.approval_status, 'approved')

    def test_instructor_rules_unchanged(self):
        self.login(self.inst1)
        self.assertEqual([r.pk for r in self.client.get(reverse('roster_list')).context['rosters']], [self.r1.pk])
        self.assertEqual(self.client.get(reverse('roster_detail', args=[self.r1.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('roster_detail', args=[self.r2.pk])).status_code, 302)  # "not yours"
        self.assertEqual(self.client.get(reverse('request_detail', args=[self.q1.pk])).status_code, 403)

    # ------------------------------------------------------------ H1: decline only while pending
    def test_decline_only_while_pending(self):
        self.login(self.ic1)
        self.client.post(reverse('decline_request', args=[self.q1.pk]))
        self.q1.refresh_from_db()
        self.assertEqual(self.q1.status, 'declined')
        self.assertTrue(Notification.objects.filter(user=self.inst1, notification_type='reservation_declined').exists())
        # an approved request (with its session + code) can't be declined
        q = SessionRequest.objects.create(instructor=self.inst1, requester_name='Maria Santos', lab=self.lab1,
                                          subject='Approved one', date=self.day, start_time=time(15), end_time=time(16),
                                          student_count=1)
        self.client.post(reverse('approve_request', args=[q.pk]))
        q.refresh_from_db()
        self.assertEqual(q.status, 'approved')
        code, sessions, notes = q.reservation_code, Session.objects.filter(reservation_code=q.reservation_code).count(), Notification.objects.count()
        self.assertEqual(sessions, 1)
        r = self.client.post(reverse('decline_request', args=[q.pk]), follow=True)
        self.assertContains(r, 'only pending requests can be declined')
        q.refresh_from_db()
        self.assertEqual((q.status, q.reservation_code), ('approved', code))
        self.assertEqual(Session.objects.filter(reservation_code=code).count(), 1)
        self.assertEqual(Notification.objects.count(), notes)
        # an already-declined one: refused too (modal path)
        r = self.client.post(reverse('decline_request', args=[self.q1.pk]), **MODAL)
        self.assertEqual(r.json()['redirect'], reverse('request_detail', args=[self.q1.pk]))
        page = self.client.get(reverse('request_detail', args=[q.pk])).content.decode()
        self.assertNotIn(reverse('decline_request', args=[q.pk]), page)  # no Decline button

    # ------------------------------------------------------------ M1: badge
    def test_pending_badge_counts_own_lab_only(self):
        self.login(self.ic1)
        self.assertEqual(self.client.get(reverse('incharge_dashboard')).context['pending_requests_count'], 1)
        self.login(self.ic2)
        self.assertEqual(self.client.get(reverse('incharge_dashboard')).context['pending_requests_count'], 1)
        self.login(self.admin)
        self.assertEqual(self.client.get(reverse('admin_dashboard')).context['pending_requests_count'], 2)
