"""Phase 1 inventory: map old choices to the new ones and fill the new type.

Forward (nothing deleted, nothing split, quantities untouched):
  condition  needs_check -> fair (+ needs_inspection = True), faulty -> damaged
  status     operational -> in_service, under_repair -> under_maintenance
  asset_type set only on a clear match of the category, or of the name when
             the category is generic/empty; otherwise left empty (review list)
Reverse:
  condition  damaged -> faulty; fair with needs_inspection -> needs_check
  status     in_service -> operational, under_maintenance -> under_repair,
             missing -> under_repair, for_disposal / disposed -> retired
             (missing / for_disposal / disposed do not exist before Phase 1)
Bulk UPDATEs: updated_at is not touched and no sync change is queued (each
server runs this migration on its own copy).
"""
import re

from django.db import migrations

# Frozen copy of labs.asset_types (Phase 1), so later edits there can't change this migration.
KEYWORDS = {
    'system_unit': ('system unit', 'system units', 'cpu', 'cpu unit', 'desktop computer', 'desktop unit',
                    'computer unit', 'desktop pc'),
    'monitor': ('monitor', 'monitors', 'lcd monitor', 'led monitor'),
    'keyboard': ('keyboard', 'keyboards'),
    'mouse': ('mouse', 'mice', 'mouses'),
    'ups': ('ups', 'uninterruptible power supply', 'avr ups'),
    'printer': ('printer', 'printers'),
    'projector': ('projector', 'projectors'),
    'network_device': ('router', 'routers', 'network switch', 'switch hub', 'access point', 'network device',
                       'network devices', 'modem', 'wifi router', 'ethernet switch'),
}
BULK_CATEGORY_WORDS = ('cable', 'cables', 'extension', 'extension cord', 'extension cords', 'wire', 'wires',
                       'adapter', 'adapters', 'consumable', 'consumables', 'supplies')
GENERIC_CATEGORIES = {'', 'hardware', 'computer hardware', 'equipment', 'lab equipment', 'peripheral',
                      'peripherals', 'accessory', 'accessories', 'device', 'devices', 'other', 'others',
                      'misc', 'miscellaneous', 'general', 'n/a', 'na', 'none'}


def _norm(text):
    return ' '.join(re.sub(r'[^a-z0-9/]+', ' ', (text or '').lower()).split())


def _types_named_in(text):
    t = f' {_norm(text)} '
    return {code for code, words in KEYWORDS.items() if any(f' {w} ' in t for w in words)}


def classify(category, name):
    cat = _norm(category)
    by_category = _types_named_in(category)
    if cat and cat not in GENERIC_CATEGORIES:
        if len(by_category) == 1 and cat in {w for words in KEYWORDS.values() for w in words}:
            return by_category.pop()
        if any(f' {w} ' in f' {cat} ' for w in BULK_CATEGORY_WORDS):
            return 'other'
        if len(by_category) == 1:
            return by_category.pop()
        return ''
    by_name = _types_named_in(name)
    return by_name.pop() if len(by_name) == 1 else ''


def forward(apps, schema_editor):
    Item = apps.get_model('labs', 'InventoryItem')
    Item.objects.filter(condition='needs_check').update(condition='fair', needs_inspection=True)
    Item.objects.filter(condition='faulty').update(condition='damaged')
    Item.objects.filter(status='operational').update(status='in_service')
    Item.objects.filter(status='under_repair').update(status='under_maintenance')
    for pk, category, name in Item.objects.filter(asset_type='').values_list('pk', 'category', 'name'):
        asset_type = classify(category, name)
        if asset_type:
            Item.objects.filter(pk=pk).update(asset_type=asset_type)


def reverse(apps, schema_editor):
    Item = apps.get_model('labs', 'InventoryItem')
    Item.objects.filter(condition='damaged').update(condition='faulty')
    Item.objects.filter(condition='fair', needs_inspection=True).update(condition='needs_check')
    Item.objects.filter(status='in_service').update(status='operational')
    Item.objects.filter(status__in=('under_maintenance', 'missing')).update(status='under_repair')
    Item.objects.filter(status__in=('for_disposal', 'disposed')).update(status='retired')
    # asset_type / needs_inspection are removed by reversing 0021.


class Migration(migrations.Migration):

    dependencies = [
        ('labs', '0021_inventory_phase1_fields'),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
