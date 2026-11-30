"""Route-level regression tests: every URL in the project is requested as an
anonymous visitor and as each staff role.

* No GET may crash with a 500 for any role.
* Anonymous visitors may only reach the public pages listed in PUBLIC_NAMES
  (login, password reset, lab-PC login, email verification, agent APIs that
  authenticate with the shared secret instead of a session).
"""
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import URLPattern, URLResolver, get_resolver, reverse
from django.utils import timezone

from issues.models import Issue
from labs.models import EquipmentIssue, InventoryItem, Lab, MaintenanceLog, PC
from notifications.models import Notification
from scheduling.models import ClassRoster, RosterStudent, Session, SessionRequest

User = get_user_model()

# Pages intentionally reachable without a web session.
PUBLIC_NAMES = {
    'login', 'logout', 'password_reset', 'password_reset_done', 'password_reset_confirm',
    'password_reset_complete', 'verify_email', 'pc_login', 'home', 'role_redirect',
    # PC-agent endpoints authenticate with PC_AGENT_SHARED_SECRET, not a session.
    'pc_agent_login_api', 'pc_agent_heartbeat_api', 'pc_agent_events_api',
    'pc_agent_info_api', 'pc_agent_activity_api', 'pc_agent_end_session_api',
    'pc_agent_logout_api', 'manual_unlock_log_api',
    # Django's built-in password_change pages already require login.
    'password_change', 'password_change_done',
}

# Routes skipped entirely (Django admin has its own auth and test suite;
# static/media serving is not a view of this project).
SKIP_PREFIXES = ('admin', 'djdt')


def _iter_patterns(resolver, prefix=''):
    for entry in resolver.url_patterns:
        if isinstance(entry, URLResolver):
            if entry.namespace in SKIP_PREFIXES or str(entry.pattern).startswith('admin/'):
                continue
            yield from _iter_patterns(entry, prefix + str(entry.pattern))
        elif isinstance(entry, URLPattern) and entry.name:
            yield entry.name, entry.pattern.converters


