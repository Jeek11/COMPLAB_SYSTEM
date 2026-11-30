"""Server side of the lab PC agents: identity, heartbeats, events, connectivity, failover state."""
import datetime
import json
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import ActivityLog
from labs.models import Lab, PC
from scheduling.models import Session, SessionCheckIn

from . import agents, mirror, replica
from .models import AgentEvent, AgentState, SyncQueue, SyncState, SyncedBooking

SECRET = 'agent-secret'
User = get_user_model()
HB = '/labs/api/pc-agent-heartbeat/'
EV = '/labs/api/pc-agent-events/'
INFO = '/labs/api/pc-agent-info/'
CLOUD_IP = '203.0.113.9'      # what every PC looks like from the cloud: the school's public address


def post(client, url, payload, ip=CLOUD_IP):
    return client.post(url, data=json.dumps(payload), content_type='application/json', REMOTE_ADDR=ip)


def ago(seconds):
    return timezone.now() - datetime.timedelta(seconds=seconds)


@override_settings(PC_AGENT_SHARED_SECRET=SECRET, CLOUD_SYNC_ROLE='edge', CLOUD_SERVER_URL='')
class Base(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Lab 01')
        self.pc = PC.objects.create(lab=self.lab, pc_id='PC01', ip_address='192.168.1.51', status='offline')
        self.pc2 = PC.objects.create(lab=self.lab, pc_id='PC02', ip_address='192.168.1.52', status='online')
        self.user = User.objects.create_user(email='juan@gmail.com', password='x', role='student',
                                             first_name='Juan', last_name='Cruz', id_number='2023-0001')

    def hb(self, **kw):
        base = {'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': 'PC01', 'agent_uuid': 'A' * 8, 'boot_id': 'boot-1',
                'seq': 1, 'sent_at': ago(1).isoformat(), 'hostname': 'LAB1-PC01', 'ip': '192.168.1.51',
                'agent_version': '2.0', 'active_server': 'edge', 'edge_reachable': True, 'cloud_reachable': True,
                'ui_running': True, 'queue_depth': 0, 'state': {'locked': True}}
        base.update(kw)
        return base

    def state(self):
        return AgentState.objects.get(pc=self.pc)


class IdentityTests(Base):
    def test_agent_is_found_by_lab_and_pc_id_from_any_address(self):
        r = post(self.client, INFO, {'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': 'PC01'})
        self.assertEqual((r.json()['ok'], r.json()['pc_id']), (True, 'PC01'))

    def test_old_agents_are_still_found_by_ip(self):
        r = post(self.client, INFO, {'secret': SECRET}, ip='192.168.1.51')
        self.assertEqual(r.json()['pc_id'], 'PC01')

    def test_unknown_identity_is_not_registered_and_nothing_is_created(self):
        before = PC.objects.count()
        r = post(self.client, INFO, {'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': 'PC99'})
        self.assertFalse(r.json()['ok'])
        r = post(self.client, HB, self.hb(pc_id='PC99'))
        self.assertFalse(r.json()['ok'])
        self.assertEqual(PC.objects.count(), before)
        self.assertFalse(AgentState.objects.exists())

    def test_one_lan_pc_cannot_speak_for_another(self):
        r = post(self.client, INFO, {'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': 'PC01'}, ip='192.168.1.52')
        self.assertFalse(r.json()['ok'])

    def test_wrong_secret_is_rejected(self):
        self.assertEqual(post(self.client, HB, self.hb(secret='nope')).status_code, 403)
        self.assertEqual(post(self.client, EV, {'secret': 'nope', 'events': []}).status_code, 403)

    def test_login_works_through_identity_from_the_cloud(self):
        session = Session.objects.create(
            lab=self.lab, requester_type='student', requester_name='Juan Cruz', requester_id_number='2023-0001',
            instructor=self.user, reservation_code='EAAA111', subject='S', date=timezone.localdate(),
            start_time=datetime.time(0, 0), end_time=datetime.time(23, 59))
        with override_settings(CLOUD_SYNC_ROLE='cloud'):
            r = post(self.client, '/labs/api/pc-agent-login/',
                     {'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': 'PC01',
                      'id_number': '2023-0001', 'reservation_code': 'EAAA111'})
        self.assertTrue(r.json()['ok'], r.json())
        self.assertTrue(SessionCheckIn.objects.filter(session=session, id_number='2023-0001', pc=self.pc).exists())


class HeartbeatTests(Base):
    def test_heartbeat_is_stored_and_marks_an_offline_pc_online(self):
        r = post(self.client, HB, self.hb())
        self.assertEqual((r.status_code, r.json()['ok']), (200, True))
        st = self.state()
        self.assertEqual((st.hostname, st.agent_ip, st.via, st.active_server, st.locked),
                         ('LAB1-PC01', '192.168.1.51', 'direct', 'edge', True))
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'online')

    def test_duplicates_and_older_sequence_numbers_are_ignored(self):
        post(self.client, HB, self.hb(seq=5, hostname='first'))
        self.assertTrue(post(self.client, HB, self.hb(seq=5, hostname='dup')).json()['duplicate'])
        self.assertTrue(post(self.client, HB, self.hb(seq=3, hostname='old')).json()['duplicate'])
        self.assertEqual(self.state().hostname, 'first')

    def test_a_restarted_agent_may_start_counting_again(self):
        post(self.client, HB, self.hb(seq=50))
        post(self.client, HB, self.hb(seq=1, boot_id='boot-2', hostname='after reboot'))
        self.assertEqual((self.state().hostname, self.state().last_seq), ('after reboot', 1))

    def test_a_replayed_queued_heartbeat_cannot_rewind_the_state(self):
        post(self.client, HB, self.hb(seq=9, sent_at=ago(1).isoformat(), hostname='newest'))
        r = post(self.client, HB, self.hb(seq=2, boot_id='boot-0', queued=True, sent_at=ago(600).isoformat(), hostname='ancient'))
        self.assertTrue(r.json().get('stale'))
        self.assertEqual(self.state().hostname, 'newest')

    def test_a_second_machine_cannot_hijack_a_live_pc(self):
        post(self.client, HB, self.hb(agent_uuid='AAAA'))
        r = post(self.client, HB, self.hb(agent_uuid='BBBB', seq=2, boot_id='x'))
        self.assertEqual(r.status_code, 409)
        self.assertTrue(self.state().identity_conflict)
        self.assertEqual(PC.objects.count(), 2)

    def test_a_replacement_machine_is_accepted_once_the_old_one_is_silent(self):
        post(self.client, HB, self.hb(agent_uuid='AAAA'))
        AgentState.objects.filter(pc=self.pc).update(last_heartbeat=ago(600))
        r = post(self.client, HB, self.hb(agent_uuid='BBBB', seq=1, boot_id='b2'))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.state().agent_uuid, 'BBBB')

    def test_heartbeat_is_not_logged_as_a_replicated_change(self):
        with override_settings(CLOUD_SERVER_URL='https://cloud.test'):
            replica.reconcile()
            before = replica.ChangeLog.objects.count()
            post(self.client, HB, self.hb())
            self.assertEqual(replica.ChangeLog.objects.count(), before)


