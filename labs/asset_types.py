"""Equipment types: which inventory items are tracked one by one (each has its
own asset tag and quantity 1) and which are bulk items with a quantity.

The free-text `category` that staff typed is never overwritten; the type is
stored separately in InventoryItem.asset_type. When the category is generic
("Hardware", empty, ...) the item NAME decides, but only on a clear match:
exactly one equipment type named in it. Anything unclear stays untyped and
goes on the review list (manage.py inventory_review).
"""
import re

TRACKED_TYPES = [
    ('system_unit', 'System unit'),
    ('monitor', 'Monitor'),
    ('keyboard', 'Keyboard'),
    ('mouse', 'Mouse'),
    ('ups', 'UPS'),
    ('printer', 'Printer'),
    ('projector', 'Projector'),
    ('network_device', 'Network device'),
]
OTHER = 'other'
ASSET_TYPE_CHOICES = TRACKED_TYPES + [(OTHER, 'Other / bulk item')]
TRACKED = {code for code, _ in TRACKED_TYPES}

# Whole words / phrases that clearly name one type (lower case).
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
# Bulk / consumable categories: keep a quantity.
BULK_CATEGORY_WORDS = ('cable', 'cables', 'extension', 'extension cord', 'extension cords', 'wire', 'wires',
                       'adapter', 'adapters', 'consumable', 'consumables', 'supplies')
# Categories that say nothing about what the item is: use the name instead.
GENERIC_CATEGORIES = {'', 'hardware', 'computer hardware', 'equipment', 'lab equipment', 'peripheral',
                      'peripherals', 'accessory', 'accessories', 'device', 'devices', 'other', 'others',
                      'misc', 'miscellaneous', 'general', 'n/a', 'na', 'none'}


def _norm(text):
    return ' '.join(re.sub(r'[^a-z0-9/]+', ' ', (text or '').lower()).split())


def _types_named_in(text):
    """Every equipment type whose keyword appears as a whole word/phrase."""
    t = f' {_norm(text)} '
    return {code for code, words in KEYWORDS.items() if any(f' {w} ' in t for w in words)}


def classify(category, name):
    """(asset_type or '', how) where how is 'category', 'name', 'bulk' or
    'unclear'. '' means: leave untyped, list for review."""
    cat = _norm(category)
    by_category = _types_named_in(category)
    if cat and cat not in GENERIC_CATEGORIES:
        if len(by_category) == 1 and cat in {w for words in KEYWORDS.values() for w in words}:
            return by_category.pop(), 'category'
        if any(f' {w} ' in f' {cat} ' for w in BULK_CATEGORY_WORDS):
            return OTHER, 'bulk'
        if len(by_category) == 1:
            return by_category.pop(), 'category'
        return '', 'unclear'
    by_name = _types_named_in(name)
    if len(by_name) == 1:
        return by_name.pop(), 'name'
    return '', 'unclear'


def is_tracked(asset_type):
    return asset_type in TRACKED
