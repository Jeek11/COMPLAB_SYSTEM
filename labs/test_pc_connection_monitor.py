"""Automatic PC connection monitoring (labs/pc_monitor.py).

Connection = the agent heartbeat on the server's clock: fresh within
AGENT_HEARTBEAT_TIMEOUT_SECONDS (60) -> Online, else Offline. A ping reply
never makes a PC Available. Availability while Online: Under maintenance >
Has issue (blocking) > In use > Available. Cards, lists, filters and the live
API must always agree.
"""
import datetime
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cloud_sync.models import AgentState
from issues.models import Issue
from labs import pc_monitor
from labs.models import PC, Lab, MaintenanceLog
from labs.network import refresh_pc_statuses

User = get_user_model()
SECRET = 'monitor-secret'
HB = '/labs/api/pc-agent-heartbeat/'


def ago(seconds):
    return timezone.now() - datetime.timedelta(seconds=seconds)


@override_settings(PC_AGENT_SHARED_SECRET=SECRET, CLOUD_SYNC_ROLE='edge', CLOUD_SERVER_URL='',
                   AGENT_HEARTBEAT_TIMEOUT_SECONDS=60, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
                   EMAIL_KICK_ON_QUEUE=False)
class ConnectionMonitorTests(TestCase):
    def setUp(self):
        self.lab = Lab.objects.create(name='Lab 01')
        self.admin = User.objects.create_user(email='mon-admin@x.test', password='pw-12345678', role='admin',
                                              email_verified=True)
        self.student = User.objects.create_user(email=None, password=None, role='student', id_number='S-100',
                                                first_name='Stu')
        self.seq = 0
        mk = lambda name, status, ip: PC.objects.create(lab=self.lab, pc_id=name, status=status, ip_address=ip)
        self.live = mk('PC 01', 'online', '192.0.2.1')          # heartbeat 5 s ago
        self.expired = mk('PC 02', 'online', '192.0.2.2')       # heartbeat 2 minutes ago, still stored "online"
        self.in_use = mk('PC 03', 'in_use', '192.0.2.3')        # live agent, student signed in
        self.no_agent = mk('PC 04', 'online', '192.0.2.4')      # never reported
        self.no_ip = mk('PC 05', 'online', None)                # no IP on file, heartbeat expired
        PC.objects.filter(pk=self.in_use.pk).update(current_user=self.student)
        self.beat(self.live, 5)
        self.beat(self.expired, 120)
        self.beat(self.in_use, 3)
        self.beat(self.no_ip, 300)

    # ------------------------------------------------------------------ helpers
    def beat(self, pc, seconds_ago):
        AgentState.objects.update_or_create(pc=pc, defaults={'last_heartbeat': ago(seconds_ago), 'via': 'direct'})

    def heartbeat(self, pc, locked=True, **extra):
        self.seq += 1
        payload = {'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': pc.pc_id, 'agent_uuid': f'agent-{pc.pk}',
                   'boot_id': 'boot-1', 'seq': self.seq, 'sent_at': ago(0).isoformat(), 'state': {'locked': locked}}
        payload.update(extra)
        return self.client.post(HB, data=json.dumps(payload), content_type='application/json', REMOTE_ADDR='192.0.2.250')

    def api(self):
        self.client.force_login(self.admin)
        return {row['pc_id']: row for row in self.client.get(reverse('pc_status_api')).json()['pcs']}

    def monitor(self, ping=None, **kw):
        with mock.patch('labs.network._ping_once', return_value=ping):
            return refresh_pc_statuses(PC.objects.select_related('lab'), **kw)

    def status(self, pc):
        pc.refresh_from_db()
        return pc.status

    # ------------------------------------------------------------------ 1-3: valid / expired / disconnected
    def test_valid_heartbeat_is_online_and_available(self):
        row = self.api()['PC 01']
        self.assertEqual((row['status'], row['connection'], row['availability']), ('online', 'online', 'available'))
        self.assertIn('seen', row['connectivity_label'])
        self.assertTrue(row['last_seen'])

    def test_expired_heartbeat_reads_offline_at_once_and_the_monitor_stores_it(self):
        row = self.api()['PC 02']                                  # before any monitor pass
        self.assertEqual((row['status'], row['connection'], row['availability']), ('offline', 'offline', 'offline'))
        self.assertIn('last seen 2 minutes ago', row['connectivity_label'])
        self.monitor(ping=False)
        self.assertEqual(self.status(self.expired), 'offline')
        self.assertEqual(self.status(self.no_ip), 'offline')         # monitored without an IP address

    def test_pc_that_answers_ping_but_has_no_agent_is_never_available(self):
        summary = self.monitor(ping=True)                           # every PC answers ping
        self.assertEqual(self.status(self.expired), 'offline')
        self.assertEqual(self.status(self.no_agent), 'offline')     # 8. no agent data
        self.assertEqual(self.status(self.live), 'online')
        row = self.api()['PC 02']
        self.assertEqual(row['connectivity'], 'agent_disconnected')
        self.assertIn('answers ping but its agent is not reporting', row['connectivity_detail'])
        self.assertEqual(self.api()['PC 04']['connectivity_label'], 'No agent data')
        self.assertEqual((summary['online'], summary['offline']), (2, 3))

    def test_lost_ping_never_takes_a_live_agent_offline(self):
        self.monitor(ping=False)                                    # firewall drops ICMP
        self.assertEqual(self.status(self.live), 'online')
        self.assertEqual(self.status(self.in_use), 'in_use')

    # ------------------------------------------------------------------ 4: reconnect
    def test_reconnecting_agent_comes_back_online_automatically(self):
        self.monitor()
        self.assertEqual(self.status(self.expired), 'offline')
        self.assertEqual(self.heartbeat(self.expired).status_code, 200)
        self.assertEqual(self.status(self.expired), 'online')
        self.assertEqual(self.api()['PC 02']['availability'], 'available')
        # a heartbeat that does not report its lock state also restores the connection
        self.monitor()
        self.assertEqual(self.status(self.no_agent), 'offline')
        self.heartbeat(self.no_agent, locked=None)
        self.assertEqual(self.status(self.no_agent), 'online')

    def test_duplicate_and_delayed_heartbeats_do_not_move_the_clock(self):
        self.heartbeat(self.live)
        first = AgentState.objects.get(pc=self.live).last_heartbeat
        AgentState.objects.filter(pc=self.live).update(last_heartbeat=ago(90))
        dup = self.client.post(HB, data=json.dumps({'secret': SECRET, 'lab_name': 'Lab 01', 'pc_id': 'PC 01',
                                                   'agent_uuid': f'agent-{self.live.pk}', 'boot_id': 'boot-1',
                                                   'seq': self.seq, 'state': {'locked': True}}),
                               content_type='application/json', REMOTE_ADDR='192.0.2.250')
        self.assertTrue(dup.json().get('duplicate'))
        self.assertLess(AgentState.objects.get(pc=self.live).last_heartbeat, first)   # not refreshed by a replay
        self.monitor()
        self.assertEqual(self.status(self.live), 'offline')

    # ------------------------------------------------------------------ 5-7: availability while Online
    def test_availability_priority_while_online(self):
        MaintenanceLog.objects.create(pc=self.live, maintenance_date=timezone.localdate(), started_on=timezone.localdate())
        Issue.objects.create(lab=self.lab, pc=self.in_use, title='No display', blocks_pc_use=True, reported_by=self.admin)
        rows = self.api()
        self.assertEqual(rows['PC 01']['availability'], 'maintenance')          # 5. under maintenance
        self.assertEqual(rows['PC 03']['availability'], 'issue')                # 6. blocking issue beats In use
        Issue.objects.filter(pc=self.in_use).update(status='resolved')
        rows = self.api()
        self.assertEqual(rows['PC 03']['availability'], 'in_use')               # 7. active session
        # Offline always wins, whatever else is true
        self.beat(self.live, 600)
        self.assertEqual(self.api()['PC 01']['availability'], 'offline')

    def test_in_use_pc_whose_agent_goes_silent_is_released(self):
        self.beat(self.in_use, 400)
        self.monitor()
        self.in_use.refresh_from_db()
        self.assertEqual((self.in_use.status, self.in_use.current_user), ('offline', None))

    # ------------------------------------------------------------------ 10: restarts
    def test_server_restart_grace_then_expiry(self):
        with mock.patch.object(pc_monitor, '_PROCESS_STARTED', pc_monitor.time.monotonic()):
            self.monitor(startup_grace=True)                       # just restarted: agents get time to reconnect
            self.assertEqual(self.status(self.expired), 'online')
        with mock.patch.object(pc_monitor, '_PROCESS_STARTED', pc_monitor.time.monotonic() - 3600):
            self.monitor(startup_grace=True)
            self.assertEqual(self.status(self.expired), 'offline')
        # the heartbeat clock lives in the database, so a fresh agent stays Online across a restart
        self.assertEqual(self.status(self.live), 'online')

    def test_cloud_copy_is_not_monitored_by_the_lab_rule(self):
        with override_settings(CLOUD_SYNC_ROLE='cloud'):
            self.assertEqual(self.monitor(), {'checked': 0, 'online': 0, 'offline': 0, 'skipped': 0})
            self.assertEqual(pc_monitor.effective_status(PC.objects.get(pk=self.expired.pk)), 'online')

    # ------------------------------------------------------------------ consistency
    def test_cards_list_filters_and_api_agree(self):
        from labs.pc_state import connectivity_counts
        self.client.force_login(self.admin)
        page = self.client.get(reverse('pc_status'))
        c = page.context
        api = self.client.get(reverse('pc_status_api')).json()
        statuses = [row['status'] for row in api['pcs']]
        cards = (c['available_count'], c['in_use_count'], c['offline_count'])
        self.assertEqual(cards, (statuses.count('online'), statuses.count('in_use'), statuses.count('offline')))
        self.assertEqual(cards, (api['summary']['available'], api['summary']['in_use'], api['summary']['offline']))
        counts = connectivity_counts(PC.objects.all())
        self.assertEqual((counts['online'], counts['in_use'], counts['offline']), cards)
        for key, value in (('online', cards[0]), ('in_use', cards[1]), ('offline', cards[2])):
            listed = self.client.get(reverse('pc_status'), {'status': key}).context['total_filtered']
            self.assertEqual(listed, value, key)
        # no PC whose heartbeat expired is ever listed as Available
        available = {pc.pc_id for pc in self.client.get(reverse('pc_status'), {'status': 'online'}).context['page_obj'].object_list}
        self.assertNotIn('PC 02', available)
        self.assertNotIn('PC 05', available)

    def test_incharge_dashboard_uses_the_same_rule(self):
        from labs.incharge_dashboard import dashboard_data
        incharge = User.objects.create_user(email='mon-ic@x.test', password='pw-12345678', role='incharge',
                                            assigned_lab=self.lab, email_verified=True)
        d = dashboard_data(incharge)
        tiles = {t['pc'].pc_id: t['label'] for t in d['tiles']}
        self.assertEqual(tiles['PC 02'], 'Offline')
        self.assertEqual(tiles['PC 05'], 'Offline')
        self.assertEqual(d['offline'], 2)
        self.assertEqual(self.client.get(d['urls']['offline']).status_code, 302)   # (login required)
        self.client.force_login(incharge)
        self.assertEqual(self.client.get(d['urls']['offline']).context['total_filtered'], d['offline'])
        self.assertEqual(self.client.get(d['urls']['available']).context['total_filtered'], d['available'])