class ReconcileRuntimeTests(Base):
    def occupy(self, status='in_use', active=300):
        PC.objects.filter(pk=self.pc.pk).update(status=status, current_user=self.user, last_active=ago(active))

    def test_locked_agent_clears_a_server_that_thinks_someone_is_on(self):
        self.occupy()
        post(self.client, HB, self.hb(state={'locked': True}))
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.current_user), ('online', None))
        self.assertTrue(ActivityLog.objects.filter(action='pc_lock', pc=self.pc).exists())

    def test_a_login_the_server_just_made_is_not_undone_by_an_older_report(self):
        self.occupy(active=3)
        post(self.client, HB, self.hb(state={'locked': True}))
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.current_user), ('in_use', self.user))

    def test_unlocked_agent_teaches_a_server_that_missed_the_login(self):
        post(self.client, HB, self.hb(state={'locked': False, 'user_id_number': '2023-0001', 'student_name': 'Juan Cruz'}))
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.current_user), ('in_use', self.user))

    def test_unknown_user_on_an_unlocked_pc_is_shown_as_a_guest(self):
        post(self.client, HB, self.hb(state={'locked': False, 'user_id_number': 'nobody', 'student_name': 'Visitor'}))
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.current_guest_name), ('in_use', 'Visitor'))

    def test_maintenance_set_by_an_admin_is_never_overridden(self):
        PC.objects.filter(pk=self.pc.pk).update(status='maintenance')
        post(self.client, HB, self.hb(state={'locked': False, 'user_id_number': '2023-0001'}))
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'maintenance')


