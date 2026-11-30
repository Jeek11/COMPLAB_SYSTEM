r"""Focused capacity-sensitive PC Condition warning regressions.

The PC Condition modal that displayed this warning was retired; the
capacity rule itself lives in labs.pc_condition.commitments().

Run: .\.venv312\Scripts\python.exe manage.py test labs.test_pc_reservation_warning
"""
from datetime import time, timedelta
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from labs.models import Lab, PC
from labs.pc_condition import commitments
from scheduling.models import Session, SessionPCAllocation


class PCReservationWarningTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Warning Test Lab', opening_time=time(7), closing_time=time(21))
        cls.admin = get_user_model().objects.create_user(
            email='warning-admin@example.test', password='safe-pass-123', role='admin', email_verified=True)

    def setUp(self):
        self.pc = PC.objects.create(lab=self.lab, pc_id='WARNING-01', status='offline')
        self.future = Session.objects.create(
            lab=self.lab, subject='Programming', date=timezone.localdate() + timedelta(days=2),
            start_time=time(15, 20), end_time=time(16, 20),
            requester_type='walk_in', pcs_requested=1)
        SessionPCAllocation.objects.create(session=self.future, pc=self.pc)

    def test_only_pc_provides_warning_content(self):
        data = commitments(self.pc)
        self.assertTrue(data['no_alternative_pc'])
        self.assertEqual(data['upcoming_count'], 1)
        self.assertEqual([s.subject for s in data['upcoming']], ['Programming'])
        self.assertEqual((data['occupant'], data['session']), ('', None))   # PC not in use

    def test_two_pcs_with_alternative_suppress_warning(self):
        PC.objects.create(lab=self.lab, pc_id='WARNING-02', status='offline')
        data = commitments(self.pc)
        self.assertFalse(data['no_alternative_pc'])
        self.assertEqual(data['upcoming'], [])
        self.assertEqual(data['upcoming_count'], 0)

    def test_two_pcs_both_restricted_show_warning(self):
        PC.objects.create(lab=self.lab, pc_id='WARNING-02', condition='maintenance', status='offline')
        data = commitments(self.pc)
        self.assertTrue(data['no_alternative_pc'])
        self.assertEqual(data['upcoming_count'], 1)

    def test_other_pc_marked_has_issue_is_not_an_alternative(self):
        PC.objects.create(lab=self.lab, pc_id='WARNING-02', condition='issue', status='offline')
        self.assertTrue(commitments(self.pc)['no_alternative_pc'])

    def test_quantity_reservation_without_pinned_pc_is_still_listed(self):
        # Reservations no longer pin PC numbers: the lab's booking is what
        # the last usable PC would leave stranded.
        SessionPCAllocation.objects.filter(session=self.future).delete()
        data = commitments(self.pc)
        self.assertTrue(data['no_alternative_pc'])
        self.assertEqual([s.subject for s in data['upcoming']], ['Programming'])

    def test_one_pc_without_reservations_has_no_warning(self):
        self.future.delete()
        data = commitments(self.pc)
        self.assertTrue(data['no_alternative_pc'])
        self.assertFalse(data['upcoming'])
        self.assertEqual(data['upcoming_count'], 0)