@override_settings(PC_AGENT_SHARED_SECRET='test-secret')
class UrlSmokeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Lab 1', opening_time=time(7), closing_time=time(21))
        cls.other_lab = Lab.objects.create(name='Lab 2', opening_time=time(7), closing_time=time(21))
        cls.pc = PC.objects.create(lab=cls.lab, pc_id='PC01', status='online')
        cls.admin = User.objects.create_user(
            email='admin@example.com', password='pw-Admin-123', role='admin', email_verified=True,
            first_name='Ada', last_name='Admin')
        cls.incharge = User.objects.create_user(
            email='incharge@example.com', password='pw-Inch-123', role='incharge', email_verified=True,
            assigned_lab=cls.lab, first_name='Ian', last_name='Charge')
        cls.instructor = User.objects.create_user(
            email='inst@example.com', password='pw-Inst-123', role='instructor', email_verified=True,
            id_number='T-1', first_name='Ina', last_name='Structor')
        cls.other_instructor = User.objects.create_user(
            email='inst2@example.com', password='pw-Inst-456', role='instructor', email_verified=True,
            id_number='T-2', first_name='Otto', last_name='Other')
        cls.student = User.objects.create_user(
            email=None, password=None, role='student', id_number='S-1',
            first_name='Stu', last_name='Dent', department='BSIS', year_level=1)
        today = timezone.localdate()
        cls.roster = ClassRoster.objects.create(
            course_code='IS101', subject='Intro', section='A', lab=cls.lab,
            instructor=cls.instructor, approval_status='approved')
        cls.other_roster = ClassRoster.objects.create(
            course_code='IS202', subject='Other', section='B', lab=cls.lab,
            instructor=cls.other_instructor, approval_status='approved')
        cls.roster_student = RosterStudent.objects.create(
            roster=cls.roster, student=cls.student, id_number='S-1', full_name='Stu Dent')
        cls.session = Session.objects.create(
            lab=cls.lab, instructor=cls.instructor, roster=cls.roster, subject='Intro',
            date=today, start_time=time(8), end_time=time(9), reservation_code='ABC123')
        cls.request_obj = SessionRequest.objects.create(
            instructor=cls.instructor, requester_name='Ina Structor', requester_id_number='T-1',
            lab=cls.lab, subject='Intro', date=today + timedelta(days=2),
            start_time=time(10), end_time=time(11))
        cls.item = InventoryItem.objects.create(
            name='Mouse', category='Peripheral', quantity=3, condition='good', lab=cls.lab)
        cls.maintenance = MaintenanceLog.objects.create(equipment=cls.item, maintenance_date=today)
        cls.equipment_issue = EquipmentIssue.objects.create(
            reporter=cls.admin, equipment=cls.item, description='Broken')
        cls.issue = Issue.objects.create(
            lab=cls.lab, pc=cls.pc, reported_by=cls.instructor, title='No display',
            assigned_technician=cls.incharge)
        cls.notification = Notification.objects.create(user=cls.instructor, title='Hi')

    def _kwargs_for(self, name, converters):
        values = {
            'pk': {
                'user_detail': self.instructor.pk, 'user_update': self.instructor.pk,
                'user_activate': self.instructor.pk, 'user_deactivate': self.instructor.pk,
                'user_delete': self.instructor.pk, 'user_reset_password': self.instructor.pk,
                'session_attendance_mark': self.session.pk,
                'pc_force_release': self.pc.pk, 'pc_shutdown': self.pc.pk, 'pc_restart': self.pc.pk,
                'pc_lock': self.pc.pk, 'pc_update': self.pc.pk, 'pc_edit': self.pc.pk,
                'pc_delete': self.pc.pk,
                'inventory_update': self.item.pk, 'inventory_delete': self.item.pk,
                'inventory_detail': self.item.pk, 'inventory_status_update': self.item.pk,
                'lab_update': self.lab.pk, 'lab_delete': self.lab.pk,
                'maintenance_complete': self.maintenance.pk,
                'equipment_issue_detail': self.equipment_issue.pk,
                'equipment_issue_resolve': self.equipment_issue.pk,
                'session_edit': self.session.pk, 'session_delete': self.session.pk,
                'request_detail': self.request_obj.pk, 'request_edit': self.request_obj.pk,
                'request_export_pdf': self.request_obj.pk, 'approve_request': self.request_obj.pk,
                'decline_request': self.request_obj.pk,
                'my_issue_detail': self.issue.pk, 'my_issue_delete': self.issue.pk,
                'issue_detail': self.issue.pk, 'issue_update': self.issue.pk,
                'issue_assign': self.issue.pk, 'issue_resolve': self.issue.pk,
                'mark_read': self.notification.pk, 'mark_unread': self.notification.pk,
                'toggle_pin': self.notification.pk, 'delete_notification': self.notification.pk,
            },
            'student_pk': {'roster_remove_student': self.roster_student.pk},
            'roster_key': {'attendance_class_log': f'roster-{self.roster.pk}'},
            'uidb64': {}, 'token': {}, 'filename': {},
        }
        kwargs = {}
        for key in converters:
            if key == 'pk' and name.startswith('roster'):
                kwargs[key] = self.roster.pk
            elif key in ('uidb64',):
                kwargs[key] = 'MQ'
            elif key == 'token':
                kwargs[key] = 'bad-token'
            elif key == 'filename':
                kwargs[key] = 'none.png'
            else:
                kwargs[key] = values.get(key, {}).get(name, 1)
        return kwargs

    def _routes(self):
        seen = set()
        for name, converters in _iter_patterns(get_resolver()):
            if name in seen:
                continue
            seen.add(name)
            try:
                url = reverse(name, kwargs=self._kwargs_for(name, converters) or None)
            except Exception:  # pragma: no cover - reported below
                self.fail(f'Could not reverse URL {name!r}')
            yield name, url

    def test_no_route_crashes_for_any_role(self):
        users = {'admin': self.admin, 'incharge': self.incharge, 'instructor': self.instructor}
        failures = []
        for role, user in users.items():
            self.client.force_login(user)
            for name, url in self._routes():
                if name in ('logout',):
                    continue
                try:
                    response = self.client.get(url)
                except Exception as exc:  # noqa: BLE001 - we want every crash listed
                    failures.append(f'{role} GET {url} ({name}) raised {type(exc).__name__}: {exc}')
                    continue
                if response.status_code >= 500:
                    failures.append(f'{role} GET {url} ({name}) -> {response.status_code}')
            self.client.logout()
        self.assertEqual(failures, [], '\n'.join(failures))

    def test_anonymous_visitors_cannot_reach_private_routes(self):
        leaks = []
        for name, url in self._routes():
            if name in PUBLIC_NAMES:
                continue
            for method in ('get', 'post'):
                try:
                    response = getattr(self.client, method)(url)
                except Exception as exc:  # noqa: BLE001
                    leaks.append(f'anon {method.upper()} {url} ({name}) raised {type(exc).__name__}: {exc}')
                    continue
                if response.status_code == 302 and '/accounts/login/' in response['Location']:
                    continue
                if response.status_code in (403, 404, 405):
                    continue
                leaks.append(f'anon {method.upper()} {url} ({name}) -> {response.status_code}')
        self.assertEqual(leaks, [], '\n'.join(leaks))

    def test_anonymous_post_cannot_delete_session_or_decline_request(self):
        self.client.post(reverse('session_delete', args=[self.session.pk]))
        self.client.post(reverse('decline_request', args=[self.request_obj.pk]))
        self.assertTrue(Session.objects.filter(pk=self.session.pk).exists())
        self.request_obj.refresh_from_db()
        self.assertEqual(self.request_obj.status, 'pending')

    def test_instructor_cannot_delete_session_or_decline_request(self):
        self.client.force_login(self.instructor)
        self.assertEqual(self.client.post(reverse('session_delete', args=[self.session.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('decline_request', args=[self.request_obj.pk])).status_code, 403)
        self.assertTrue(Session.objects.filter(pk=self.session.pk).exists())

    def test_pc_status_api_is_staff_only(self):
        self.client.force_login(self.instructor)
        self.assertEqual(self.client.get(reverse('pc_status_api')).status_code, 403)
        self.client.force_login(self.incharge)
        self.assertEqual(self.client.get(reverse('pc_status_api')).status_code, 200)

    def test_instructor_cannot_touch_another_instructors_roster(self):
        self.client.force_login(self.instructor)
        other = self.other_roster.pk
        # Detail/edit of a roster that isn't theirs: back to the list with a message (was a bare 404).
        self.assertRedirects(self.client.get(reverse('roster_detail', args=[other])), reverse('roster_list'),
                             fetch_redirect_response=False)
        self.assertRedirects(self.client.get(reverse('roster_edit', args=[other])), reverse('roster_list'),
                             fetch_redirect_response=False)
        self.assertEqual(self.client.post(reverse('roster_archive', args=[other])).status_code, 404)
        self.assertEqual(self.client.post(reverse('roster_generate_sessions', args=[other])).status_code, 404)
        self.assertEqual(
            self.client.post(reverse('roster_add_student', args=[other]), {'student_id': self.student.pk}).status_code,
            404)
        self.other_roster.refresh_from_db()
        self.assertEqual(self.other_roster.status, 'active')
        self.assertFalse(self.other_roster.students.exists())
        # Their own roster still works.
        self.assertEqual(self.client.get(reverse('roster_detail', args=[self.roster.pk])).status_code, 200)

    def test_instructor_cannot_create_roster_for_someone_else(self):
        # Instructors can no longer assign a roster to someone else: the posted
        # instructor is ignored, the roster is theirs, and they land on it.
        self.client.force_login(self.instructor)
        response = self.client.post(reverse('roster_create'), {
            'course_code': 'IS303', 'subject': 'Shared', 'section': 'C',
            'instructor': self.other_instructor.pk, 'status': 'active',
        })
        created = ClassRoster.objects.get(course_code='IS303')
        self.assertEqual(created.instructor, self.instructor)
        self.assertRedirects(response, reverse('roster_detail', args=[created.pk]), fetch_redirect_response=False)

    def test_instructor_creating_own_roster_lands_on_its_detail(self):
        self.client.force_login(self.instructor)
        response = self.client.post(reverse('roster_create'), {
            'course_code': 'IS404', 'subject': 'Mine', 'section': 'D',
            'instructor': self.instructor.pk, 'status': 'active',
        })
        roster = ClassRoster.objects.get(course_code='IS404')
        self.assertRedirects(response, reverse('roster_detail', args=[roster.pk]), fetch_redirect_response=False)

    def test_staff_still_see_every_roster(self):
        for user in (self.admin, self.incharge):
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse('roster_detail', args=[self.other_roster.pk])).status_code, 200)


