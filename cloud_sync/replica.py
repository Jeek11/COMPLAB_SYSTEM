"""
Two-way replication between the lab server (edge) and the cloud.

How it works
------------
* Every replicated row gets a global id (SyncObject.sync_uuid) kept in a side
  table, so the two servers never depend on each other's auto-numbers.
* A save/delete on either server is written to that server's ChangeLog.
* The edge (which can always reach the cloud) exchanges changes with the cloud
  every sync tick: it sends its ChangeLog and receives the cloud's.
* Each row carries the time of its last change. If both servers changed the
  same row, the LATER change wins (ties: the lab server wins). Deletes are
  remembered so an old edit cannot bring a deleted row back.
* A change that arrives before its parent row (e.g. an issue before its lab)
  waits in ReplicaPending and is retried automatically.

Not handled here on purpose
---------------------------
Sessions, booking requests and check-ins keep their own flow (provisional
booking + verdict by the lab server) in conflicts.py / sync.py.
"""
import base64
import contextlib
import datetime
import hashlib
import json
import logging
import threading
import time
import uuid as uuidlib

from django.apps import apps
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import FileField
from django.db.models.signals import post_delete, post_save
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import (
    ChangeLog, ReplicaPending, SyncAlias, SyncedBooking, SyncedRequest, SyncObject, SyncState,
)

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 1_500_000      # avatars up to this size travel inside the change
MAX_ATTEMPTS = 500              # a waiting change is given up on after this many retries
SAMPLE_HEARTBEAT = 300          # PC activity: unchanged samples are re-sent every 5 min
SESSION, REQUEST = 'scheduling.Session', 'scheduling.SessionRequest'


class Pending(Exception):
    """The change cannot be applied yet (its parent row has not arrived)."""


class NotReady(Exception):
    """A row points at something that has no global id yet; try again later."""


def role():
    return getattr(settings, 'CLOUD_SYNC_ROLE', 'edge')


def enabled():
    """A lab server with no cloud configured records nothing."""
    r = role()
    return r == 'cloud' or (r == 'edge' and bool(getattr(settings, 'CLOUD_SERVER_URL', '')))


# ----------------------------------------------------------------------------
# What is replicated
# ----------------------------------------------------------------------------
PC_RUNTIME = ('status', 'last_active', 'current_user', 'current_session',
              'current_guest_name', 'current_login_via_override')


def _normalize_inventory(fields):
    """A server still on the pre-Phase-1 inventory sends the old condition /
    status values: map them the same way migration labs 0022 did, so the row
    is never stored with a value the new code doesn't know. New fields it
    doesn't send are simply left as they are."""
    from labs.models import InventoryItem
    condition = fields.get('condition')
    if condition in InventoryItem.LEGACY_CONDITION:
        if condition == 'needs_check':
            fields['needs_inspection'] = True
        fields['condition'] = InventoryItem.LEGACY_CONDITION[condition]
    status = fields.get('status')
    if status in InventoryItem.LEGACY_STATUS:
        fields['status'] = InventoryItem.LEGACY_STATUS[status]
    return fields


def _nk_lab(f):
    return {'name': f['name']} if f.get('name') else None


def _nk_user(f):
    if f.get('email'):
        return {'email': f['email']}
    if f.get('id_number'):
        return {'id_number': f['id_number'], 'role': f.get('role')}
    return None


def _nk_pc(f):
    return {'lab_id': f['lab_id'], 'pc_id': f['pc_id']}


def _nk_singleton(f):
    return {}


def _nk_checkin(f):
    if f.get('session_id') is None or not f.get('id_number'):
        return None
    return {'session_id': f['session_id'], 'id_number': f['id_number']}


