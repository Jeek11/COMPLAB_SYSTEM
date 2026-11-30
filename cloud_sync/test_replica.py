"""Tests for the two-way replication engine (replica.py) and its endpoints."""
import datetime
import json
import shutil
import tempfile
import uuid
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import ActivityLog
from issues.models import Issue
from labs import network
from labs.models import Lab, PC, PCActivityLog
from scheduling.models import ManualAttendanceRecord, Session

from . import mirror, replica, sync
from .models import (
    ChangeLog, ReplicaPending, SyncAlias, SyncedBooking, SyncObject, SyncState,
)

KEY = 'test-key'
AUTH = {'HTTP_AUTHORIZATION': f'Bearer {KEY}'}
User = get_user_model()
EDGE = dict(CLOUD_SYNC_ROLE='edge', CLOUD_SERVER_URL='https://cloud.test', CLOUD_SYNC_API_KEY=KEY)
CLOUD = dict(CLOUD_SYNC_ROLE='cloud', CLOUD_SYNC_API_KEY=KEY)


def post_json(client, url, payload, **extra):
    return client.post(url, data=json.dumps(payload), content_type='application/json', **extra)


def wipe_peer():
    """Make this database look like a brand-new server that has never synced."""
    with replica.suppress():
        for pol in reversed(replica.POLICIES):
            pol.model.objects.all().delete()
    for model in (SyncObject, SyncAlias, ChangeLog, ReplicaPending):
        model.objects.all().delete()


def stamp(minutes=0):
    return (timezone.now() + datetime.timedelta(minutes=minutes)).isoformat()


def change(model, u, payload, op='upsert', when=None):
    return {'model': model, 'uuid': u, 'op': op, 'payload': payload, 'stamp': when or stamp()}


@override_settings(**EDGE)
class Base(TestCase):
    def setUp(self):
        replica._live_samples.clear()
        self.lab = Lab.objects.create(name='Lab 01')
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC01', ip_address='192.168.1.50')
        self.staff = User.objects.create_user(
            email='staff@gmail.com', password='secret-pw', role='incharge', first_name='Sam', last_name='Staff')

    def uuid_for(self, obj):
        return str(SyncObject.objects.get(model_label=obj._meta.label, local_pk=obj.pk).sync_uuid)

    def feed(self):
        return replica.local_feed(0, limit=10000)


class RecordingTests(Base):
    def test_save_and_delete_are_logged_once_per_real_change(self):
        issue = Issue.objects.create(lab=self.lab, pc=self.pc, reported_by=self.staff, title='Fan noise')
        self.assertEqual(ChangeLog.objects.filter(model_label='issues.Issue', op='upsert').count(), 1)
        issue.save()  # nothing changed -> nothing logged
        self.assertEqual(ChangeLog.objects.filter(model_label='issues.Issue').count(), 1)
        issue.status = 'resolved'
        issue.save()
        self.assertEqual(ChangeLog.objects.filter(model_label='issues.Issue').count(), 2)
        issue.delete()
        self.assertTrue(ChangeLog.objects.filter(model_label='issues.Issue', op='delete').exists())

    def test_parents_are_logged_before_children(self):
        Issue.objects.create(lab=self.lab, pc=self.pc, reported_by=self.staff, title='x')
        order = [c['model'] for c in self.feed()]
        self.assertLess(order.index('labs.Lab'), order.index('issues.Issue'))
        self.assertLess(order.index('accounts.User'), order.index('issues.Issue'))

    def test_pc_runtime_state_is_not_logged_but_configuration_is(self):
        before = ChangeLog.objects.count()
        self.pc.status, self.pc.last_active = 'in_use', timezone.now()
        self.pc.save()
        self.assertEqual(ChangeLog.objects.count(), before)
        self.pc.ip_address = '192.168.1.99'
        self.pc.save()
        self.assertEqual(ChangeLog.objects.count(), before + 1)

    def test_last_login_alone_is_not_a_change(self):
        replica.reconcile()
        ChangeLog.objects.all().delete()
        self.staff.last_login = timezone.now()
        self.staff.save()
        self.assertEqual(ChangeLog.objects.count(), 0)

    def test_pc_activity_logs_only_changes_and_deletes_are_not_replicated(self):
        def sample(title):
            return PCActivityLog.objects.create(pc=self.pc, student=self.staff, window_title=title)

        for _ in range(3):
            sample('Docs')
        sample('Excel')
        self.assertEqual(ChangeLog.objects.filter(model_label='labs.PCActivityLog').count(), 2)
        PCActivityLog.objects.all().delete()  # the nightly wipe on the lab server
        self.assertFalse(ChangeLog.objects.filter(model_label='labs.PCActivityLog', op='delete').exists())

    def test_account_log_is_logged_once(self):
        entry = ActivityLog.objects.create(actor=self.staff, action='pc_lock', target_identifier='PC01', pc=self.pc)
        entry.details = 'edited'
        entry.save()
        self.assertEqual(ChangeLog.objects.filter(model_label='accounts.ActivityLog').count(), 1)

    def test_nothing_is_recorded_when_no_cloud_is_configured(self):
        with override_settings(CLOUD_SERVER_URL=''):
            Issue.objects.create(lab=self.lab, title='quiet')
        self.assertFalse(ChangeLog.objects.filter(model_label='issues.Issue').exists())


