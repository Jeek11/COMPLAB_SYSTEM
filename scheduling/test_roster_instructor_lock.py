"""Only Admin / Lab In-Charge can assign or change a roster's instructor.
An Instructor's create/edit form shows their instructor read-only, any posted
"instructor" value is ignored on the server, and opening a roster that is no
longer theirs sends them back to the roster list with a message."""
from datetime import time

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse

from labs.models import Lab
from notifications.models import Notification, QueuedEmail
from scheduling.models import ClassRoster

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
NOT_YOURS = 'That roster is no longer assigned to you.'


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class RosterInstructorLockTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mk = User.objects.create_user
        cls.lab = Lab.objects.create(name='Lab 1', opening_time=time(7), closing_time=time(21))
        cls.admin = mk(email='lk-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.incharge = mk(email='lk-ic@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab,
                          email_verified=True)
        cls.ana = mk(email='lk-ana@x.test', password='pw-12345678', role='instructor', email_verified=True,
                     first_name='Ana', last_name='Reyes')
        cls.ben = mk(email='lk-ben@x.test', password='pw-12345678', role='instructor', email_verified=True,
                     first_name='Ben', last_name='Cruz')

    def setUp(self):
        self.roster = ClassRoster.objects.create(course_code='IT101', subject='Programming', section='1A',
                                                 lab=self.lab, instructor=self.ana, approval_status='approved')
        self.secret = ClassRoster.objects.create(course_code='SEC9', subject='Secret topic', section='9Z',
                                                 lab=self.lab, instructor=self.ben, approval_status='approved')

    def form_data(self, **overrides):
        data = {'course_code': 'IT101', 'subject': 'Programming', 'section': '1A', 'lab': self.lab.pk,
                'semester': '', 'academic_year': '', 'status': 'active'}
        data.update(overrides)
        return data

    def msgs(self, response):
        return [str(m) for m in get_messages(response.wsgi_request)]

    # ------------------------------------------------------------- create
    def test_instructor_create_form_has_no_instructor_select(self):
        self.client.force_login(self.ana)
        response = self.client.get(reverse('roster_create'), **MODAL)
        self.assertNotContains(response, 'name="instructor"')
        self.assertContains(response, '<div class="static-value">Ana Reyes</div>', html=True)

    def test_instructor_create_ignores_a_posted_instructor(self):
        self.client.force_login(self.ana)
        self.client.post(reverse('roster_create'), self.form_data(course_code='NEW1', instructor=self.ben.pk))
        created = ClassRoster.objects.get(course_code='NEW1')
        self.assertEqual(created.instructor, self.ana)
        self.assertEqual(created.approval_status, 'pending')  # approval rules unchanged

    # ------------------------------------------------------------- edit
    def test_instructor_edit_form_shows_instructor_read_only(self):
        self.client.force_login(self.ana)
        response = self.client.get(reverse('roster_edit', args=[self.roster.pk]), **MODAL)
        self.assertNotContains(response, 'name="instructor"')
        self.assertContains(response, '<div class="static-value">Ana Reyes</div>', html=True)
        self.assertContains(response, 'name="subject"')  # everything else stays editable

    def test_instructor_edit_ignores_a_posted_instructor_but_saves_the_rest(self):
        self.client.force_login(self.ana)
        response = self.client.post(reverse('roster_edit', args=[self.roster.pk]),
                                    self.form_data(subject='Programming 2', section='1B', instructor=self.ben.pk))
        self.assertRedirects(response, reverse('roster_detail', args=[self.roster.pk]), fetch_redirect_response=False)
        self.roster.refresh_from_db()
        self.assertEqual(self.roster.instructor, self.ana)
        self.assertEqual((self.roster.subject, self.roster.section), ('Programming 2', '1B'))
        self.assertFalse(Notification.objects.filter(notification_type='roster_reassigned').exists())
        self.assertEqual(QueuedEmail.objects.count(), 0)

    def test_instructor_rejected_roster_resubmits_as_before(self):
        ClassRoster.objects.filter(pk=self.roster.pk).update(approval_status='rejected', rejection_reason='x')
        self.client.force_login(self.ana)
        self.client.post(reverse('roster_edit', args=[self.roster.pk]), self.form_data(instructor=self.ben.pk))
        self.roster.refresh_from_db()
        self.assertEqual((self.roster.approval_status, self.roster.instructor), ('pending', self.ana))

    # ------------------------------------------------------------- staff
    def test_admin_and_incharge_keep_the_select_and_can_reassign(self):
        for staff, target in ((self.admin, self.ben), (self.incharge, self.ana)):
            self.client.force_login(staff)
            page = self.client.get(reverse('roster_edit', args=[self.roster.pk]), **MODAL)
            self.assertContains(page, 'name="instructor"')
            self.client.post(reverse('roster_edit', args=[self.roster.pk]), self.form_data(instructor=target.pk))
            self.roster.refresh_from_db()
            self.assertEqual(self.roster.instructor, target)
        # Ana -> Ben -> Ana: each change notified both instructors
        self.assertEqual(Notification.objects.filter(user=self.ana, notification_type='roster_reassigned').count(), 2)
        self.assertEqual(Notification.objects.filter(user=self.ben, notification_type='roster_reassigned').count(), 2)

    def test_staff_create_can_pick_any_instructor(self):
        self.client.force_login(self.admin)
        self.client.post(reverse('roster_create'), self.form_data(course_code='ADM1', instructor=self.ben.pk))
        self.assertEqual(ClassRoster.objects.get(course_code='ADM1').instructor, self.ben)

    # ------------------------------------------------------------- not yours
    def test_instructor_opening_someone_elses_roster_is_redirected_with_a_message(self):
        self.client.force_login(self.ana)
        for name in ('roster_detail', 'roster_edit'):
            response = self.client.get(reverse(name, args=[self.secret.pk]))
            self.assertRedirects(response, reverse('roster_list'), fetch_redirect_response=False)
            self.assertIn(NOT_YOURS, self.msgs(response))
            self.assertNotContains(response, 'Secret topic', status_code=302)
        # a crafted POST to the edit URL changes nothing
        self.client.post(reverse('roster_edit', args=[self.secret.pk]), self.form_data(subject='Hacked'))
        self.secret.refresh_from_db()
        self.assertEqual(self.secret.subject, 'Secret topic')

    def test_not_yours_inside_the_modal_never_shows_the_roster(self):
        self.client.force_login(self.ana)
        response = self.client.get(reverse('roster_detail', args=[self.secret.pk]), **MODAL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, NOT_YOURS)
        self.assertContains(response, reverse('roster_list'))
        self.assertNotContains(response, 'Secret topic')
        self.assertNotContains(response, 'SEC9')
        response = self.client.post(reverse('roster_edit', args=[self.secret.pk]), self.form_data(), **MODAL)
        self.assertEqual(response.json(), {'success': True, 'navigate': True, 'redirect': reverse('roster_list')})

    def test_missing_roster_anonymous_and_staff_unchanged(self):
        self.client.force_login(self.ana)
        self.assertEqual(self.client.get(reverse('roster_detail', args=[99999])).status_code, 404)
        self.client.logout()
        response = self.client.get(reverse('roster_detail', args=[self.secret.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response['Location'])
        self.client.force_login(self.incharge)
        self.assertEqual(self.client.get(reverse('roster_detail', args=[self.secret.pk])).status_code, 200)
