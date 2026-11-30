"""The class attendance page links back to the class cards (attendance logs).

Only Instructors can open these pages (AttendanceView.allowed_roles), so the
back link always targets the Instructor's own list: the real 'attendance'
URL (never history.back(), because Generate summary / Clear filter reload
the class page) plus #class-<roster> so the list lands on that class card.

Run: python manage.py test accounts.attendance.tests.test_back_link
"""
from datetime import date, time

from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from labs.models import Lab
from scheduling.models import ClassRoster, RosterStudent, Session


class AttendanceBackLinkTests(TestCase):
    def setUp(self):
        self.instructor = User.objects.create_user(
            email='back-teacher@example.test', password='Password123!', role='instructor')
        lab = Lab.objects.create(name='Lab 01')
        self.roster = ClassRoster.objects.create(name='Capstone 2', instructor=self.instructor, lab=lab)
        student = User.objects.create_user(email='back-s1@example.test', password='Password123!', role='student',
                                           id_number='S-1', first_name='Ana', last_name='Cruz')
        RosterStudent.objects.create(roster=self.roster, student=student, id_number='S-1', full_name='Ana Cruz')
        Session.objects.create(lab=lab, instructor=self.instructor, roster=self.roster, requester_name='T',
                               subject='Capstone 2', date=date(2026, 11, 11), start_time=time(8), end_time=time(9))
        self.class_url = reverse('attendance_class_log', args=[self.roster.pk])
        self.back_href = f'{reverse("attendance")}#class-{self.roster.pk}'

    def test_class_page_links_back_to_the_class_cards(self):
        self.client.force_login(self.instructor)
        for query in ('', '?summary_date=2026-11-11', '?summary_date=2026-11-11&log_student=S-1'):
            response = self.client.get(self.class_url + query)   # first visit, Generate summary, filtered
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, f'<a href="{self.back_href}" class="action-btn att-back"', count=1)
            self.assertContains(response, 'aria-label="Back to attendance logs (all your classes)"', count=1)
            self.assertContains(response, 'title="Back to attendance logs"', count=1)
            self.assertContains(response, 'Back to attendance logs')
            # Same header row as the list page: title block first, the back
            # button after it (right side), not a standalone button above.
            html = response.content.decode()
            header = html.index('<div class="page-header att-header">')
            self.assertLess(header, html.index('<h1>Attendance</h1>'))
            self.assertLess(html.index('<h1>Attendance</h1>'), html.index('class="action-btn att-back"'))
            self.assertNotContains(response, 'history.back')
            self.assertNotContains(response, '> All classes</a>')            # one back link, not two

    def test_list_page_has_the_card_anchor_and_no_back_link(self):
        self.client.force_login(self.instructor)
        response = self.client.get(reverse('attendance'))
        self.assertContains(response, f'id="class-{self.roster.pk}"')
        self.assertContains(response, f'href="{self.class_url}"')
        self.assertNotContains(response, 'att-back"')

    def test_other_roles_cannot_open_the_class_page(self):
        for role in ('admin', 'incharge', 'student'):
            user = User.objects.create_user(email=f'back-{role}@example.test', password='Password123!', role=role)
            self.client.force_login(user)
            response = self.client.get(self.class_url)
            self.assertNotEqual(response.status_code, 200, role)
            self.assertNotContains(response, 'att-back', status_code=response.status_code)