class RoundTripTests(Base):
    def test_a_fresh_server_receives_identical_data_with_its_own_ids(self):
        Issue.objects.create(lab=self.lab, pc=self.pc, reported_by=self.staff,
                             title='No network', priority='high', description='cable')
        ActivityLog.objects.create(actor=self.staff, action='pc_unlock', target_identifier='2023-1', pc=self.pc)
        PCActivityLog.objects.create(pc=self.pc, student=self.staff, window_title='Docs', page_url='https://x.test')
        changes = self.feed()
        old_lab_pk, password_hash = self.lab.pk, self.staff.password

        wipe_peer()
        Lab.objects.create(name='Unrelated')  # shifts the auto-numbers, like a peer with its own history
        with override_settings(**CLOUD):
            counts = replica.apply_changes(changes, origin='edge')
            self.assertEqual(counts['failed'] + counts['pending'], 0)
            lab = Lab.objects.get(name='Lab 01')
            self.assertNotEqual(lab.pk, old_lab_pk)
            got = Issue.objects.get(title='No network')
            self.assertEqual((got.lab, got.pc.pc_id, got.reported_by.email, got.priority),
                             (lab, 'PC01', 'staff@gmail.com', 'high'))
            self.assertEqual(User.objects.get(email='staff@gmail.com').password, password_hash)
            self.assertEqual(ActivityLog.objects.get().action, 'pc_unlock')
            self.assertEqual(PCActivityLog.objects.get().page_url, 'https://x.test')
            self.assertEqual(str(SyncObject.objects.get(model_label='issues.Issue', local_pk=got.pk).sync_uuid),
                             next(c['uuid'] for c in changes if c['model'] == 'issues.Issue'))

    def test_applying_changes_does_not_echo_them_back(self):
        Issue.objects.create(lab=self.lab, title='x')
        changes = self.feed()
        wipe_peer()
        with override_settings(**CLOUD):
            replica.apply_changes(changes, origin='edge')
        self.assertEqual(ChangeLog.objects.count(), 0)

    def test_avatar_file_travels_with_the_user(self):
        media = tempfile.mkdtemp()
        try:
            with override_settings(MEDIA_ROOT=media):
                self.staff.avatar.save('face.png', ContentFile(b'PNGDATA'), save=True)
                name = self.staff.avatar.name
                changes = self.feed()
                self.assertTrue(any(c['payload'].get('avatar__b64') for c in changes if c['model'] == 'accounts.User'))
                wipe_peer()
                default_storage.delete(name)
                with override_settings(**CLOUD):
                    replica.apply_changes(changes, origin='edge')
                    user = User.objects.get(email='staff@gmail.com')
                    self.assertEqual(user.avatar.name, name)
                    self.assertEqual(default_storage.open(name).read(), b'PNGDATA')
        finally:
            shutil.rmtree(media, ignore_errors=True)


