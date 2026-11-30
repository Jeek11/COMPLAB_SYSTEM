"""Attendance is by student ID, not by PC.

ONE record per student per session; Present / Late decided by the FIRST
login and never changed by switching PCs or logging in again; no
duplicates; Absent only if never logged in. Rows show first login, last
logout and every PC used ("PC 01, PC 07"). Walk-in / Others are one row
per person too. Test database only.
"""
from datetime import date, datetime, time, timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.attendance.services import _instructor_session_attendance, _session_other_login_rows
from accounts.attendance.summary_report import enrolled_summary_students
from accounts.models import ActivityLog
from labs.models import Lab, PC
from scheduling.models import ClassRoster, ManualAttendanceRecord, RosterStudent, Session, SessionCheckIn

User = get_user_model()
DAY = date.today() - timedelta(days=1)


@override_settings(LATE_GRACE_MINUTES=15)
class AttendanceByIdTests(TestCase):
    def setUp(self):
        self.inst = User.objects.create_user(email='abi-inst@x.test', password='pw-12345678', role='instructor',
                                             email_verified=True, id_number='ABI-INST')
        self.lab = Lab.objects.create(name='Lab 01')
        self.pc01 = PC.objects.create(lab=self.lab, pc_id='PC 01')
        self.pc07 = PC.objects.create(lab=self.lab, pc_id='PC 07')
        self.roster = ClassRoster.objects.create(name='BSIT 1A', instructor=self.inst, lab=self.lab)
        for n, name in (('A', 'Ana'), ('B', 'Ben'), ('C', 'Cy')):
            RosterStudent.objects.create(roster=self.roster, id_number=f'S-{n}', full_name=name)
        self.session = Session.objects.create(
            lab=self.lab, instructor=self.inst, roster=self.roster, requester_name='Inst', subject='Networks',
            date=DAY, start_time=time(9), end_time=time(11), reservation_code='ABI001')
        self.start = timezone.make_aware(datetime.combine(DAY, time(9)))

    def at(self, minutes):
        return self.start + timedelta(minutes=minutes)

    def event(self, action, id_number, pc, minutes):
        log = ActivityLog.objects.create(action=action, target_identifier=id_number, pc=pc,
                                         details=f'{id_number} checked in with reservation ABI001' if action == 'pc_unlock' else 'locked')
        ActivityLog.objects.filter(pk=log.pk).update(created_at=self.at(minutes))

    def checkin(self, id_number, pc, minutes, out=None):
        row, _ = SessionCheckIn.objects.update_or_create(
            session=self.session, id_number=id_number,
            defaults={'pc': pc, 'checked_out_at': self.at(out) if out is not None else None})
        if _:
            SessionCheckIn.objects.filter(pk=row.pk).update(checked_in_at=self.at(minutes))

    def visit(self, id_number, pc, login, logout):
        self.event('pc_unlock', id_number, pc, login)
        self.checkin(id_number, pc, login, logout)
        self.event('pc_lock', id_number, pc, logout)

    def data(self):
        return _instructor_session_attendance(self.session)

    def test_same_id_on_two_pcs_is_one_present_record_with_both_pcs(self):
        self.visit('S-A', self.pc01, 5, 40)
        self.visit('S-A', self.pc07, 50, 90)
        data = self.data()
        self.assertEqual(len(data['present']), 1)
        self.assertEqual(data['late'], [])
        row = data['present'][0]
        self.assertEqual(row['pc'], 'PC 01, PC 07')
        self.assertEqual(row['time'], self.at(5))                        # first login
        self.assertEqual(row['time_out'], self.at(90))                   # last logout
        self.assertEqual([a['id_number'] for a in data['absent']], ['S-B', 'S-C'])   # never logged in

    def test_first_login_late_stays_late_after_relogging(self):
        self.visit('S-B', self.pc01, 20, 30)                             # 20 min > 15 grace: Late
        self.visit('S-B', self.pc01, 31, 60)                             # same PC again
        self.visit('S-B', self.pc07, 61, 100)                            # then another PC
        data = self.data()
        self.assertEqual(data['present'], [])
        self.assertEqual(len(data['late']), 1)
        self.assertEqual(data['late'][0]['pc'], 'PC 01, PC 07')

    def test_first_login_on_time_is_never_re_marked_late(self):
        self.visit('S-A', self.pc01, 2, 30)
        self.visit('S-A', self.pc07, 45, 60)                             # a later login after the grace period
        data = self.data()
        self.assertEqual(len(data['present']), 1)
        self.assertEqual(data['late'], [])

    def test_sequential_sharing_of_one_pc_gives_each_student_their_own_record(self):
        self.visit('S-A', self.pc01, 5, 30)
        self.visit('S-B', self.pc01, 31, 70)                             # B uses PC 01 after A left
        data = self.data()
        rows = {r['id_number']: r for r in data['present'] + data['late']}
        self.assertEqual(set(rows), {'S-A', 'S-B'})
        self.assertEqual(rows['S-A']['time_out'], self.at(30))           # A's logout, not B's
        self.assertEqual(rows['S-B']['pc'], 'PC 01')

    def test_manual_attendance_is_still_one_record_per_student(self):
        self.visit('S-A', self.pc01, 5, 30)
        ManualAttendanceRecord.objects.create(session=self.session, id_number='S-A', status='late')
        ManualAttendanceRecord.objects.create(session=self.session, id_number='S-C', status='present')
        data = self.data()
        ids = [r['id_number'] for r in data['present'] + data['late'] + data['absent']]
        self.assertEqual(sorted(ids), ['S-A', 'S-B', 'S-C'])
        self.assertIn('S-A', [r['id_number'] for r in data['present']])  # manual Late can't undo an on-time login

    def test_walk_in_others_are_one_row_per_person(self):
        self.event('pc_unlock', 'X-9', self.pc01, 10)
        self.event('pc_lock', 'X-9', self.pc01, 20)
        self.event('pc_unlock', 'X-9', self.pc07, 25)
        self.event('pc_lock', 'X-9', self.pc07, 50)
        rows = _session_other_login_rows(self.session, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['pc'], 'PC 01, PC 07')
        self.assertEqual((rows[0]['time'], rows[0]['time_out']), (self.at(10), self.at(50)))

    def test_summary_and_exports_have_one_row_per_student(self):
        self.visit('S-A', self.pc01, 5, 40)
        self.visit('S-A', self.pc07, 50, 90)
        data = self.data()
        data.update(session=self.session)
        students = {s['id_number']: s for s in enrolled_summary_students(data)}
        self.assertEqual(len(students), 3)
        self.assertEqual(students['S-A']['pcs'], 'PC 01, PC 07')
        self.assertEqual((students['S-A']['first_login'], students['S-A']['last_logout']), (self.at(5), self.at(90)))
        self.assertEqual(students['S-B']['pcs'], '')

        from openpyxl import load_workbook
        from accounts.attendance.summary_report import export_summary
        data['students'] = list(students.values())
        response = export_summary([data], DAY, 'excel')
        sheet = load_workbook(BytesIO(response.content)).active
        values = [[c.value for c in row] for row in sheet.iter_rows()]
        header = next(r for r in values if r and r[0] == 'No.')
        self.assertEqual(header[:7], ['No.', 'Student ID', 'Student name', 'Attendance status',
                                      'First login', 'Last logout', 'PC(s) used'])
        ana = [r for r in values if r and r[1] == 'S-A']
        self.assertEqual(len(ana), 1)
        self.assertEqual(ana[0][6], 'PC 01, PC 07')

    def test_retired_pc_name_is_kept_in_attendance(self):
        self.visit('S-A', self.pc01, 5, 40)
        PC.objects.filter(pk=self.pc01.pk).update(lifecycle='retired')
        self.assertEqual(self.data()['present'][0]['pc'], 'PC 01 (Retired)')

    def test_instructor_attendance_page_shows_pcs_used_and_last_logout(self):
        self.visit('S-A', self.pc01, 5, 40)
        self.visit('S-A', self.pc07, 50, 90)
        self.client.force_login(self.inst)
        page = self.client.get(reverse('attendance_class_log', args=[str(self.roster.pk)]) + f'?log_date={DAY:%Y-%m-%d}')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'PC 01, PC 07', count=1)               # one row for Ana, both PCs
        self.assertContains(page, 'Last logout')

    def test_admin_attendance_report_uses_the_same_rule(self):
        self.visit('S-A', self.pc01, 5, 40)
        self.visit('S-A', self.pc07, 50, 90)
        admin = User.objects.create_user(email='abi-admin@x.test', password='pw-12345678', role='admin',
                                         email_verified=True)
        self.client.force_login(admin)
        page = self.client.get(reverse('report_attendance') + f'?day={DAY:%Y-%m-%d}')
        self.assertEqual(page.status_code, 200)
        row = next(r for r in page.context['rows'] if r['session'] == self.session)
        self.assertEqual([p['pc'] for p in row['present']], ['PC 01, PC 07'])
        self.assertContains(page, 'PC(s) used')