class AvatarAccessTests(TestCase):
    """compulab.urls.serve_profile_avatar: own avatar for everyone, any
    account's avatar for Admins (Users list / user detail show them)."""

    def setUp(self):
        import shutil
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        self.admin = User.objects.create_user(
            email='avatar-admin@example.com', password='x', role='admin', email_verified=True)
        self.instructor = User.objects.create_user(
            email='avatar-inst@example.com', password='x', role='instructor', email_verified=True)
        self.other = User.objects.create_user(
            email='avatar-other@example.com', password='x', role='instructor', email_verified=True)
        self.instructor.avatar = SimpleUploadedFile('face.png', b'png-bytes', content_type='image/png')
        self.instructor.save()
        self.url = '/' + self.instructor.avatar.url.lstrip('/')

    def _get(self, user):
        self.client.force_login(user)
        response = self.client.get(self.url)
        if hasattr(response, 'streaming_content'):
            b''.join(response.streaming_content)
        return response

    def test_owner_can_load_own_avatar(self):
        self.assertEqual(self._get(self.instructor).status_code, 200)

    def test_admin_can_load_another_users_avatar(self):
        self.assertEqual(self._get(self.admin).status_code, 200)

    def test_non_admin_cannot_load_another_users_avatar(self):
        self.assertEqual(self._get(self.other).status_code, 404)

    def test_anonymous_is_sent_to_login(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response['Location'])


class BackgroundThreadStartupTests(TestCase):
    """notifications.apps must not start the reminder loop for management
    commands other than runserver (same rule as labs.apps / cloud_sync.apps)."""

    def _ready_with_argv(self, argv):
        from unittest.mock import patch
        from django.apps import apps as django_apps

        config = django_apps.get_app_config('notifications')
        with patch('sys.argv', argv), \
                patch('notifications.reminders.start_background_session_reminder_checker') as reminders, \
                patch('notifications.email_queue.start_background_email_worker'):
            config.ready()
        return reminders.called

    def test_management_commands_do_not_start_reminders(self):
        for command in ('test', 'migrate', 'process_email_queue', 'shell'):
            with self.subTest(command=command):
                self.assertFalse(self._ready_with_argv(['manage.py', command]))

    def test_servers_still_start_reminders(self):
        self.assertTrue(self._ready_with_argv(['manage.py', 'runserver', '--noreload']))
        self.assertTrue(self._ready_with_argv([r'C:\venv\Scripts\waitress-serve.exe']))
