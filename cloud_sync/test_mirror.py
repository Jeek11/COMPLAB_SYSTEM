"""Tests for the read-only cloud mirror: issues, PC/account log, PC activity, PC status."""
import json

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from accounts.models import ActivityLog
from issues.models import Issue
from labs.models import Lab, PC, PCActivityLog

from . import mirror, signals
from .models import (
    MirrorAccountLog, MirrorIssue, MirrorPC, MirrorPCActivity, SyncQueue, SyncState,
)

KEY = 'test-key'
AUTH = {'HTTP_AUTHORIZATION': f'Bearer {KEY}'}
User = get_user_model()


def post_json(client, url, payload, **extra):
    return client.post(url, data=json.dumps(payload), content_type='application/json', **extra)


class MirrorBase(TestCase):
    def setUp(self):
        signals._last_sample.clear()
        self.lab = Lab.objects.create(name='Lab 01')
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC01', status='online')
        self.staff = User.objects.create_user(
            email='staff@gmail.com', password='x', role='incharge', first_name='Sam', last_name='Staff')

    def queued(self, kind):
        return list(SyncQueue.objects.filter(object_type=kind).order_by('id'))


class EdgeQueueTests(MirrorBase):
    def test_issue_save_and_delete_are_queued(self):
        issue = Issue.objects.create(
            lab=self.lab, pc=self.pc, reported_by=self.staff, title='Screen flickers', priority='high')
        rows = self.queued('issue')
        self.assertEqual(len(rows), 1)
        p = rows[0].payload
        self.assertEqual((p['edge_pk'], p['lab_name'], p['pc_id'], p['title']),
                         (issue.pk, 'Lab 01', 'PC01', 'Screen flickers'))
        self.assertEqual(p['reported_by'], 'Sam Staff')

        issue.status = 'resolved'
        issue.save()
        self.assertEqual(len(self.queued('issue')), 2)  # every change is sent
        self.assertEqual(self.queued('issue')[-1].payload['status'], 'resolved')

        pk = issue.pk
        issue.delete()
        gone = self.queued('issue_deleted')
        self.assertEqual(len(gone), 1)
        self.assertEqual(gone[0].payload, {'edge_pk': pk})

    def test_account_log_is_queued_once_on_create(self):
        entry = ActivityLog.objects.create(
            actor=self.staff, action='pc_shutdown', target_identifier='PC01', pc=self.pc, details='bulk')
        rows = self.queued('account_log')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].payload['edge_pk'], entry.pk)
        self.assertEqual((rows[0].payload['lab_name'], rows[0].payload['pc_id']), ('Lab 01', 'PC01'))
        entry.details = 'edited'
        entry.save()
        self.assertEqual(len(self.queued('account_log')), 1)  # edits are not re-sent

    def test_pc_activity_only_sends_changes(self):
        def sample(title, url=''):
            return PCActivityLog.objects.create(
                pc=self.pc, student=self.staff, window_title=title, page_url=url)

        sample('Docs - Chrome')
        sample('Docs - Chrome')   # same as the last one: not sent
        sample('Docs - Chrome')
        self.assertEqual(len(self.queued('activity_log')), 1)
        sample('Docs - Chrome', 'https://example.com')  # page changed: sent
        sample('Notepad')                              # window changed: sent
        self.assertEqual(len(self.queued('activity_log')), 3)

    def test_pc_activity_heartbeat_resends_after_a_while(self):
        s = PCActivityLog.objects.create(pc=self.pc, student=self.staff, window_title='A')
        self.assertEqual(len(self.queued('activity_log')), 1)
        self.assertFalse(signals.should_send_sample(s, now=0))  # replaced below
        base = signals._last_sample[self.pc.pk][1]
        self.assertFalse(signals.should_send_sample(s, now=base + 10))
        self.assertTrue(signals.should_send_sample(s, now=base + signals.PC_SAMPLE_HEARTBEAT_SECONDS + 1))

    @override_settings(CLOUD_SYNC_ROLE='cloud')
    def test_cloud_never_queues_mirror_records(self):
        Issue.objects.create(lab=self.lab, title='x')
        ActivityLog.objects.create(actor=self.staff, action='pc_lock', target_identifier='PC01')
        PCActivityLog.objects.create(pc=self.pc, window_title='A')
        self.assertFalse(SyncQueue.objects.exists())

    def test_pc_snapshot_reports_guest_and_user(self):
        self.pc.status, self.pc.current_guest_name = 'in_use', 'Walk-in Guest'
        self.pc.save()
        PC.objects.create(lab=self.lab, pc_id='PC02', status='in_use', current_user=self.staff)
        rows = {r['pc_id']: r for r in mirror.pc_snapshot()}
        self.assertEqual(rows['PC01']['current_user'], 'Walk-in Guest')
        self.assertTrue(rows['PC01']['is_guest'])
        self.assertEqual(rows['PC02']['current_user'], 'Sam Staff')
        self.assertFalse(rows['PC02']['is_guest'])


