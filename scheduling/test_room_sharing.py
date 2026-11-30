"""Reservations book the ROOM, never a number of PCs per student; students
share PCs one after another.

  * 30 students in a 20-PC lab are approved, with the info note
    "30 students, 20 PCs: some students will need to share PCs.";
  * Group headcounts are no longer cut to the PC count;
  * one class per lab per time slot (overlap still rejected);
  * a Walk-in reservation uses free PCs outside class sessions, and is
    refused during a class (only the staff Override can add people then);
  * A logs out of PC 01, then B logs in on PC 01; one ID = one PC at a time.

Test database only; unlock_pc is patched and emails stay in memory.
"""
from datetime import date, time, timedelta
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cloud_sync.models import AgentState
from labs.models import Lab, PC
from scheduling.models import ClassRoster, RosterStudent, Session, SessionCheckIn, SessionRequest
from scheduling.utils import cap_student_count

User = get_user_model()
SECRET = 'test-agent-secret-1234567890'
EDGE = dict(AGENT_HEARTBEAT_TIMEOUT_SECONDS=60, CLOUD_SYNC_ROLE='edge', PC_AGENT_SHARED_SECRET=SECRET,
            PC_AGENT_PREVIOUS_SECRETS=[], EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
            EMAIL_KICK_ON_QUEUE=False)
NOTE = '30 students, 20 PCs: some students will need to share PCs.'


def add_pcs(lab, n, prefix='PC'):
    pcs = []
    for i in range(1, n + 1):
        pc = PC.objects.create(lab=lab, pc_id=f'{prefix} {i:02}', ip_address=f'198.51.100.{i}', status='online')
        AgentState.objects.create(pc=pc, last_heartbeat=timezone.now())
        pcs.append(pc)
    return pcs


@override_settings(**EDGE)
@patch('scheduling.views.notify_service.notify_walkin_override_approved')
@patch('scheduling.views.notify_service.notify_reservation_approved')
class RoomBookingTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Share Lab', opening_time=time(7), closing_time=time(21))
        self.pcs = add_pcs(self.lab, 20)
        self.admin = User.objects.create_user(email='sh-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.inst = User.objects.create_user(email='sh-inst@x.test', password='pw-12345678', role='instructor',
                                             email_verified=True, id_number='SH-INST')
        self.client.force_login(self.admin)
        self.day = date.today() + timedelta(days=7)
        while self.day.weekday() > 4:
            self.day += timedelta(days=1)

    def request(self, kind='instructor', students=30, pcs=0, start=time(9), end=time(10)):
        return SessionRequest.objects.create(
            lab=self.lab, instructor=self.inst, requester_type=kind, requester_name='Req',
            requester_id_number='SH-INST', subject='Sharing', date=self.day, start_time=start, end_time=end,
            student_count=students, pcs_requested=pcs)

    def approve(self, req):
        response = self.client.post(reverse('approve_request', args=[req.pk]), follow=True)
        req.refresh_from_db()
        return req, Session.objects.filter(reservation_code=req.reservation_code).first(), response

    def test_30_students_in_a_20_pc_lab_are_approved_with_the_sharing_note(self, *_):
        req = self.request(students=30)
        detail = self.client.get(reverse('request_detail', args=[req.pk]))
        self.assertContains(detail, NOTE)
        req, session, response = self.approve(req)
        self.assertEqual(req.status, 'approved')
        self.assertEqual(session.student_count, 30)                     # never cut to 20
        self.assertIn(NOTE, ' '.join(str(m) for m in response.context['messages']))

    def test_group_headcount_is_not_cut_to_the_pc_count(self, *_):
        self.assertEqual(cap_student_count(self.lab, 30, 'group'), (30, NOTE))
        _req, session, _ = self.approve(self.request(kind='group', students=30))
        self.assertEqual(session.student_count, 30)

    def test_no_note_when_the_class_fits(self, *_):
        self.assertEqual(cap_student_count(self.lab, 20, 'instructor'), (20, None))

    def test_inactive_pcs_do_not_count_toward_the_note(self, *_):
        PC.objects.filter(pk__in=[p.pk for p in self.pcs[:2]]).update(lifecycle='retired')
        self.assertEqual(cap_student_count(self.lab, 20, 'instructor')[1],
                         '20 students, 18 PCs: some students will need to share PCs.')

    def test_one_class_per_lab_per_time_slot(self, *_):
        self.approve(self.request(students=30))
        second, _s, _r = self.approve(self.request(students=5, start=time(9, 30), end=time(10, 30)))
        self.assertEqual(second.status, 'pending')                      # time conflict: rejected

    def test_walk_in_uses_free_pcs_outside_a_class_but_not_during_it(self, *_):
        self.approve(self.request(students=30))
        during, _s, _r = self.approve(self.request(kind='walk_in', students=0, pcs=3, start=time(9, 15), end=time(9, 45)))
        self.assertEqual(during.status, 'pending')                      # class slot: Override only
        after, session, _r = self.approve(self.request(kind='walk_in', students=0, pcs=3, start=time(10), end=time(11)))
        self.assertEqual((after.status, session.pcs_requested), ('approved', 3))

    def test_request_forms_carry_the_live_sharing_note(self, *_):
        page = self.client.get(reverse('request_new'))
        self.assertContains(page, 'id="pcSharingNote"')
        self.assertContains(page, 'id="pcSharingCounts"')


