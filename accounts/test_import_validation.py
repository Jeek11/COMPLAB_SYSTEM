"""Import validation: PC import and Student import.

Every row is checked before anything is written; over-long values are
reported with a clear message instead of being cut by the database; valid
rows keep importing exactly as before; a database failure during the write
phase leaves nothing half-imported and sends no welcome emails.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.test import TestCase
from django.urls import reverse

from accounts.models import ActivityLog
from labs.models import Lab, PC
from notifications.models import QueuedEmail

User = get_user_model()


def csv_file(text, name='import.csv'):
    return SimpleUploadedFile(name, text.encode('utf-8'), content_type='text/csv')


class PCImportValidationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            email='imp-admin@example.test', password='x', role='admin', email_verified=True)
        cls.lab = Lab.objects.create(name='Import Lab')

    def upload(self, text):
        self.client.force_login(self.admin)
        return self.client.post(reverse('pc_import'), {'file': csv_file(text)})

    def test_valid_rows_import_as_before(self):
        response = self.upload('Lab,PC ID,IP Address,Status\n'
                               'Import Lab,PC01,192.168.50.11,Available\n'
                               'Import Lab,PC02,192.168.50.12,\n')
        self.assertEqual(response.status_code, 200)
        # Phase 4: the status is automatic, so "Available" is a row error (row
        # skipped); the empty value still imports, as Offline with no condition.
        self.assertEqual(sorted(PC.objects.values_list('pc_id', flat=True)), ['PC02'])
        self.assertEqual((PC.objects.get(pc_id='PC02').status, PC.objects.get(pc_id='PC02').condition), ('offline', ''))
        errors = response.context['results']['errors']
        self.assertEqual(len(errors), 1)
        self.assertIn('Row 2', errors[0])

    def test_oversized_pc_id_is_reported_and_not_written(self):
        response = self.upload('Lab,PC ID,IP Address,Status\n'
                               'Import Lab,EXACTLY-10,192.168.50.21,\n'
                               'Import Lab,MUCH-TOO-LONG-01,192.168.50.22,\n'
                               'Import Lab,MUCH-TOO-LONG-02,192.168.50.23,\n')
        self.assertEqual(list(PC.objects.values_list('pc_id', flat=True)), ['EXACTLY-10'])
        errors = response.context['results']['errors']
        self.assertEqual(len(errors), 2)
        self.assertIn('longer than 10 characters', errors[0])

    def test_other_invalid_rows_still_reported(self):
        response = self.upload('Lab,PC ID,IP Address,Status\n'
                               'No Such Lab,PC03,192.168.50.31,\n'
                               'Import Lab,PC04,not-an-ip,\n'
                               'Import Lab,,192.168.50.33,\n')
        self.assertFalse(PC.objects.exists())
        self.assertEqual(len(response.context['results']['errors']), 3)

    def test_database_failure_writes_nothing(self):
        self.client.force_login(self.admin)
        with patch('labs.models.PC.objects.bulk_create', side_effect=DatabaseError('disk full')):
            with self.assertRaises(DatabaseError):
                self.client.post(reverse('pc_import'), {'file': csv_file(
                    'Lab,PC ID,IP Address\nImport Lab,PC05,192.168.50.41\n')})
        self.assertFalse(PC.objects.exists())


class StudentImportValidationTests(TestCase):
    HEADER = 'ID Number,First Name,Last Name,Year Level,Email\n'

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            email='imp-admin2@example.test', password='x', role='admin', email_verified=True)

    def upload(self, rows):
        self.client.force_login(self.admin)
        return self.client.post(reverse('user_import'), {
            'department': 'BSIS', 'file': csv_file(self.HEADER + rows)})

    def students(self):
        return sorted(User.objects.filter(role='student').values_list('id_number', flat=True))

    def test_valid_rows_import_as_before(self):
        # Welcome emails are queued on commit; run those callbacks here
        # (TestCase never commits on its own).
        with self.captureOnCommitCallbacks(execute=True):
            response = self.upload('2026-001,Ana,Reyes,1,ana.reyes@example.test\n'
                                   '2026-002,Ben,Cruz,2,ben.cruz@example.test\n')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.students(), ['2026-001', '2026-002'])
        self.assertEqual(ActivityLog.objects.filter(action='register').count(), 2)
        self.assertEqual(QueuedEmail.objects.filter(subject__icontains='Welcome to CompuLab').count(), 2)

    def test_boundary_lengths_are_accepted(self):
        self.upload(f'{"9" * 50},{"F" * 150},{"L" * 150},1,{"a" * 64}@example.test\n')
        self.assertEqual(self.students(), ['9' * 50])

    def test_oversized_values_are_reported_and_not_written(self):
        response = self.upload(
            f'{"9" * 51},Ana,Reyes,1,long.id@example.test\n'
            f'2026-010,{"F" * 151},Reyes,1,long.first@example.test\n'
            f'2026-011,Ana,{"L" * 151},1,long.last@example.test\n'
            f'2026-012,Ana,Reyes,1,{"a" * 250}@x.test\n'
            '2026-013,Valid,Row,1,valid.row@example.test\n')
        self.assertEqual(self.students(), ['2026-013'])
        skipped = response.context['results']['skipped']
        self.assertEqual(len(skipped), 4)
        messages = ' '.join(e for row in skipped for e in row['errors'])
        for label in ('ID Number is too long', 'First Name is too long', 'Last Name is too long',
                      'Email is too long'):
            self.assertIn(label, messages)

    def test_database_failure_rolls_back_whole_import_and_sends_nothing(self):
        real_save = User.save
        calls = {'n': 0}

        def flaky_save(user, *args, **kwargs):
            if user.role == 'student':
                calls['n'] += 1
                if calls['n'] == 2:
                    raise DatabaseError('connection lost')
            return real_save(user, *args, **kwargs)

        with patch.object(User, 'save', flaky_save), self.captureOnCommitCallbacks(execute=True) as callbacks:
            response = self.upload('2026-020,Ana,Reyes,1,ana2@example.test\n'
                                   '2026-021,Ben,Cruz,1,ben2@example.test\n')
        self.assertEqual(callbacks, [])  # no welcome email scheduled for rolled-back rows
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.students(), [])  # the first row was rolled back too
        self.assertFalse(ActivityLog.objects.filter(action='register').exists())
        self.assertFalse(QueuedEmail.objects.exists())
        self.assertContains(response, 'nothing was imported')