class ConflictTests(Base):
    def setUp(self):
        super().setUp()
        self.issue = Issue.objects.create(lab=self.lab, title='Old title', status='open')
        self.u = self.uuid_for(self.issue)
        self.lab_u, self.user_u = self.uuid_for(self.lab), None
        self.payload = next(c['payload'] for c in self.feed() if c['uuid'] == self.u)

    def test_newer_change_wins_older_is_ignored(self):
        with override_settings(**CLOUD):
            newer = change('issues.Issue', self.u, dict(self.payload, title='Cloud edit'), when=stamp(5))
            self.assertEqual(replica.apply_changes([newer], 'cloud')['applied'], 1)
            self.issue.refresh_from_db()
            self.assertEqual(self.issue.title, 'Cloud edit')
            older = change('issues.Issue', self.u, dict(self.payload, title='Stale edit'), when=stamp(-60))
            self.assertEqual(replica.apply_changes([older], 'cloud')['stale'], 1)
            self.issue.refresh_from_db()
            self.assertEqual(self.issue.title, 'Cloud edit')

    def test_a_later_local_edit_beats_an_earlier_remote_one(self):
        self.issue.title = 'Edge edit'
        self.issue.save()
        early = change('issues.Issue', self.u, dict(self.payload, title='Cloud edit'), when=stamp(-30))
        self.assertEqual(replica.apply_changes([early], 'cloud')['stale'], 1)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.title, 'Edge edit')

    def test_delete_wins_and_an_old_edit_cannot_bring_it_back(self):
        self.assertEqual(replica.apply_changes([change('issues.Issue', self.u, None, op='delete', when=stamp(5))], 'cloud')['applied'], 1)
        self.assertFalse(Issue.objects.filter(pk=self.issue.pk).exists())
        late = change('issues.Issue', self.u, dict(self.payload, title='Zombie'), when=stamp(1))
        self.assertEqual(replica.apply_changes([late], 'cloud')['stale'], 1)
        self.assertFalse(Issue.objects.exists())

    def test_deleting_locally_logs_a_delete_for_the_peer(self):
        self.issue.delete()
        last = ChangeLog.objects.filter(model_label='issues.Issue').last()
        self.assertEqual((last.op, str(last.sync_uuid)), ('delete', self.u))

    def test_same_lab_created_on_both_servers_becomes_one_lab(self):
        other_server_uuid = str(uuid.uuid4())
        incoming = change('labs.Lab', other_server_uuid, dict(
            next(c['payload'] for c in self.feed() if c['uuid'] == self.lab_u), location='Room 2'), when=stamp(2))
        replica.apply_changes([incoming], 'cloud')
        self.assertEqual(Lab.objects.filter(name='Lab 01').count(), 1)
        self.assertTrue(SyncAlias.objects.filter(sync_uuid=other_server_uuid).exists())
        # later changes that point at the other server's id land on our lab
        pointing = dict(self.payload, lab=other_server_uuid, title='Via alias')
        replica.apply_changes([change('issues.Issue', self.u, pointing, when=stamp(3))], 'cloud')
        self.issue.refresh_from_db()
        self.assertEqual((self.issue.title, self.issue.lab), ('Via alias', self.lab))
        self.assertEqual(Lab.objects.get(name='Lab 01').location, 'Room 2')

    def test_duplicate_unique_value_is_parked_not_fatal(self):
        clash = {'email': 'staff@gmail.com', 'role': 'instructor', 'password': 'x', 'is_active': True}
        out = replica.apply_changes([change('accounts.User', str(uuid.uuid4()), clash)], 'cloud')
        # same email -> treated as the same person (natural key), never a crash or a second account
        self.assertEqual(User.objects.filter(email='staff@gmail.com').count(), 1)
        self.assertEqual(out['failed'], 0)


