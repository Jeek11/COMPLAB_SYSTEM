"""Inventory Phase 3: maintenance (start / outcome), Reported Issues = Issues
linked to equipment (+ earlier equipment reports read-only), and starting
maintenance from a report."""
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from issues.models import Issue
from labs.maintenance_workflows import complete_maintenance, start_maintenance
from labs.models import PC, EquipmentIssue, InventoryItem, Lab, MaintenanceLog
from notifications.models import Notification

User = get_user_model()
MODAL = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class InventoryPhase3Tests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab1 = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21))
        cls.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(7), closing_time=time(21))
        cls.pc1 = PC.objects.create(lab=cls.lab1, pc_id='PC-01')
        mk = User.objects.create_user
        cls.admin = mk(email='p3-admin@x.test', password='pw-12345678', role='admin', email_verified=True)
        cls.ic1 = mk(email='p3-ic1@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab1,
                     email_verified=True, first_name='Ian', last_name='One')
        cls.ic2 = mk(email='p3-ic2@x.test', password='pw-12345678', role='incharge', assigned_lab=cls.lab2,
                     email_verified=True)
        cls.inst = mk(email='p3-inst@x.test', password='pw-12345678', role='instructor', email_verified=True)

    def setUp(self):
        self.today = timezone.localdate()
        self.mon = InventoryItem.objects.create(lab=self.lab1, name='Monitor', category='Monitor', asset_type='monitor',
                                                asset_tag='MON-1', quantity=1, condition='fair', assigned_pc=self.pc1)
        self.far = InventoryItem.objects.create(lab=self.lab2, name='Far UPS', category='UPS', asset_type='ups',
                                                asset_tag='UPS-9', quantity=1, condition='good')
        self.report = Issue.objects.create(lab=self.lab1, pc=self.pc1, asset=self.mon, reported_by=self.inst,
                                           title='Screen flickers', description='Since Monday')

    def log(self, **kw):
        return MaintenanceLog.objects.create(equipment=self.mon, maintenance_date=self.today, problem='Flicker', **kw)

    # ---- start
    def test_start_sets_under_maintenance_once(self):
        log = self.log()
        self.mon.refresh_from_db()
        self.assertEqual(self.mon.status, 'in_service')                 # scheduled only: unchanged
        start_maintenance(log, self.ic1)
        self.mon.refresh_from_db()
        log.refresh_from_db()
        self.assertEqual((self.mon.status, log.started_on, log.started_by, log.state),
                         ('under_maintenance', self.today, self.ic1, 'in_progress'))
        start_maintenance(log, self.ic1)                                  # retry: no error, no change
        with self.assertRaises(ValidationError):
            start_maintenance(self.log(), self.ic2)                       # other lab's In-Charge
        InventoryItem.objects.filter(pk=self.mon.pk).update(status='missing')
        with self.assertRaises(ValidationError):
            start_maintenance(self.log(), self.ic1)

    # ---- completion outcomes
    def complete(self, log, outcome, condition='', resolve=False, user=None, when=None):
        return complete_maintenance(log, user or self.ic1, when or self.today, outcome, 'Work done', condition, resolve)

    def test_fixed_returns_to_service_with_the_condition_after_repair(self):
        log = self.log()
        start_maintenance(log, self.ic1)
        self.complete(log, 'fixed', 'good')
        self.mon.refresh_from_db()
        log.refresh_from_db()
        # The "Screen flickers" report (setUp) is still unresolved, so the
        # repaired monitor shows Has issue, not In service, until it is.
        self.assertEqual((self.mon.status, self.mon.condition, self.mon.last_checked), ('has_issue', 'good', self.today))
        self.assertEqual((log.outcome, log.completed_by, log.completion_notes), ('fixed', self.ic1, 'Work done'))
        self.client.force_login(self.ic1)
        self.client.post(reverse('issue_resolve', args=[self.report.pk]), {
            'resolution_notes': 'Verified', 'equipment_working': 'yes', 'verified_equipment_condition': 'good'})
        self.mon.refresh_from_db()
        self.assertEqual((self.mon.status, self.mon.condition), ('in_service', 'good'))

    def test_fixed_while_another_maintenance_is_open_stays_under_maintenance(self):
        first, second = self.log(), self.log()
        start_maintenance(first, self.ic1)
        # A second start on the same item is a duplicate "Under maintenance": refused.
        with self.assertRaises(ValidationError):
            start_maintenance(second, self.ic1)
        second.refresh_from_db()
        self.assertIsNone(second.started_on)
        # Two active records can still exist from older data: completing one
        # must keep the item Under maintenance while the other is in progress.
        MaintenanceLog.objects.filter(pk=second.pk).update(started_on=self.today)
        _, notes = self.complete(first, 'fixed', 'good')
        self.mon.refresh_from_db()
        self.assertEqual(self.mon.status, 'under_maintenance')
        self.assertIn('still in progress', notes[0])

    def test_not_fixed_replaced_and_for_disposal(self):
        log = self.log()
        start_maintenance(log, self.ic1)
        self.complete(log, 'not_fixed')
        self.mon.refresh_from_db()
        self.assertEqual((self.mon.status, self.mon.condition), ('under_maintenance', 'damaged'))
        self.complete(self.log(), 'replaced')
        self.mon.refresh_from_db()
        self.assertEqual((self.mon.status, self.mon.assigned_pc, self.mon.retired_by), ('retired', None, self.ic1))
        move = self.mon.movements.get()
        self.assertEqual((move.from_pc, move.to_pc), (self.pc1, None))
        other = InventoryItem.objects.create(lab=self.lab1, name='Old UPS', category='UPS', asset_type='ups',
                                             asset_tag='UPS-1', quantity=1, condition='damaged',
                                             status='under_maintenance', assigned_pc=self.pc1)
        log = MaintenanceLog.objects.create(equipment=other, maintenance_date=self.today, problem='Dead')
        self.complete(log, 'for_disposal')
        other.refresh_from_db()
        self.assertEqual((other.status, other.assigned_pc), ('for_disposal', None))

    def test_completion_rules(self):
        log = self.log()
        start_maintenance(log, self.ic1)
        for args in (('bogus',), ('fixed', ''), ('fixed', 'damaged')):
            with self.assertRaises(ValidationError):
                self.complete(log, *args)
        with self.assertRaises(ValidationError):
            self.complete(log, 'not_fixed', when=self.today + timedelta(days=1))
        with self.assertRaises(ValidationError):
            self.complete(log, 'not_fixed', when=self.today - timedelta(days=1))   # before it started
        with self.assertRaises(ValidationError):
            complete_maintenance(log, self.ic1, self.today, 'not_fixed', '   ')    # work performed required
        self.complete(log, 'not_fixed')
        with self.assertRaises(ValidationError):
            self.complete(log, 'not_fixed')                                        # once only
        InventoryItem.objects.filter(pk=self.mon.pk).update(status='retired')
        self.complete(self.log(), 'fixed', 'good')
        self.mon.refresh_from_db()
        self.assertEqual(self.mon.status, 'retired')                              # never brought back

    def test_linked_report_is_resolved_only_when_asked(self):
        log = self.log(issue=self.report)
        start_maintenance(log, self.ic1)
        with self.captureOnCommitCallbacks(execute=True):
            self.complete(log, 'not_fixed')
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, 'open')
        second = self.log(issue=self.report)
        with self.captureOnCommitCallbacks(execute=True):
            _, notes = self.complete(second, 'fixed', 'good', resolve=True)
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, 'resolved')
        self.assertIn(f'Maintenance #{second.pk} completed (Fixed)', self.report.resolution_notes)
        self.assertTrue(Notification.objects.filter(user=self.inst, notification_type='issue_resolved').exists())
        self.assertEqual(Notification.objects.filter(event_key=f'maintenance_completed:{second.pk}').count(),
                         Notification.objects.filter(event_key=f'maintenance_completed:{second.pk}')
                         .values('user').distinct().count())             # one per recipient

    def test_resolving_a_report_does_not_repair_the_equipment(self):
        start_maintenance(self.log(issue=self.report), self.ic1)
        self.client.force_login(self.ic1)
        Issue.objects.filter(pk=self.report.pk).update(assigned_technician=self.ic1, status='assigned')
        self.client.post(reverse('issue_resolve', args=[self.report.pk]), {'resolution_notes': 'Closed', 'equipment_working': 'yes', 'verified_equipment_condition': 'fair'})
        self.report.refresh_from_db()
        self.mon.refresh_from_db()
        self.assertEqual((self.report.status, self.mon.status), ('resolved', 'under_maintenance'))

    # ---- pages
    def test_schedule_from_a_report_prefills_links_and_starts(self):
        self.client.force_login(self.ic1)
        r = self.client.get(reverse('maintenance_schedule') + f'?issue={self.report.pk}', **MODAL)
        form = r.context['form']
        self.assertEqual((form.initial['equipment'], form.initial['issue'], form.initial['start_now']),
                         (self.mon.pk, self.report.pk, True))
        self.assertNotIn(self.far, form.fields['equipment'].queryset)          # In-Charge: own lab only
        r = self.client.post(reverse('maintenance_schedule'), {
            'equipment': self.mon.pk, 'problem': 'Flicker', 'maintenance_date': self.today.isoformat(),
            'issue': self.report.pk, 'start_now': 'on', 'assigned_technician': self.ic1.pk}, **MODAL)
        self.assertEqual(r.json().get('success'), True, r.content[:300])
        log = MaintenanceLog.objects.get(issue=self.report)
        self.mon.refresh_from_db()
        self.assertEqual((log.state, self.mon.status), ('in_progress', 'under_maintenance'))
        # a report about another item can't be attached to this one
        other = Issue.objects.create(lab=self.lab1, asset=None, title='Room', reported_by=self.inst)
        spare = InventoryItem.objects.create(lab=self.lab1, name='Spare', category='Monitor', asset_type='monitor',
                                             asset_tag='MON-2', quantity=1, condition='good')
        Issue.objects.filter(pk=other.pk).update(asset=spare)
        r = self.client.post(reverse('maintenance_schedule'), {
            'equipment': self.mon.pk, 'problem': 'x', 'maintenance_date': self.today.isoformat(), 'issue': other.pk},
            **MODAL)
        self.assertIn('equipment', r.context['form'].errors)

    def test_issue_detail_offers_start_maintenance_and_update_links_equipment(self):
        self.client.force_login(self.ic1)
        body = self.client.get(reverse('issue_detail', args=[self.report.pk]), **MODAL).content.decode()
        self.assertIn(f'?issue={self.report.pk}', body)
        start_maintenance(self.log(issue=self.report), self.ic1)
        body = self.client.get(reverse('issue_detail', args=[self.report.pk]), **MODAL).content.decode()
        self.assertNotIn(f'?issue={self.report.pk}', body)                       # one open maintenance at a time
        loose = Issue.objects.create(lab=self.lab1, title='Loose', reported_by=self.inst, assigned_technician=self.ic1,
                                     status='assigned')
        form = self.client.get(reverse('issue_update', args=[loose.pk]), **MODAL).context['form']
        self.assertIn(self.mon, form.fields['asset'].queryset)
        self.assertNotIn(self.far, form.fields['asset'].queryset)

    def test_reported_issues_page_lists_linked_reports_and_earlier_ones_read_only(self):
        """Legacy inventory route redirects to the consolidated Issues page."""
        Issue.objects.create(lab=self.lab2, asset=self.far, title='Far beeps', reported_by=self.admin)
        Issue.objects.create(lab=self.lab1, title='Not about equipment', reported_by=self.inst)
        EquipmentIssue.objects.create(equipment=self.mon, reporter=self.ic1, description='Old report')
        self.client.force_login(self.ic1)

        legacy_url = reverse('equipment_issues')
        redirect = self.client.get(legacy_url)
        self.assertRedirects(
            redirect,
            reverse('issues') + '?report_type=equipment',
            fetch_redirect_response=False,
        )
        r = self.client.get(legacy_url, follow=True)
        self.assertEqual([i.title for i in r.context['issues']], ['Screen flickers'])
        self.assertEqual(
            [e.description for e in r.context['legacy_equipment_reports']], ['Old report']
        )
        self.assertContains(r, 'Earlier equipment reports')
        self.assertContains(r, reverse('issue_detail', args=[self.report.pk]))

        self.client.force_login(self.admin)
        def titles(**filters):
            return [
                i.title for i in self.client.get(
                    reverse('issues'), {'report_type': 'equipment', **filters}
                ).context['issues']
            ]
        self.assertEqual(sorted(titles()), ['Far beeps', 'Screen flickers'])
        self.assertEqual(titles(lab=self.lab2.pk), ['Far beeps'])
        self.assertEqual(titles(status='resolved'), [])

    def test_maintenance_logs_filters_and_pages(self):
        done = self.log()
        complete_maintenance(done, self.ic1, self.today, 'not_fixed', 'Part ordered')
        open_one = self.log()
        self.client.force_login(self.ic1)
        ids = lambda **q: [l.pk for l in self.client.get(reverse('maintenance_logs'), q).context['logs']]
        self.assertEqual(ids(), [open_one.pk, done.pk])                          # open first
        self.assertEqual(ids(state='completed'), [done.pk])
        self.assertEqual(ids(state='scheduled'), [open_one.pk])
        self.assertEqual(ids(outcome='not_fixed'), [done.pk])
        self.assertEqual(self.client.get(reverse('maintenance_logs'), {'per_page': 25}).context['paginator'].per_page, 25)

    def test_maintenance_log_replicates_after_its_report(self):
        from cloud_sync.replica import POLICIES
        labels = [p.label for p in POLICIES]
        self.assertLess(labels.index('issues.Issue'), labels.index('labs.MaintenanceLog'))