@override_settings(CLOUD_SYNC_ROLE='cloud', CLOUD_SYNC_API_KEY=KEY)
class CloudApplyTests(MirrorBase):
    def send(self, kind, payload, edge_id='11111111-1111-1111-1111-111111111111'):
        r = post_json(self.client, '/api/sync/', {'records': [
            {'edge_id': edge_id, 'object_type': kind, 'local_id': 0, 'payload': payload}]}, **AUTH)
        self.assertEqual(r.status_code, 200)
        return r.json()

    def issue_payload(self, **kw):
        base = {'edge_pk': 7, 'lab_name': 'Lab 99', 'pc_id': 'PC09', 'title': 'No network',
                'description': 'cable', 'issue_type': 'network', 'priority': 'high', 'status': 'open',
                'reported_by': 'Ana', 'assigned_to': '', 'notes': '', 'resolution_notes': '',
                'created_at': '2026-10-20T08:00:00+08:00', 'resolved_at': None}
        base.update(kw)
        return base

    def test_issue_created_updated_deleted_without_lab_existing_on_cloud(self):
        # 'Lab 99' does not exist on the cloud: the mirror must not care.
        self.assertEqual(self.send('issue', self.issue_payload())['accepted_edge_ids'],
                         ['11111111-1111-1111-1111-111111111111'])
        i = MirrorIssue.objects.get(edge_pk=7)
        self.assertEqual((i.lab_name, i.title, i.status), ('Lab 99', 'No network', 'open'))

        self.send('issue', self.issue_payload(status='resolved', resolution_notes='replaced cable'),
                  edge_id='22222222-2222-2222-2222-222222222222')
        self.assertEqual(MirrorIssue.objects.count(), 1)
        i.refresh_from_db()
        self.assertEqual((i.status, i.resolution_notes), ('resolved', 'replaced cable'))

        self.send('issue_deleted', {'edge_pk': 7}, edge_id='33333333-3333-3333-3333-333333333333')
        self.assertFalse(MirrorIssue.objects.exists())

    def test_resending_the_same_record_does_not_duplicate(self):
        for _ in range(3):
            self.send('issue', self.issue_payload())
        self.assertEqual(MirrorIssue.objects.count(), 1)

    def test_account_log_and_activity_are_stored(self):
        self.send('account_log', {
            'edge_pk': 1, 'actor': 'Sam', 'action': 'pc_unlock', 'target_identifier': '2023-1',
            'details': 'ok', 'lab_name': 'Lab 01', 'pc_id': 'PC01', 'created_at': '2026-10-20T09:00:00+08:00'},
            edge_id='44444444-4444-4444-4444-444444444444')
        self.send('activity_log', {
            'edge_pk': 5, 'lab_name': 'Lab 01', 'pc_id': 'PC01', 'student_name': 'Juan',
            'student_id_number': '2023-1', 'guest_name': '', 'window_title': 'Docs',
            'page_url': 'https://docs.example', 'via_override': False,
            'captured_at': '2026-10-20T09:01:00+08:00'},
            edge_id='55555555-5555-5555-5555-555555555555')
        self.assertEqual(MirrorAccountLog.objects.get().action, 'pc_unlock')
        a = MirrorPCActivity.objects.get()
        self.assertEqual((a.student_name, a.page_url), ('Juan', 'https://docs.example'))

    def test_overlong_values_are_trimmed_not_rejected(self):
        self.send('issue', self.issue_payload(title='T' * 500, lab_name='L' * 300))
        i = MirrorIssue.objects.get()
        self.assertEqual((len(i.title), len(i.lab_name)), (200, 100))

    def test_pc_snapshot_endpoint_replaces_state_and_marks_heartbeat(self):
        rows = [
            {'lab_name': 'Lab 01', 'pc_id': 'PC01', 'status': 'in_use', 'current_user': 'Juan',
             'current_user_id_number': '2023-1', 'is_guest': False, 'last_active': '2026-10-20T09:00:00+08:00'},
            {'lab_name': 'Lab 01', 'pc_id': 'PC02', 'status': 'offline'},
        ]
        r = post_json(self.client, '/api/sync/pcs/', {'pcs': rows}, **AUTH)
        self.assertEqual((r.status_code, r.json()['count']), (200, 2))
        self.assertEqual(MirrorPC.objects.count(), 2)
        self.assertIsNotNone(mirror.edge_last_seen())

        # PC02 was removed on the lab server -> disappears here too; PC01 is updated
        rows = [dict(rows[0], status='online', current_user='')]
        post_json(self.client, '/api/sync/pcs/', {'pcs': rows}, **AUTH)
        self.assertEqual(list(MirrorPC.objects.values_list('pc_id', 'status')), [('PC01', 'online')])

    def test_pc_snapshot_endpoint_security(self):
        self.assertEqual(post_json(self.client, '/api/sync/pcs/', {'pcs': []}).status_code, 403)
        bad = {'HTTP_AUTHORIZATION': 'Bearer nope'}
        self.assertEqual(post_json(self.client, '/api/sync/pcs/', {'pcs': []}, **bad).status_code, 403)
        self.assertEqual(self.client.get('/api/sync/pcs/', **AUTH).status_code, 405)
        self.assertEqual(post_json(self.client, '/api/sync/pcs/', {'pcs': 'x'}, **AUTH).status_code, 400)

    @override_settings(CLOUD_SYNC_ROLE='edge')
    def test_pc_snapshot_endpoint_does_not_exist_on_the_lab_server(self):
        self.assertEqual(post_json(self.client, '/api/sync/pcs/', {'pcs': []}, **AUTH).status_code, 404)

    def test_prune_removes_old_activity_but_keeps_recent(self):
        from django.utils import timezone
        import datetime
        now = timezone.now()
        MirrorPCActivity.objects.create(edge_pk=1, lab_name='L', pc_id='P', captured_at=now - datetime.timedelta(days=40))
        MirrorPCActivity.objects.create(edge_pk=2, lab_name='L', pc_id='P', captured_at=now - datetime.timedelta(days=1))
        mirror.prune_old(force=True)
        self.assertEqual(list(MirrorPCActivity.objects.values_list('edge_pk', flat=True)), [2])