class WaitingForParentTests(Base):
    def test_child_waits_for_its_lab_then_is_applied(self):
        lab_u, issue_u = str(uuid.uuid4()), str(uuid.uuid4())
        issue = change('issues.Issue', issue_u, {'lab': lab_u, 'pc': None, 'reported_by': None,
                                                  'title': 'Early', 'status': 'open'}, when=stamp(1))
        out = replica.apply_changes([issue], 'cloud')
        self.assertEqual(out['pending'], 1)
        self.assertFalse(Issue.objects.filter(title='Early').exists())
        replica.apply_changes([change('labs.Lab', lab_u, {'name': 'Lab 77'}, when=stamp(0))], 'cloud')
        got = Issue.objects.get(title='Early')
        self.assertEqual(got.lab.name, 'Lab 77')
        self.assertFalse(ReplicaPending.objects.exists())

    def test_record_that_points_at_a_booking_waits_for_the_session(self):
        record_u, booking_u = str(uuid.uuid4()), str(uuid.uuid4())
        payload = {'session': booking_u, 'id_number': '2023-1', 'full_name': 'Juan', 'status': 'present',
                   'marked_by': None, 'marked_at': stamp()}
        self.assertEqual(replica.apply_changes([change('scheduling.ManualAttendanceRecord', record_u, payload)], 'cloud')['pending'], 1)
        session = Session.objects.create(
            lab=self.lab, requester_type='instructor', requester_name='X', requester_id_number='1',
            reservation_code='EAAA111', subject='S', date=datetime.date(2026, 11, 2),
            start_time=datetime.time(9), end_time=datetime.time(10))
        SyncedBooking.objects.filter(session=session).update(sync_uuid=booking_u)
        replica.retry_pending()
        self.assertEqual(ManualAttendanceRecord.objects.get().session, session)


class ReconcileTests(Base):
    def test_edits_that_skip_signals_are_still_caught(self):
        issue = Issue.objects.create(lab=self.lab, title='Before')
        ChangeLog.objects.all().delete()
        Issue.objects.filter(pk=issue.pk).update(title='After')           # no signal
        Issue.objects.bulk_create([Issue(lab=self.lab, title='Bulk')])    # no signal
        self.assertEqual(ChangeLog.objects.count(), 0)
        self.assertEqual(replica.reconcile(), 2)
        titles = {c['payload']['title'] for c in self.feed() if c['model'] == 'issues.Issue'}
        self.assertEqual(titles, {'After', 'Bulk'})
        self.assertEqual(replica.reconcile(), 0)  # nothing left to report

    def test_rows_that_vanish_without_a_signal_are_reported_deleted(self):
        issue = Issue.objects.create(lab=self.lab, title='Gone soon')
        ChangeLog.objects.all().delete()
        with mock.patch.object(replica, 'enabled', return_value=False):
            Issue.objects.filter(pk=issue.pk)._raw_delete(Issue.objects.db)
        replica.reconcile()
        self.assertEqual(ChangeLog.objects.get(model_label='issues.Issue').op, 'delete')

    def test_existing_rows_are_picked_up_on_first_run(self):
        SyncObject.objects.all().delete()
        ChangeLog.objects.all().delete()
        logged = replica.reconcile()
        self.assertGreaterEqual(logged, 3)  # lab, user, pc
        self.assertEqual({c['model'] for c in self.feed()}, {'labs.Lab', 'accounts.User', 'labs.PC'})


