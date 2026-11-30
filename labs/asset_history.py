"""Inventory equipment details -> "Transfers and replacements": the saved
AssetMovement rows as a short, plain-English history, newest first.

Display only. Every sentence comes from what the movement itself recorded at
the time (from / to lab and workstation, the related asset), so it stays
right after later transfers; nothing is inferred from where items are now,
and no record, replacement link or PC restriction is touched.

Replacements are written from the point of view of the record being viewed:
  new item ('replacement'): "This keyboard replaced keyboard 001 on PC 01, Lab 01."
  old item ('replaced'):    "This keyboard was replaced by asset tag on PC 01, Lab 01."
"""
from django.urls import reverse
from django.utils.html import format_html

RETIRED_LIKE = ('retired', 'for_disposal', 'disposed')


def _where(pc, lab):
    """'PC 01, Lab 01' / 'Lab 01' / '' from what the movement recorded."""
    if pc is not None and lab is not None:
        return f'{pc.pc_id}, {lab.name}'
    if pc is not None:
        return pc.pc_id
    return lab.name if lab is not None else ''


def _asset_ref(asset, viewable_ids):
    """The related asset's tag (or name), linked to its record when the
    viewer may open it."""
    label = asset.asset_tag or asset.name
    if asset.pk in viewable_ids:
        return format_html('<a href="{}" class="js-modal-link ah-link">{}</a>',
                           reverse('inventory_detail', args=[asset.pk]), label)
    return format_html('<span class="ah-ref">{}</span>', label)


def _transfer_sentence(m):
    same_lab = m.from_lab_id and m.from_lab_id == m.to_lab_id
    if m.from_pc and m.to_pc:
        if same_lab:
            return f'Moved from {m.from_pc.pc_id} to {m.to_pc.pc_id} in {m.to_lab.name}.'
        return f'Moved from {_where(m.from_pc, m.from_lab)} to {_where(m.to_pc, m.to_lab)}.'
    if m.from_pc and not m.to_pc:
        place = f'{m.from_pc.pc_id} in {m.from_lab.name}' if m.from_lab else m.from_pc.pc_id
        if m.resulting_status in RETIRED_LIKE:
            return f'Removed from {place} and marked {m.resulting_status_label}.'
        if m.to_lab and not same_lab:
            return f'Removed from {place} and moved to {m.to_lab.name}.'
        return f'Removed from {place}; not assigned to a workstation.'
    if m.to_pc:
        if m.from_lab and not same_lab:
            return f'Moved from {m.from_lab.name} to {_where(m.to_pc, m.to_lab)}.'
        return f'Assigned to {m.to_pc.pc_id} in {m.to_lab.name}.' if m.to_lab else f'Assigned to {m.to_pc.pc_id}.'
    if m.from_lab and m.to_lab and not same_lab:
        return f'Moved from {m.from_lab.name} to {m.to_lab.name}.'
    lab = m.to_lab or m.from_lab
    return f'Recorded in {lab.name}.' if lab else 'Location not recorded.'


def _replacement_place(m, counterpart):
    """Where the swap happened, as recorded at the time: this row's own
    workstation first, else the other half of the same replacement."""
    if m.kind == 'replacement':
        pc, lab = m.to_pc, m.to_lab or m.from_lab
        if pc is None and counterpart is not None:
            pc, lab = counterpart.from_pc, lab or counterpart.from_lab
    else:
        pc, lab = m.from_pc, m.from_lab or m.to_lab
        if pc is None and counterpart is not None:
            pc, lab = counterpart.to_pc, lab or counterpart.to_lab
    return _where(pc, lab)


def _replacement_sentence(m, kind_word, viewable_ids, counterpart):
    place = _replacement_place(m, counterpart)
    on = format_html(' on {}', place) if place else ''
    if m.related_asset is None:
        if m.kind == 'replaced':
            return format_html('This {} was replaced{}. Replacement item not recorded.', kind_word, on)
        return format_html('This {} was put in as a replacement{}. Replaced item not recorded.', kind_word, on)
    ref = _asset_ref(m.related_asset, viewable_ids)
    if m.kind == 'replaced':
        return format_html('This {} was replaced by {}{}.', kind_word, ref, on)
    return format_html('This {} replaced {}{}.', kind_word, ref, on)


EVENT_LABELS = {'transfer': 'Transfer', 'replaced': 'Replaced', 'replacement': 'Replacement'}


def history_entries(item, user):
    """[{'kind', 'label', 'date', 'sentence', 'recorded_by', 'note'}], newest first."""
    from labs.models import AssetMovement, InventoryItem
    from labs.scope import scope_to_incharge_lab

    movements = list(item.movements.select_related('from_lab', 'from_pc', 'to_lab', 'to_pc', 'related_asset', 'actor')
                     .order_by('-moved_on', '-created_at', '-pk'))
    related_ids = {m.related_asset_id for m in movements if m.related_asset_id}
    viewable_ids = set(scope_to_incharge_lab(InventoryItem.objects.filter(pk__in=related_ids), user, 'lab_id')
                       .values_list('pk', flat=True)) if related_ids else set()
    # the other half of each replacement (for its workstation, if this half lacks it)
    counterparts = {}
    if related_ids:
        for other in (AssetMovement.objects.filter(asset_id__in=related_ids, related_asset=item,
                                                    kind__in=('replaced', 'replacement'))
                      .select_related('from_lab', 'from_pc', 'to_lab', 'to_pc')):
            counterparts.setdefault(other.asset_id, other)
    kind_word = (item.get_asset_type_display() if item.asset_type else (item.category or 'item')).lower()

    entries = []
    for m in movements:
        if m.kind in ('replaced', 'replacement'):
            sentence = _replacement_sentence(m, kind_word, viewable_ids, counterparts.get(m.related_asset_id))
        else:
            sentence = _transfer_sentence(m)
        entries.append({
            'kind': m.kind,
            'label': EVENT_LABELS.get(m.kind, m.get_kind_display()),
            'date': m.moved_on,
            'sentence': sentence,
            'recorded_by': (m.actor.display_name if m.actor else ''),
            'note': (m.reason or '').strip(),
        })
    return entries