@override_settings(CLOUD_SYNC_ROLE='cloud', CLOUD_SYNC_API_KEY=KEY)
class EdgeToCloudRoundTrip(MirrorBase):
    def test_what_the_edge_queues_is_exactly_what_the_cloud_can_apply(self):
        # Build the records with the edge role, then apply them with the cloud role.
        with override_settings(CLOUD_SYNC_ROLE='edge'):
            Issue.objects.create(lab=self.lab, pc=self.pc, reported_by=self.staff, title='Fan noise')
            ActivityLog.objects.create(actor=self.staff, action='pc_restart', target_identifier='PC01', pc=self.pc)
            PCActivityLog.objects.create(pc=self.pc, student=self.staff, window_title='Excel')
            rows = list(SyncQueue.objects.filter(object_type__in=['issue', 'account_log', 'activity_log']))
            snapshot = mirror.pc_snapshot()
        self.assertEqual(len(rows), 3)
        records = [{'edge_id': str(r.edge_id), 'object_type': r.object_type, 'local_id': r.local_id,
                    'payload': r.payload} for r in rows]
        result = post_json(self.client, '/api/sync/', {'records': records}, **AUTH).json()
        self.assertEqual(result['errors'], {})
        self.assertEqual(len(result['accepted_edge_ids']), 3)
        post_json(self.client, '/api/sync/pcs/', {'pcs': snapshot}, **AUTH)

        self.assertEqual(MirrorIssue.objects.get().title, 'Fan noise')
        self.assertEqual(MirrorAccountLog.objects.get().action, 'pc_restart')
        self.assertEqual(MirrorPCActivity.objects.get().window_title, 'Excel')
        self.assertEqual(MirrorPC.objects.get().status, 'online')