class EventTests(Base):
    def event(self, kind='logout', occurred=None, **extra):
        return dict({'event_id': str(uuid.uuid4()), 'kind': kind,
                     'occurred_at': (occurred or ago(1)).isoformat(), 'payload': {'reason': 'manual'}}, **extra)

    def body(self, *events):
        return {'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': 'PC01', 'events': list(events)}

    def test_logout_is_applied_once_even_if_sent_twice(self):
        PC.objects.filter(pk=self.pc.pk).update(status='in_use', current_user=self.user)
        ev = self.event()
        first = post(self.client, EV, self.body(ev)).json()
        again = post(self.client, EV, self.body(ev)).json()
        self.assertEqual((first['results'][ev['event_id']], again['results'][ev['event_id']]), ('applied', 'duplicate'))
        self.assertEqual(ActivityLog.objects.filter(action='pc_lock', pc=self.pc).count(), 1)
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.current_user), ('online', None))
        self.assertEqual(AgentEvent.objects.count(), 1)

    def test_a_late_logout_cannot_end_a_newer_session(self):
        session = Session.objects.create(
            lab=self.lab, requester_type='student', requester_name='J', requester_id_number='2023-0001',
            reservation_code='EAAA111', subject='S', date=timezone.localdate(),
            start_time=datetime.time(0, 0), end_time=datetime.time(23, 59))
        SessionCheckIn.objects.create(session=session, id_number='2023-0001', pc=self.pc)
        PC.objects.filter(pk=self.pc.pk).update(status='in_use', current_user=self.user)
        old = self.event(occurred=ago(3600))   # the logout happened an hour ago, before this check-in
        r = post(self.client, EV, self.body(old)).json()
        self.assertEqual(r['results'][old['event_id']], 'stale')
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.current_user, self.user)

    def test_batch_reports_every_accepted_id_so_the_agent_can_clear_its_queue(self):
        a, b = self.event(), self.event(kind='end_session')
        r = post(self.client, EV, self.body(a, b, {'bad': 'event'})).json()
        self.assertEqual(sorted(r['accepted']), sorted([a['event_id'], b['event_id']]))

    def test_unknown_kinds_are_recorded_but_change_nothing(self):
        PC.objects.filter(pk=self.pc.pk).update(status='in_use', current_user=self.user)
        ev = self.event(kind='mystery')
        self.assertEqual(post(self.client, EV, self.body(ev)).json()['results'][ev['event_id']], 'ignored')
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.current_user, self.user)