@override_settings(**CLOUD)
class ExchangeEndpointTests(TestCase):
    def setUp(self):
        self.lab_u = str(uuid.uuid4())
        self.lab_change = change('labs.Lab', self.lab_u, {'name': 'Lab 05', 'location': 'Floor 2'})

    def exchange(self, body, **extra):
        return post_json(self.client, '/api/sync/exchange/', body, **(extra or AUTH))

    def test_edge_changes_are_applied_and_cloud_changes_come_back(self):
        Lab.objects.create(name='Cloud Lab')  # made on the cloud
        r = self.exchange({'pull_after': 0, 'changes': [dict(self.lab_change, seq=7)]})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body['accepted_up_to'], 7)
        self.assertTrue(Lab.objects.filter(name='Lab 05').exists())
        self.assertEqual([c['payload']['name'] for c in body['changes'] if c['model'] == 'labs.Lab'], ['Cloud Lab'])
        self.assertTrue(mirror.edge_last_seen())

    def test_changes_the_edge_confirms_are_pruned(self):
        Lab.objects.create(name='Cloud Lab')
        first = self.exchange({'pull_after': 0, 'changes': []}).json()
        top = max(c['seq'] for c in first['changes'])
        again = self.exchange({'pull_after': top, 'changes': []}).json()
        self.assertEqual(again['changes'], [])
        self.assertFalse(ChangeLog.objects.filter(id__lte=top).exists())

    def test_cloud_edits_are_not_echoed_back_to_the_edge(self):
        self.exchange({'pull_after': 0, 'changes': [dict(self.lab_change, seq=1)]})
        again = self.exchange({'pull_after': 0, 'changes': []}).json()
        self.assertFalse([c for c in again['changes'] if c['uuid'] == self.lab_u])

    def test_security(self):
        self.assertEqual(self.exchange({'changes': []}, HTTP_AUTHORIZATION='Bearer nope').status_code, 403)
        self.assertEqual(self.client.post('/api/sync/exchange/', data='{}', content_type='application/json').status_code, 403)
        self.assertEqual(self.client.get('/api/sync/exchange/', **AUTH).status_code, 405)
        self.assertEqual(self.client.post('/api/sync/exchange/', data='nope', content_type='application/json', **AUTH).status_code, 400)

    @override_settings(CLOUD_SYNC_ROLE='edge')
    def test_the_lab_server_has_no_exchange_endpoint(self):
        self.assertEqual(self.exchange({'changes': []}).status_code, 404)

    def test_epoch_is_stable(self):
        self.assertEqual(self.exchange({'changes': []}).json()['epoch'], self.exchange({'changes': []}).json()['epoch'])


@override_settings(**EDGE)
class EdgeWorkerTests(Base):
    def test_exchange_pushes_pulls_and_moves_the_cursors(self):
        Issue.objects.create(lab=self.lab, title='From the lab')
        sent = {}
        remote_lab_u = str(uuid.uuid4())

        def fake_post(url, body, api_key, timeout):
            sent.setdefault('bodies', []).append(body)
            top = max((c['seq'] for c in body['changes']), default=None)
            if len(sent['bodies']) == 1:
                incoming = [dict(change('labs.Lab', remote_lab_u, {'name': 'Cloud Lab'}), seq=11)]
                return {'epoch': 'E1', 'accepted_up_to': top, 'changes': incoming}
            return {'epoch': 'E1', 'accepted_up_to': None, 'changes': []}

        with mock.patch.object(sync, '_post_json', fake_post):
            sync.replica_exchange('https://cloud.test', KEY, 5)
        self.assertTrue(sent['bodies'][0]['changes'])
        self.assertTrue(Lab.objects.filter(name='Cloud Lab').exists())
        self.assertEqual(replica._state('replica_pulled').value, '11')
        self.assertEqual(int(replica._state('replica_pushed').value), max(c['seq'] for c in sent['bodies'][0]['changes']))
        self.assertEqual(sent['bodies'][1]['pull_after'], 11)
        self.assertEqual(sent['bodies'][1]['changes'], [])

    def test_unreachable_cloud_changes_nothing(self):
        Issue.objects.create(lab=self.lab, title='Queued')
        with mock.patch.object(sync, '_post_json', side_effect=OSError('offline')):
            sync.replica_exchange('https://cloud.test', KEY, 5)
        self.assertEqual(replica._state('replica_pushed').value, '0')
        self.assertTrue(ChangeLog.objects.filter(model_label='issues.Issue').exists())

    def test_a_reset_cloud_gets_everything_again(self):
        replica._state('replica_cloud_epoch', 'OLD')
        replica._state('replica_pushed', '0').value = '0'
        calls = []

        def fake_post(url, body, api_key, timeout):
            calls.append(body)
            return {'epoch': 'NEW', 'accepted_up_to': max((c['seq'] for c in body['changes']), default=None), 'changes': []}

        with mock.patch.object(sync, '_post_json', fake_post):
            sync.replica_exchange('https://cloud.test', KEY, 5)
        self.assertEqual(replica._state('replica_cloud_epoch').value, 'NEW')
        resent = [c['model'] for body in calls for c in body['changes']]
        self.assertIn('labs.Lab', resent)