class Policy:
    def __init__(self, label, exclude=(), natural=None, events=None, only_on=None, normalize=None):
        self.label = label
        self.normalize = normalize  # fixes up incoming values (e.g. from a peer on an older version)
        self.only_on = only_on      # log changes only on this server (the other direction has its own flow)
        self.exclude = set(exclude)
        self.natural = natural      # finds "the same row" created independently on both servers
        self.events = events        # append-only log: name of its time field (deletes are not replicated)
        self._fields = None

    @property
    def model(self):
        return apps.get_model(self.label)

    @property
    def fields(self):
        if self._fields is None:
            self._fields = [f for f in self.model._meta.concrete_fields
                            if not f.primary_key and f.name not in self.exclude]
        return self._fields


# Parents first, so a fresh server receives rows in a usable order.
POLICIES = [
    Policy('labs.Lab', natural=_nk_lab),
    Policy('accounts.User', exclude=('last_login',), natural=_nk_user),
    # PC Condition replicates; its links to the issue / maintenance record
    # stay local (those rows replicate after PCs).
    Policy('labs.PC', exclude=PC_RUNTIME + ('condition_issue', 'condition_maintenance'), natural=_nk_pc),
    Policy('scheduling.ClassRoster'),
    Policy('scheduling.RosterStudent'),
    Policy('labs.InventoryItem', normalize=lambda fields: _normalize_inventory(fields)),
    Policy('labs.EquipmentIssue'),
    Policy('labs.ReportLog'),
    Policy('issues.Issue'),
    Policy('labs.MaintenanceLog'),     # after issues.Issue: a maintenance may link its report
    Policy('labs.AssetInspection'),   # after issues.Issue: an inspection may link its discrepancy report
    Policy('labs.AssetMovement'),
    Policy('notifications.AlertSettings', natural=_nk_singleton),
    Policy('scheduling.ManualAttendanceRecord'),
    # Check-ins made on the lab server already reach the cloud through the booking flow;
    # this carries the ones made on the CLOUD (a PC that failed over) back to the lab server.
    Policy('scheduling.SessionCheckIn', natural=_nk_checkin, only_on='cloud'),
    Policy('accounts.ActivityLog', events='created_at'),
    Policy('labs.PCActivityLog', events='captured_at'),
]
BY_LABEL = {p.label: p for p in POLICIES}


def policy_for(obj_or_model):
    model = obj_or_model if isinstance(obj_or_model, type) else type(obj_or_model)
    return BY_LABEL.get(model._meta.label)


# ----------------------------------------------------------------------------
# Switch: changes made BY the replication itself must not be logged again
# ----------------------------------------------------------------------------
_state = threading.local()


@contextlib.contextmanager
def suppress():
    previous = getattr(_state, 'on', False)
    _state.on = True
    try:
        yield
    finally:
        _state.on = previous


def suppressed():
    return getattr(_state, 'on', False)


# ----------------------------------------------------------------------------
# Global ids
# ----------------------------------------------------------------------------
def get_mapping(u):
    m = SyncObject.objects.filter(sync_uuid=u).first()
    if m is not None:
        return m
    alias = SyncAlias.objects.filter(sync_uuid=u).select_related('target').first()
    return alias.target if alias else None


def uuid_of(obj, ensure=True, _seen=None):
    """Global id of a row, or None. Sessions/requests use their existing booking ids."""
    if obj is None:
        return None
    label = obj._meta.label
    if label == SESSION:
        b = SyncedBooking.objects.filter(session=obj).first()
        return str(b.sync_uuid) if b else None
    if label == REQUEST:
        r = SyncedRequest.objects.filter(request=obj).first()
        return str(r.sync_uuid) if r else None
    if label not in BY_LABEL:
        return None
    m = SyncObject.objects.filter(model_label=label, local_pk=obj.pk, deleted=False).first()
    if m is None and ensure:
        record_upsert(obj, _seen=_seen)  # parents are logged before their children
        m = SyncObject.objects.filter(model_label=label, local_pk=obj.pk, deleted=False).first()
    return str(m.sync_uuid) if m else None