class ConnectivityTests(Base):
    def set_state(self, pc=None, **kw):
        pc = pc or self.pc
        defaults = dict(via='direct', last_heartbeat=ago(5), edge_reachable=True, cloud_reachable=True)
        defaults.update(kw)
        AgentState.objects.update_or_create(pc=pc, defaults=defaults)

    def link(self, pc=None):
        pc = pc or PC.objects.get(pk=self.pc.pk)
        return agents.annotate([pc])[0].connectivity

    def test_lab_server_fresh_heartbeat_is_connected(self):
        self.set_state()
        self.assertEqual(self.link()['code'], 'connected')

    def test_lab_server_names_the_cloud_when_the_agent_cannot_reach_it(self):
        self.set_state(cloud_reachable=False)
        c = self.link()
        self.assertEqual((c['code'], c['cloud']), ('connected', 'unavailable'))

    def test_pc_answers_ping_but_agent_is_silent(self):
        from django.core.cache import cache
        from labs.network import ping_cache_key
        self.set_state(last_heartbeat=ago(600))
        cache.set(ping_cache_key(self.pc.pk), True)          # the last ping got an answer
        self.addCleanup(cache.delete, ping_cache_key(self.pc.pk))
        c = self.link()
        self.assertEqual(c['code'], 'agent_disconnected')
        self.assertIn('shown Offline', c['detail'])
        # whatever the stored status says, an expired heartbeat reads Offline
        PC.objects.filter(pk=self.pc.pk).update(status='online')
        self.assertEqual(agents.annotate([PC.objects.get(pk=self.pc.pk)])[0].status, 'offline')

    def test_pc_off_is_offline_not_agent_disconnected(self):
        self.set_state(last_heartbeat=ago(600))
        self.assertEqual(self.link()['code'], 'offline')

    def test_pc_that_never_reported_is_unknown(self):
        self.assertEqual(self.link(self.pc)['code'], 'unknown')

    @override_settings(CLOUD_SYNC_ROLE='cloud')
    def test_cloud_shows_direct_reporting_and_names_the_edge_when_it_is_unavailable(self):
        self.set_state(edge_reachable=False, active_server='cloud')
        c = self.link()
        self.assertEqual((c['code'], c['edge']), ('connected', 'unavailable'))
        self.assertIn('Edge server unavailable', c['detail'])

    @override_settings(CLOUD_SYNC_ROLE='cloud')
    def test_cloud_trusts_the_lab_server_while_it_is_reporting(self):
        mirror.mark_edge_seen()
        self.set_state(via='relay', relay_state='agent_disconnected', last_heartbeat=ago(600))
        c = self.link()
        self.assertEqual((c['code'], c['edge']), ('agent_disconnected', 'ok'))

    @override_settings(CLOUD_SYNC_ROLE='cloud')
    def test_cloud_with_no_heartbeat_and_no_lab_server_says_both(self):
        self.set_state(last_heartbeat=ago(600))
        c = self.link()
        self.assertEqual((c['code'], c['edge']), ('offline', 'unavailable'))

    @override_settings(CLOUD_SYNC_ROLE='cloud')
    def test_stale_direct_pc_is_expired_when_the_lab_server_is_not_reporting(self):
        self.set_state(last_heartbeat=ago(600))
        PC.objects.filter(pk=self.pc.pk).update(status='in_use', current_user=self.user)
        self.assertEqual(agents.expire_stale_on_cloud(), 1)
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.current_user), ('offline', None))

    @override_settings(CLOUD_SYNC_ROLE='cloud')
    def test_nothing_is_expired_while_the_lab_server_is_reporting_or_the_heartbeat_is_fresh(self):
        PC.objects.filter(pk=self.pc.pk).update(status='in_use')
        self.set_state(last_heartbeat=ago(600))
        mirror.mark_edge_seen()
        self.assertEqual(agents.expire_stale_on_cloud(), 0)
        SyncState.objects.all().delete()
        self.set_state(last_heartbeat=ago(5))
        self.assertEqual(agents.expire_stale_on_cloud(), 0)

    def test_status_page_and_api_carry_the_connection_state(self):
        admin = User.objects.create_user(email='admin@gmail.com', password='x', role='admin')
        from django.core.cache import cache
        from labs.network import ping_cache_key
        self.set_state(last_heartbeat=ago(600))
        PC.objects.filter(pk=self.pc.pk).update(status='online')
        cache.set(ping_cache_key(self.pc.pk), True)
        self.addCleanup(cache.delete, ping_cache_key(self.pc.pk))
        self.client.force_login(admin)
        page = self.client.get('/labs/pc-status/')
        self.assertContains(page, 'Agent disconnected')
        rows = {r['pc_id']: r for r in self.client.get('/labs/pc-status/api/').json()['pcs']}
        self.assertEqual(rows['PC01']['connectivity'], 'agent_disconnected')
        self.assertIn('connectivity_detail', rows['PC01'])


@override_settings(PC_AGENT_SHARED_SECRET=SECRET, CLOUD_SYNC_ROLE='cloud')
class SnapshotVersusDirectTests(Base):
    def rows(self, **kw):
        row = {'lab_name': 'Lab 01', 'pc_id': 'PC01', 'status': 'in_use', 'last_active': ago(2).isoformat(),
               'current_user_uuid': None, 'current_guest_name': 'Guest', 'current_login_via_override': False,
               'agent': {'hostname': 'H1', 'agent_ip': '192.168.1.51', 'agent_version': '2.0',
                         'active_server': 'edge', 'edge_reachable': True, 'cloud_reachable': True,
                         'locked': False, 'ui_running': True, 'queue_depth': 0, 'state': 'connected',
                         'heartbeat_age': 4.0}}
        row.update(kw)
        return [row]

    def test_snapshot_updates_the_pc_and_remembers_the_relayed_agent_state(self):
        mirror.apply_pc_snapshot(self.rows())
        self.pc.refresh_from_db()
        self.assertEqual((self.pc.status, self.pc.current_guest_name), ('in_use', 'Guest'))
        st = AgentState.objects.get(pc=self.pc)
        self.assertEqual((st.via, st.relay_state, st.hostname), ('relay', 'connected', 'H1'))
        self.assertLess((timezone.now() - st.last_heartbeat).total_seconds(), 30)

    def test_a_pc_reporting_straight_to_the_cloud_is_not_overwritten_by_an_old_snapshot(self):
        post(self.client, HB, self.hb(state={'locked': True}))   # direct, fresh
        mirror.apply_pc_snapshot(self.rows())
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'online')
        self.assertEqual(AgentState.objects.get(pc=self.pc).via, 'direct')

    def test_snapshot_applies_again_once_the_direct_heartbeat_has_expired(self):
        post(self.client, HB, self.hb(state={'locked': True}))
        AgentState.objects.filter(pc=self.pc).update(last_heartbeat=ago(600))
        mirror.apply_pc_snapshot(self.rows())
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.status, 'in_use')

    @override_settings(CLOUD_SYNC_ROLE='edge')
    def test_the_lab_server_snapshot_includes_each_agents_state(self):
        post(self.client, HB, self.hb(state={'locked': False, 'user_id_number': '2023-0001'}))
        row = {r['pc_id']: r for r in mirror.pc_snapshot()}['PC01']
        self.assertEqual(row['agent']['state'], 'connected')
        self.assertEqual(row['agent']['hostname'], 'LAB1-PC01')
        self.assertIsNotNone(row['agent']['heartbeat_age'])
        self.assertIsNone({r['pc_id']: r for r in mirror.pc_snapshot()}['PC02']['agent'])


