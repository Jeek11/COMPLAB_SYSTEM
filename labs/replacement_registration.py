"""Optional Add Equipment link to an already-retired asset; does not reactivate it."""
from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from labs.forms import InventoryItemForm
from labs.models import InventoryItem, AssetMovement


def last_known_pc(item):
    """The workstation the retired item belonged to: the recorded retirement
    removal first (labs.pc_restrictions), else its last recorded move off a
    PC, else the PC of its last maintenance. None when nothing is recorded."""
    from labs.models import PC
    from labs.pc_restrictions import retirement_pc_id
    tied = retirement_pc_id(item)
    if tied:
        return PC.objects.filter(pk=tied).first()
    movement = (item.movements.filter(from_pc__isnull=False)
                .select_related('from_pc').order_by('-moved_on', '-created_at').first())
    if movement:
        return movement.from_pc
    maintenance = (item.maintenance_logs.filter(pc__isnull=False)
                   .select_related('pc').order_by('-maintenance_date', '-pk').first())
    return maintenance.pc if maintenance else None


NO_CANDIDATES_MESSAGE = 'No retired equipment is awaiting replacement.'


def _retired_records():
    qs = InventoryItem.objects.filter(status='retired')
    if any(f.name == 'retired_hidden' for f in InventoryItem._meta.fields):
        qs = qs.filter(retired_hidden=False)
    return qs


def awaiting_replacement(lab_id=None, asset_type=None):
    """Retired assets that may still be chosen as "Replacement For": retired
    (and not hidden), in that laboratory and of that equipment type, with NO
    saved replacement link (an AssetMovement 'replaced' -> related_asset,
    written by record_replacement_registration). Without both a lab and a
    type nothing qualifies — the choice is always lab + type specific."""
    from django.db.models import Exists, OuterRef
    if not (str(lab_id or '').isdigit() and asset_type):
        return InventoryItem.objects.none()
    linked = AssetMovement.objects.filter(asset=OuterRef('pk'), kind='replaced', related_asset__isnull=False)
    return (_retired_records().filter(lab_id=lab_id, asset_type=asset_type)
            .annotate(already_replaced=Exists(linked)).filter(already_replaced=False)
            .select_related('lab').order_by('asset_tag', 'name', 'pk'))


def recorded_replacement(item):
    """The asset recorded as this retired item's replacement, or None."""
    movement = (item.movements.filter(kind='replaced', related_asset__isnull=False)
                .select_related('related_asset').order_by('-moved_on', '-pk').first())
    return movement.related_asset if movement else None


def candidate_label(asset):
    return f'{asset.asset_tag or asset.name} · {asset.get_asset_type_display()} · {asset.lab.name}'


def already_replaced_message(old, replacement):
    by = f' by {replacement.asset_tag or replacement.name}' if replacement else ''
    return (f'{old.asset_tag or old.name} was already replaced{by} (another user saved it while this form was '
            'open). The list has been refreshed: choose another retired item or keep "Not replacing retired '
            'equipment". Your other entries were kept.')