@override_settings(CLOUD_SYNC_ROLE='cloud')
class MonitorPageTests(MirrorBase):
    def setUp(self):
        super().setUp()
        MirrorPC.objects.create(lab_name='Lab 01', pc_id='PC01', status='in_use', current_user='Juan')
        MirrorIssue.objects.create(edge_pk=1, lab_name='Lab 01', title='Broken mouse', status='open')
        MirrorPCActivity.objects.create(edge_pk=1, lab_name='Lab 01', pc_id='PC01', window_title='Docs - Chrome')
        MirrorAccountLog.objects.create(edge_pk=1, actor='Sam', action='pc_lock', pc_id='PC01', lab_name='Lab 01')

    def test_staff_sees_every_tab(self):
        self.client.force_login(self.staff)
        for tab, text in [('pcs', 'Juan'), ('activity', 'Docs - Chrome'),
                          ('actions', 'pc_lock'), ('issues', 'Broken mouse')]:
            r = self.client.get('/lab-monitor/', {'tab': tab})
            self.assertEqual(r.status_code, 200, tab)
            self.assertContains(r, text)

    def test_page_warns_when_the_lab_server_has_not_reported(self):
        self.client.force_login(self.staff)
        self.assertContains(self.client.get('/lab-monitor/'), 'not reporting right now')
        mirror.mark_edge_seen()
        self.assertNotContains(self.client.get('/lab-monitor/'), 'not reporting right now')

    def test_filters(self):
        self.client.force_login(self.staff)
        r = self.client.get('/lab-monitor/', {'tab': 'issues', 'q': 'zzz'})
        self.assertNotContains(r, 'Broken mouse')
        r = self.client.get('/lab-monitor/', {'tab': 'activity', 'q': 'chrome', 'lab': 'Lab 01'})
        self.assertContains(r, 'Docs - Chrome')

    def test_instructor_and_anonymous_are_blocked(self):
        teacher = User.objects.create_user(email='teach@gmail.com', password='x', role='instructor')
        self.client.force_login(teacher)
        self.assertEqual(self.client.get('/lab-monitor/').status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get('/lab-monitor/').status_code, 302)

    @override_settings(CLOUD_SYNC_ROLE='edge')
    def test_page_does_not_exist_on_the_lab_server(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get('/lab-monitor/').status_code, 404)

    def test_sidebar_shows_monitor_and_hides_live_pc_pages_on_cloud(self):
        self.client.force_login(self.staff)
        html = self.client.get('/lab-monitor/').content.decode()
        self.assertIn('/lab-monitor/', html)
        self.assertNotIn('PC activity log', html)