@override_settings(**CLOUD)
class CloudBehaviourTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Lab 01')
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC01', status='offline')
        self.user = User.objects.create_user(email='teach@gmail.com', password='x', role='incharge')

    def test_pc_snapshot_updates_the_real_pc_rows_and_marks_the_lab_online(self):
        user_u = replica.uuid_of(self.user)
        rows = [{'lab_name': 'Lab 01', 'pc_id': 'PC01', 'status': 'in_use', 'last_active': stamp(),
                 'current_user_uuid': user_u, 'current_guest_name': '', 'current_login_via_override': False},
                {'lab_name': 'Lab 01', 'pc_id': 'PC99', 'status': 'online'}]  # unknown PC is skipped
        before = ChangeLog.objects.count()
        r = post_json(self.client, '/api/sync/pcs/', {'pcs': rows}, **AUTH)
        self.assertEqual(r.status_code, 200)
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.current_user), ('in_use', self.user))
        self.assertEqual(ChangeLog.objects.count(), before)  # live state is never queued as a change
        self.assertTrue(mirror.edge_last_seen())

    def test_pc_snapshot_endpoint_security(self):
        self.assertEqual(post_json(self.client, '/api/sync/pcs/', {'pcs': []}).status_code, 403)
        self.assertEqual(post_json(self.client, '/api/sync/pcs/', {'pcs': 'x'}, **AUTH).status_code, 400)

    def test_banner_shows_until_the_lab_server_reports(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get('/accounts/dashboard/incharge/'), 'not reporting right now')
        mirror.mark_edge_seen()
        self.assertNotContains(self.client.get('/accounts/dashboard/incharge/'), 'not reporting right now')

    def test_cloud_cannot_control_or_ping_pcs(self):
        ok, detail = network.shutdown_pc(self.pc)
        self.assertFalse(ok)
        self.assertIn('lab server', detail)
        self.assertFalse(network.unlock_pc(self.pc)[0])
        self.assertEqual(network.refresh_pc_statuses([self.pc]), {'checked': 0, 'online': 0, 'offline': 0, 'skipped': 0})

    def test_old_activity_is_pruned_on_the_cloud_only(self):
        old = PCActivityLog.objects.create(pc=self.pc, window_title='old')
        PCActivityLog.objects.filter(pk=old.pk).update(captured_at=timezone.now() - datetime.timedelta(days=45))
        fresh = PCActivityLog.objects.create(pc=self.pc, window_title='fresh')
        SyncState.objects.filter(key='replica_last_prune').delete()
        replica.prune_events()
        self.assertEqual(list(PCActivityLog.objects.values_list('pk', flat=True)), [fresh.pk])


class BootstrapCommandTests(Base):
    def test_command_queues_existing_rows(self):
        from django.core.management import call_command
        from io import StringIO

        SyncObject.objects.all().delete()
        ChangeLog.objects.all().delete()
        out = StringIO()
        call_command('replica_bootstrap', stdout=out)
        self.assertIn('Queued', out.getvalue())
        self.assertTrue(ChangeLog.objects.exists())

    @override_settings(CLOUD_SERVER_URL='')
    def test_command_refuses_when_replication_is_off(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            call_command('replica_bootstrap')
