"""Lab Schedule page: the class happening right now is highlighted.

Run: python manage.py test scheduling.test_lab_schedule_today
"""
from datetime import date, datetime, time
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from labs.models import Lab
from scheduling.models import Session

DAY = date(2026, 11, 11)


def local(h, m=0, s=0):
    return timezone.make_aware(datetime(2026, 11, 11, h, m, s))


class LabScheduleTodayHighlightTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Lab 01')
        self.incharge = User.objects.create_user(
            email='incharge@example.test', password='Password123!', role='incharge',
            assigned_lab=self.lab)
        teacher = User.objects.create_user(email='t@example.test', password='Password123!', role='instructor')
        for subject, start, end in (('Capstone 2', time(8), time(9)), ('IS Strategy', time(18, 20), time(19, 20))):
            Session.objects.create(lab=self.lab, instructor=teacher, requester_name='Jeek', subject=subject,
                                   date=DAY, start_time=start, end_time=end)
        self.client.force_login(self.incharge)

    def page(self, h, m=0, s=0):
        with patch('django.utils.timezone.now', return_value=local(h, m, s)):
            return self.client.get(reverse('lab_schedule'))

    def phases(self, response):
        return {s.subject: s.phase for s in response.context['today_sessions']}

    def test_running_class_is_ongoing_and_finished_one_is_done(self):
        """The reported screen: 6:46 PM."""
        response = self.page(18, 46, 59)
        self.assertEqual(self.phases(response), {'Capstone 2': 'ended', 'IS Strategy': 'running'})
        self.assertContains(response, 'ls-today-row running')
        self.assertContains(response, 'ls-pill running">ONGOING')
        self.assertContains(response, 'ls-pill ended">DONE')

    def test_before_start_is_upcoming(self):
        response = self.page(18, 19, 59)
        self.assertEqual(self.phases(response)['IS Strategy'], 'upcoming')
        self.assertContains(response, 'ls-pill upcoming">UPCOMING')

    def test_exact_start_is_running_and_exact_end_is_done(self):
        self.assertEqual(self.phases(self.page(18, 20))['IS Strategy'], 'running')
        self.assertEqual(self.phases(self.page(19, 20))['IS Strategy'], 'ended')

    def test_page_gives_server_clock_to_the_live_refresh_script(self):
        response = self.page(18, 46, 59)
        self.assertEqual(response.context['server_now_ms'], int(local(18, 46, 59).timestamp() * 1000))
        self.assertContains(response, 'data-start="')

    def test_no_sessions_today_still_renders(self):
        Session.objects.all().delete()
        response = self.page(18, 46)
        self.assertContains(response, 'No sessions scheduled for today.')