class ReplacementRegistrationForm(InventoryItemForm):
    replacement_for = forms.ModelChoiceField(
        label='Replacement For (optional)', required=False,
        queryset=InventoryItem.objects.none(),
        empty_label='Not replacing retired equipment',
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Add Equipment shows no static help text under its fields: labels,
        # required markers, placeholders ("e.g. ...") and dropdown prompts
        # carry it. (Edit Equipment keeps the base form's help text.)
        for each in self.fields.values():
            each.help_text = ''
        field = self.fields['replacement_for']
        # Any retired record resolves, so a stale choice (replaced meanwhile,
        # other lab / type) gets a precise message from clean(), not a generic
        # "invalid choice"...
        field.queryset = _retired_records().select_related('lab').order_by('lab__name', 'asset_type', 'asset_tag', 'pk')
        field.label_from_instance = candidate_label
        # ...but only the items that still qualify for the chosen laboratory
        # and type are offered (the page refreshes them as those change).
        if self.is_bound:
            lab_id = self.data.get(self.add_prefix('lab'))
            asset_type = self.data.get(self.add_prefix('asset_type'))
        else:
            lab_id = self.initial.get('lab')
            asset_type = self.initial.get('asset_type')
        if hasattr(lab_id, 'pk'):
            lab_id = lab_id.pk
        self.replacement_candidates = list(awaiting_replacement(lab_id, asset_type))
        field.widget.choices = [('', field.empty_label)] + [(a.pk, candidate_label(a)) for a in self.replacement_candidates]
        self.no_replacement_candidates = bool(lab_id and asset_type) and not self.replacement_candidates

    def clean(self):
        data = super().clean()
        old = data.get('replacement_for')
        if old is None:
            return data
        if self.instance.pk:
            self.add_error('replacement_for', 'Replacement For can only be set when registering a new item.')
        if old.asset_type != data.get('asset_type'):
            self.add_error('replacement_for', 'Select retired equipment of the same equipment type.')
        lab = data.get('lab')
        if lab and old.lab_id != lab.pk:
            self.add_error('replacement_for', 'The retired equipment must belong to the selected laboratory.')
        if data.get('condition') not in ('good', 'fair'):
            self.add_error('replacement_for', 'Replacement equipment must be Good or Fair.')
        if old.movements.filter(kind='replaced', related_asset__isnull=False).exists():
            self.add_error('replacement_for', already_replaced_message(old, recorded_replacement(old)))
        previous_pc = last_known_pc(old)
        chosen_pc = data.get('assigned_pc')
        # It may be registered unassigned (the PC then stays restricted until
        # it is assigned), but never to a different workstation.
        if previous_pc and chosen_pc is not None and chosen_pc != previous_pc:
            self.add_error('assigned_pc', f'Assign the new equipment to the original workstation {previous_pc.pc_id}, '
                                          'or leave it unassigned for now.')
        return data


def record_replacement_registration(new_asset, retired_asset, actor):
    """Must be called inside the Add Equipment transaction; rejects stale/concurrent selection.

    Records the link in both assets' history only; neither record is changed
    and the retired one is never reactivated. Whether the workstation can be
    used again is decided by labs.pc_restrictions after the new asset is saved
    (assigned to the original PC, same type, serviceable, nothing else left).
    """
    if retired_asset is None:
        return
    old = InventoryItem.objects.select_for_update().get(pk=retired_asset.pk)
    new = InventoryItem.objects.select_for_update().get(pk=new_asset.pk)
    if old.status != 'retired':
        raise ValidationError('The original equipment is no longer retired.')
    if old.pk == new.pk or old.asset_type != new.asset_type or old.lab_id != new.lab_id:
        raise ValidationError('The replacement type and laboratory must match the retired equipment.')
    if new.status != 'in_service' or new.condition not in ('good', 'fair'):
        raise ValidationError('Only Good/Fair equipment that is In Service can be registered as a replacement.')
    if old.movements.filter(kind='replaced', related_asset__isnull=False).exists():
        # Checked again here with the retired row locked, so two registrations
        # submitted at the same moment can't both link it.
        raise ValidationError({'replacement_for': already_replaced_message(old, recorded_replacement(old))})
    if new.movements.filter(kind='replacement').exists():
        raise ValidationError('The new equipment already has a replacement relationship.')
    previous_pc = last_known_pc(old)
    if previous_pc is not None and new.assigned_pc_id is not None and previous_pc.pk != new.assigned_pc_id:
        raise ValidationError(f'Assign the replacement to the original workstation {previous_pc.pc_id} '
                              '(or leave it unassigned for now).')
    today = timezone.localdate()
    reason = f'Replacement linked during registration of {new.asset_tag or new.name}.'
    AssetMovement.objects.create(
        asset=old, kind='replaced', moved_on=today, from_lab=old.lab, from_pc=previous_pc,
        to_lab=old.lab, to_pc=None, related_asset=new, reason=reason,
        resulting_status='retired', resulting_condition=old.condition, actor=actor)
    AssetMovement.objects.create(
        asset=new, kind='replacement', moved_on=today, from_lab=new.lab, from_pc=None,
        to_lab=new.lab, to_pc=new.assigned_pc, related_asset=old, reason=reason,
        resulting_status=new.status, resulting_condition=new.condition, actor=actor)
