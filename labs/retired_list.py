"""Inventory -> Retired Equipment -> "Remove Selected".

Removing hides a retired record from the Retired Equipment LIST only
(InventoryItem.retired_list_hidden). Nothing is deleted or edited: the record,
its retirement details, maintenance logs, replacement links and workstation
history stay, the Excel / PDF exports still include it, and the PC
restriction rules (labs.pc_restrictions) never read the flag, so no PC's
"Missing required ..." warning changes.

Only a record that already has a recorded replacement may be removed — the
same link (labs.replacement_registration.recorded_replacement) that shows
"Replaced by ..." in the list. A record "Awaiting replacement" stays listed.
"""
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

AWAITING_REASON = 'Awaiting replacement: stays listed until a replacement is recorded.'
MAX_SELECTION = 500


def removal_block_reason(item, replacement=None):
    """'' if the row may be removed from the list, else why not."""
    if item.status != 'retired':
        return 'Not retired.'
    if replacement is None:
        from labs.replacement_registration import recorded_replacement
        replacement = recorded_replacement(item)
    return '' if replacement is not None else AWAITING_REASON


def _back(request, selected=None):
    params = {key: request.POST.get(key, '') for key in ('q', 'type', 'lab', 'per_page', 'page')}
    params = {key: value for key, value in params.items() if value}
    if selected:
        params['selected'] = ','.join(str(pk) for pk in selected)
    url = reverse('inventory_retired')
    return redirect(url + ('?' + urlencode(params) if params else ''))


@login_required
@require_POST
def remove_retired_from_list(request):
    """Hide the selected retired records from the list, all or nothing.

    Every selected id is re-checked on submit, with the rows locked: it must
    be a retired record in the user's laboratory scope, still listed, and have
    a recorded replacement. If any is not, nothing is changed, the selection
    is kept on the page and the message says which ones and why."""
    if request.user.role not in ('admin', 'incharge'):
        raise PermissionDenied
    from labs.inventory import scoped_items
    from labs.inventory_log import log_inventory
    from labs.models import InventoryItem
    from labs.replacement_registration import recorded_replacement

    raw = request.POST.getlist('selected')
    if (not raw or len(raw) > MAX_SELECTION or len(raw) != len(set(raw))
            or any(not value.isdecimal() or int(value) < 1 for value in raw)):
        messages.error(request, 'Select at least one retired record to remove (up to 500).')
        return _back(request)
    ids = [int(value) for value in raw]

    with transaction.atomic():
        items = list(scoped_items(request.user).select_for_update()
                     .filter(pk__in=ids, status='retired', retired_list_hidden=False)
                     .select_related('lab').order_by('pk'))
        found = {item.pk for item in items}
        unavailable = [pk for pk in ids if pk not in found]
        if unavailable:
            messages.error(request, f'{len(unavailable)} selected record(s) are no longer listed, are not retired, '
                                    'or are outside your laboratory. Nothing was removed; refresh the list.')
            return _back(request, [pk for pk in ids if pk in found])
        replacements = {item.pk: recorded_replacement(item) for item in items}
        awaiting = [item for item in items if replacements[item.pk] is None]
        if awaiting:
            tags = ', '.join(item.asset_tag or item.name for item in awaiting)
            messages.error(request, f'{tags}: awaiting replacement, so it must stay listed. Nothing was removed.')
            return _back(request, ids)
        for item in items:
            by = replacements[item.pk]
            log_inventory(request.user, 'inventory_edit', item,
                          f'removed from the Retired Equipment list (replaced by {by.asset_tag or by.name}); '
                          'record and history preserved')
        InventoryItem.objects.filter(pk__in=found).update(retired_list_hidden=True)

    tags = ', '.join(item.asset_tag or item.name for item in items)
    messages.success(request, f'Removed from this list: {tags}. Their records and history are kept and still '
                              'appear in Export Excel / Export PDF.')
    return _back(request)