@override_settings(**EDGE)
@patch('labs.network.unlock_pc', return_value=(True, 'ok'))
class SequentialSharingTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Lab 01', opening_time=time(0), closing_time=time(23, 59, 59))
        self.pc01, self.pc07 = add_pcs(self.lab, 2)
        self.inst = User.objects.create_user(email='sq-inst@x.test', password='pw-12345678', role='instructor',
                                             email_verified=True, id_number='SQ-INST')
        roster = ClassRoster.objects.create(name='BSIT 1A', instructor=self.inst, lab=self.lab)
        for n in ('A', 'B', 'C'):
            RosterStudent.objects.create(roster=roster, id_number=f'STU-{n}', full_name=f'Student {n}')
        self.session = Session.objects.create(
            lab=self.lab, instructor=self.inst, roster=roster, requester_type='instructor', requester_name='Inst',
            requester_id_number='SQ-INST', reservation_code='SHARE1', subject='Class',
            date=timezone.localdate(), start_time=time(0), end_time=time(23, 59, 59), student_count=3)

    def login(self, pc, id_number):
        from labs.views import verify_reservation_and_check_in
        return verify_reservation_and_check_in(pc.ip_address, id_number, 'SHARE1', pc=pc)

    def logout(self, pc):
        r = self.client.post(reverse('pc_agent_logout_api'), json.dumps(
            {'secret': SECRET, 'lab_name': self.lab.name, 'pc_id': pc.pc_id}), content_type='application/json',
            REMOTE_ADDR=pc.ip_address)
        self.assertTrue(r.json()['ok'])

    def test_a_logs_out_then_b_logs_in_on_the_same_pc(self, _unlock):
        self.assertTrue(self.login(self.pc01, 'STU-A')['ok'])
        self.logout(self.pc01)
        result = self.login(self.pc01, 'STU-B')
        self.assertTrue(result['ok'], result)
        self.pc01.refresh_from_db()
        self.assertEqual(self.pc01.status, 'in_use')
        self.assertEqual(SessionCheckIn.objects.filter(session=self.session).count(), 2)   # one per student

    def test_any_enrolled_student_can_use_any_free_pc_and_one_id_one_pc_holds(self, _unlock):
        self.assertTrue(self.login(self.pc01, 'STU-A')['ok'])
        self.assertTrue(self.login(self.pc07, 'STU-B')['ok'])
        self.assertFalse(self.login(self.pc07, 'STU-A')['ok'])          # A is still on PC 01
        self.logout(self.pc01)
        self.logout(self.pc07)
        self.assertTrue(self.login(self.pc07, 'STU-A')['ok'])           # A moves to PC 07
        self.assertTrue(self.login(self.pc01, 'STU-C')['ok'])           # C takes PC 01
        self.assertEqual(SessionCheckIn.objects.get(session=self.session, id_number='STU-A').pc, self.pc07)
        self.assertEqual(SessionCheckIn.objects.filter(session=self.session, id_number='STU-A').count(), 1)

    def test_a_retired_pc_is_not_offered_but_the_others_still_share(self, _unlock):
        PC.objects.filter(pk=self.pc01.pk).update(lifecycle='retired')
        self.pc01.refresh_from_db()
        self.assertFalse(self.login(self.pc01, 'STU-A')['ok'])
        self.assertTrue(self.login(self.pc07, 'STU-A')['ok'])