@override_settings(CLOUD_SYNC_ROLE='edge', CLOUD_SERVER_URL='https://cloud.test', CLOUD_SYNC_API_KEY='k')
class CloudCheckInsReachTheLabServer(Base):
    def make_session(self):
        return Session.objects.create(
            lab=self.lab, requester_type='student', requester_name='J', requester_id_number='2023-0001',
            reservation_code='EAAA111', subject='S', date=timezone.localdate(),
            start_time=datetime.time(0, 0), end_time=datetime.time(23, 59))

    def test_a_check_in_made_on_the_cloud_is_applied_on_the_lab_server_without_echo(self):
        session = self.make_session()
        booking = SyncedBooking.objects.get(session=session)
        SyncQueue.objects.all().delete()
        change = {'model': 'scheduling.SessionCheckIn', 'uuid': str(uuid.uuid4()), 'op': 'upsert',
                  'stamp': timezone.now().isoformat(),
                  'payload': {'session': str(booking.sync_uuid), 'id_number': '2023-0001', 'checkin_type': 'requester'}}
        counts = replica.apply_changes([change], origin='cloud')
        self.assertEqual((counts['applied'], counts['failed'], counts['pending']), (1, 0, 0))
        self.assertTrue(SessionCheckIn.objects.filter(session=session, id_number='2023-0001').exists())
        self.assertFalse(SyncQueue.objects.filter(object_type='checkin').exists())  # no ping-pong

    def test_the_same_check_in_arriving_twice_does_not_duplicate(self):
        session = self.make_session()
        SessionCheckIn.objects.create(session=session, id_number='2023-0001', checkin_type='requester')
        booking = SyncedBooking.objects.get(session=session)
        change = {'model': 'scheduling.SessionCheckIn', 'uuid': str(uuid.uuid4()), 'op': 'upsert',
                  'stamp': timezone.now().isoformat(),
                  'payload': {'session': str(booking.sync_uuid), 'id_number': '2023-0001', 'checkin_type': 'requester'}}
        replica.apply_changes([change], origin='cloud')
        self.assertEqual(SessionCheckIn.objects.filter(session=session, id_number='2023-0001').count(), 1)

    @override_settings(CLOUD_SYNC_ROLE='cloud')
    def test_check_ins_made_on_the_cloud_are_queued_for_the_lab_server(self):
        session = self.make_session()
        replica.ChangeLog.objects.all().delete()
        SessionCheckIn.objects.create(session=session, id_number='2023-0001', checkin_type='requester')
        self.assertTrue(replica.ChangeLog.objects.filter(model_label='scheduling.SessionCheckIn').exists())

    def test_check_ins_made_on_the_lab_server_use_the_booking_flow_only(self):
        session = self.make_session()
        replica.ChangeLog.objects.all().delete()
        SessionCheckIn.objects.create(session=session, id_number='2023-0001', checkin_type='requester')
        self.assertFalse(replica.ChangeLog.objects.filter(model_label='scheduling.SessionCheckIn').exists())
        self.assertTrue(SyncQueue.objects.filter(object_type='checkin').exists())