def resolve(label, u):
    """The local row for a global id, or None if it has not arrived."""
    if label == SESSION:
        b = SyncedBooking.objects.filter(sync_uuid=u).select_related('session').first()
        return b.session if b else None
    if label == REQUEST:
        r = SyncedRequest.objects.filter(sync_uuid=u).select_related('request').first()
        return r.request if r else None
    m = get_mapping(u)
    if m is None or m.deleted or m.local_pk is None or m.model_label != label:
        return None
    return apps.get_model(label).objects.filter(pk=m.local_pk).first()


# ----------------------------------------------------------------------------
# Row -> change
# ----------------------------------------------------------------------------
def build_payload(obj, pol, ensure=True, _seen=None):
    data = {}
    for f in pol.fields:
        if f.is_relation:
            if getattr(obj, f.attname) is None:
                data[f.name] = None
                continue
            u = uuid_of(getattr(obj, f.name), ensure, _seen)
            if u is None:
                raise NotReady(f.name)
            data[f.name] = u
        elif isinstance(f, FileField):
            data[f.name] = getattr(obj, f.name).name or ''
        else:
            data[f.name] = f.value_from_object(obj)
    return json.loads(json.dumps(data, cls=DjangoJSONEncoder))


def payload_hash(payload):
    return hashlib.sha1(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def _with_files(obj, pol, payload):
    out = dict(payload)
    for f in pol.fields:
        if isinstance(f, FileField) and payload.get(f.name):
            try:
                with f.storage.open(payload[f.name], 'rb') as fh:
                    blob = fh.read(MAX_FILE_BYTES + 1)
                if len(blob) <= MAX_FILE_BYTES:
                    out[f'{f.name}__b64'] = base64.b64encode(blob).decode('ascii')
            except Exception:
                pass
    return out


def record_upsert(obj, _seen=None, force=False):
    """Log this row if (and only if) something that is replicated changed."""
    pol = policy_for(obj)
    if pol is None:
        return False
    _seen = set() if _seen is None else _seen
    key = (pol.label, obj.pk)
    if key in _seen:
        return False
    _seen.add(key)
    obj = pol.model.objects.filter(pk=obj.pk).first()  # read back what is really stored (defaults, rounding)
    if obj is None:
        return False
    try:
        payload = build_payload(obj, pol, True, _seen)
    except NotReady:
        return False
    digest = payload_hash(payload)
    m = SyncObject.objects.filter(model_label=pol.label, local_pk=obj.pk).first()
    if m is not None and not m.deleted and m.content_hash == digest and not force:
        return False
    now = timezone.now()
    if m is None:
        m = SyncObject(model_label=pol.label, local_pk=obj.pk)
    m.stamp, m.content_hash, m.deleted = now, digest, False
    m.save()
    ChangeLog.objects.create(model_label=pol.label, sync_uuid=m.sync_uuid, op='upsert',
                             payload=_with_files(obj, pol, payload), stamp=now)
    return True


def record_delete(obj):
    pol = policy_for(obj)
    if pol is None:
        return
    m = SyncObject.objects.filter(model_label=pol.label, local_pk=obj.pk, deleted=False).first()
    if m is not None:
        _tombstone(pol, m)


def _tombstone(pol, m):
    if pol.events:               # logs are never deleted on the other server
        m.delete()
        return
    now = timezone.now()
    m.deleted, m.local_pk, m.stamp = True, None, now
    m.save()
    ChangeLog.objects.create(model_label=pol.label, sync_uuid=m.sync_uuid, op='delete', payload=None, stamp=now)


# PC activity is sampled every few seconds. Only a CHANGE (other window/page/person)
# is replicated, plus one "still here" sample every SAMPLE_HEARTBEAT seconds.
_live_samples = {}


def _sample_signature(s):
    return (s.student_id, s.guest_name, s.window_title, s.page_url)


def should_log_live_sample(sample, now=None):
    now = time.monotonic() if now is None else now
    prev = _live_samples.get(sample.pc_id)
    sig = _sample_signature(sample)
    if prev and prev[0] == sig and now - prev[1] < SAMPLE_HEARTBEAT:
        return False
    _live_samples[sample.pc_id] = (sig, now)
    return True


def _on_save(sender, instance, created=False, raw=False, **kwargs):
    if raw or suppressed() or not enabled():
        return
    pol = policy_for(sender)
    if pol is None or (pol.events and not created) or (pol.only_on and pol.only_on != role()):
        return
    if pol.label == 'labs.PCActivityLog' and not should_log_live_sample(instance):
        return
    try:
        record_upsert(instance)
    except Exception:  # replication must never break the lab's own save
        log.exception('replica: could not record %s', instance)


def _on_delete(sender, instance, **kwargs):
    if suppressed() or not enabled():
        return
    try:
        record_delete(instance)
    except Exception:
        log.exception('replica: could not record delete of %s', instance)


def connect_signals():
    for pol in POLICIES:
        post_save.connect(_on_save, sender=pol.model, dispatch_uid=f'replica-save-{pol.label}')
        post_delete.connect(_on_delete, sender=pol.model, dispatch_uid=f'replica-del-{pol.label}')


# ----------------------------------------------------------------------------
# Change -> row
# ----------------------------------------------------------------------------
def _dt(value):
    return parse_datetime(value) if isinstance(value, str) else value


def _newer(stamp, origin, current):
    if current is None or stamp > current:
        return True
    return stamp == current and origin == 'edge' and role() == 'cloud'


def _find_natural(pol, fields):
    nk = pol.natural(fields) if pol.natural else None
    if nk is None:
        return None
    qs = pol.model.objects.filter(**nk) if nk else pol.model.objects.all()
    return qs.order_by('pk').first()


def apply_one(ch, origin):
    pol = BY_LABEL.get(ch['model'])
    if pol is None:
        raise ValueError(f'unknown model {ch["model"]}')
    u, stamp = ch['uuid'], _dt(ch['stamp'])
    if ch['op'] == 'delete':
        result = _apply_delete(pol, u, stamp, origin)
    else:
        result = _apply_upsert(pol, u, stamp, origin, ch.get('payload') or {})
    ReplicaPending.objects.filter(sync_uuid=u, stamp__lte=stamp).delete()
    return result


def _apply_delete(pol, u, stamp, origin):
    m = get_mapping(u)
    if m is not None and not _newer(stamp, origin, m.stamp):
        return 'stale'
    if m is not None and m.local_pk is not None and not m.deleted:
        obj = pol.model.objects.filter(pk=m.local_pk).first()
        if obj is not None:
            with suppress():
                obj.delete()
    if m is None:
        m = SyncObject(model_label=pol.label, sync_uuid=u)
    m.local_pk, m.deleted, m.stamp = None, True, stamp
    m.save()
    return 'applied'


def _apply_upsert(pol, u, stamp, origin, data):
    m = get_mapping(u)
    if m is not None and not _newer(stamp, origin, m.stamp):
        return 'stale'

    fields = {}
    for f in pol.fields:
        if f.name not in data:
            continue
        raw = data[f.name]
        if f.is_relation:
            if raw is None:
                if not f.null:
                    raise Pending(f'{f.name} is required')
                fields[f.attname] = None
                continue
            target = resolve(f.related_model._meta.label, raw)
            if target is None:
                raise Pending(f'waiting for {f.related_model._meta.label} {raw}')
            fields[f.attname] = target.pk
        elif isinstance(f, FileField):
            name = raw or ''
            blob = data.get(f'{f.name}__b64')
            if name and blob and not f.storage.exists(name):
                name = f.storage.save(name, ContentFile(base64.b64decode(blob)))
            fields[f.attname] = name
        else:
            fields[f.attname] = None if raw is None else f.to_python(raw)

    if pol.normalize:
        pol.normalize(fields)

    if m is None:  # maybe "the same row" already exists here (e.g. Lab 01 on both servers)
        found = _find_natural(pol, fields)
        if found is not None:
            existing = SyncObject.objects.filter(model_label=pol.label, local_pk=found.pk, deleted=False).first()
            if existing is not None:
                SyncAlias.objects.get_or_create(sync_uuid=u, defaults={'target': existing})
                m = existing
                if not _newer(stamp, origin, m.stamp):
                    return 'stale'
            else:
                m = SyncObject(model_label=pol.label, local_pk=found.pk, sync_uuid=u)

    obj = None
    if m is not None and m.local_pk is not None and not m.deleted:
        obj = pol.model.objects.filter(pk=m.local_pk).first()
    if obj is None:  # a raw save skips auto_now(_add), so a new row needs its timestamps set here
        for f in pol.fields:
            if getattr(f, 'auto_now_add', False) or getattr(f, 'auto_now', False):
                fields.setdefault(f.attname, timezone.now())
    with suppress():
        if obj is None:
            obj = pol.model(**fields)
            obj.save_base(raw=True, force_insert=True)
        else:
            for name, value in fields.items():
                setattr(obj, name, value)
            obj.save_base(raw=True, force_update=True)
        if m is None:
            m = SyncObject(model_label=pol.label, sync_uuid=u)
        m.local_pk, m.deleted, m.stamp = obj.pk, False, stamp
        # same hash a local save would compute, so this is not mistaken for a local edit
        stored = pol.model.objects.get(pk=obj.pk)
        m.content_hash = payload_hash(build_payload(stored, pol, True))
        m.save()
    return 'applied'


def _park(ch, origin, error, failed):
    stamp = _dt(ch['stamp'])
    row = ReplicaPending.objects.filter(sync_uuid=ch['uuid']).first()
    if row is not None and row.stamp > stamp:
        return
    if row is None:
        row = ReplicaPending(sync_uuid=ch['uuid'])
    row.model_label, row.op, row.origin = ch['model'], ch['op'], origin
    row.payload, row.stamp, row.last_error, row.failed = ch.get('payload'), stamp, error[:2000], failed
    row.save()


def retry_pending():
    for row in ReplicaPending.objects.filter(failed=False).order_by('id')[:500]:
        ch = {'model': row.model_label, 'uuid': str(row.sync_uuid), 'op': row.op,
              'payload': row.payload, 'stamp': row.stamp.isoformat()}
        try:
            with transaction.atomic():
                apply_one(ch, row.origin)
        except Pending as e:
            row.attempts += 1
            row.last_error = str(e)[:2000]
            row.failed = row.attempts >= MAX_ATTEMPTS
            row.save()
        except Exception as e:
            row.attempts, row.failed, row.last_error = row.attempts + 1, True, str(e)[:2000]
            row.save()


def apply_changes(changes, origin):
    """Apply a batch from the other server. Never raises for a bad single change."""
    counts = {'applied': 0, 'stale': 0, 'pending': 0, 'failed': 0}
    for ch in changes:
        try:
            with transaction.atomic():
                counts[apply_one(ch, origin)] += 1
        except Pending as e:
            _park(ch, origin, str(e), failed=False)
            counts['pending'] += 1
        except Exception as e:
            log.warning('replica: change %s %s could not be applied: %s', ch.get('model'), ch.get('uuid'), e)
            _park(ch, origin, f'{type(e).__name__}: {e}', failed=True)
            counts['failed'] += 1
    retry_pending()  # a parent that just arrived may unlock waiting children
    return counts


# ----------------------------------------------------------------------------
# Feed, bookkeeping and the cloud's side of an exchange
# ----------------------------------------------------------------------------
def local_feed(after, limit=200, max_bytes=1_500_000):
    out, size = [], 0
    for row in ChangeLog.objects.filter(id__gt=after).order_by('id')[:limit]:
        item = {'seq': row.id, 'model': row.model_label, 'uuid': str(row.sync_uuid), 'op': row.op,
                'payload': row.payload, 'stamp': row.stamp.isoformat()}
        cost = len(json.dumps(item))
        if out and size + cost > max_bytes:
            break
        out.append(item)
        size += cost
    return out


def _state(key, default=''):
    return SyncState.objects.get_or_create(key=key, defaults={'value': default})[0]


def epoch():
    """Changes if the cloud database is ever reset, so the edge knows to start over."""
    return _state('replica_epoch', str(uuidlib.uuid4())).value


def _due(key, seconds):
    row = _state(key, '0')
    if time.time() - float(row.value or 0) < seconds:
        return False
    row.value = str(time.time())
    row.save()
    return True


def reconcile(recent_days=3, force=False):
    """Catch what signals cannot see (queryset.update(), bulk_create, rows that existed
    before sync was switched on) and rows that vanished. Returns how many were logged."""
    if not enabled():
        return 0
    logged = 0
    since = timezone.now() - datetime.timedelta(days=recent_days)
    for pol in POLICIES:
        if pol.only_on and pol.only_on != role():
            continue
        model = pol.model
        mapped = {m.local_pk: m for m in SyncObject.objects.filter(model_label=pol.label, deleted=False)}
        qs = model.objects.all().order_by('pk')
        if pol.events:
            qs = model.objects.filter(**{f'{pol.events}__gte': since}).order_by(pol.events, 'pk')
        seen_samples = {}
        for obj in qs.iterator(chunk_size=500):
            if pol.events:
                if obj.pk in mapped:
                    continue
                if pol.label == 'labs.PCActivityLog':
                    sig, at = _sample_signature(obj), obj.captured_at
                    prev = seen_samples.get(obj.pc_id)
                    if prev and prev[0] == sig and (at - prev[1]).total_seconds() < SAMPLE_HEARTBEAT:
                        continue
                    seen_samples[obj.pc_id] = (sig, at)
            if record_upsert(obj, force=force and not pol.events):
                logged += 1
        if not pol.events:
            alive = set(model.objects.values_list('pk', flat=True))
            for pk, m in mapped.items():
                if pk not in alive:
                    _tombstone(pol, m)
                    logged += 1
    return logged


def prune_events():
    """Cloud only: keep the activity history from growing forever (hourly)."""
    if role() != 'cloud' or not _due('replica_last_prune', 3600):
        return
    now = timezone.now()
    keep_activity = getattr(settings, 'CLOUD_MIRROR_ACTIVITY_KEEP_DAYS', 30)
    keep_logs = getattr(settings, 'CLOUD_MIRROR_LOG_KEEP_DAYS', 365)
    with suppress():
        BY_LABEL['labs.PCActivityLog'].model.objects.filter(
            captured_at__lt=now - datetime.timedelta(days=keep_activity)).delete()
        BY_LABEL['accounts.ActivityLog'].model.objects.filter(
            created_at__lt=now - datetime.timedelta(days=keep_logs)).delete()
    _clean_dead_event_mappings()


def _clean_dead_event_mappings():
    for label in ('labs.PCActivityLog', 'accounts.ActivityLog'):
        model = BY_LABEL[label].model
        alive = set(model.objects.values_list('pk', flat=True))
        dead = [m.pk for m in SyncObject.objects.filter(model_label=label) if m.local_pk not in alive]
        SyncObject.objects.filter(pk__in=dead).delete()


def handle_exchange(body):
    """Cloud side of one round trip with the lab server."""
    from . import mirror

    changes = body.get('changes') or []
    pull_after = int(body.get('pull_after') or 0)
    if changes:
        apply_changes(changes, origin='edge')
    accepted = max((c['seq'] for c in changes), default=None)
    ChangeLog.objects.filter(id__lte=pull_after).delete()  # the edge confirmed it has these
    if _due('replica_last_reconcile', 300):
        reconcile()
    prune_events()
    mirror.mark_edge_seen()
    return {'epoch': epoch(), 'accepted_up_to': accepted, 'changes': local_feed(pull_after)}
