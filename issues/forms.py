from django import forms

from issues.models import Issue

RESOLVE_ELSEWHERE = 'To resolve this issue, use "Mark as resolved" and add resolution notes.'

# Phase 4: an issue on a PC states whether it blocks use of that PC. Only open
# blocking issues take the PC out of use (allocation, check-in, walk-in, ...).
BLOCKS_CHOICES = [('yes', 'Yes: nobody can use this PC until it is fixed'),
                  ('no', 'No: the PC can still be used')]
BLOCKS_REQUIRED = 'Choose whether this issue blocks use of the PC.'


def blocks_field(initial=None):
    return forms.TypedChoiceField(
        label='Blocks PC use?', choices=BLOCKS_CHOICES, coerce=lambda v: v == 'yes', empty_value=False,
        required=False, widget=forms.RadioSelect, initial=initial)


def blocks_chosen(form):
    """The radio was actually answered (empty would silently mean "No")."""
    return form.data.get(form.add_prefix('blocks_pc_use')) in ('yes', 'no')


def equipment_pc_error(pc, asset, require_pc=False):
    """Why this PC + affected-equipment pair can't be saved, or ''.

    When both are chosen, the equipment must be the one CURRENTLY linked to
    that workstation (so the report flags only that item, never another
    PC's). `require_pc`: the reporter may only pick equipment through its PC
    (instructor form)."""
    if asset is None:
        return ''
    if pc is None:
        if require_pc:
            return 'Choose the PC this equipment is linked to.'
        return ''
    if asset.assigned_pc_id != pc.pk:
        where = f'linked to {asset.assigned_pc.pc_id}' if asset.assigned_pc_id else 'not linked to any PC'
        return f'"{asset}" is {where}, not {pc.pc_id}. Choose equipment assigned to {pc.pc_id}.'
    return ''


NEEDS_TECHNICIAN = 'Assign a technician first (use "Assign to technician"), then set this status.'


class IssueUpdateForm(forms.ModelForm):
    """Staff "Update issue": status, type, priority and internal notes.

    Resolving goes through "Mark as resolved" (it requires resolution notes),
    so "Resolved" isn't offered here unless the issue is already resolved
    (then saving without changing it keeps it resolved). Assigned / In
    progress need a technician, set with "Assign to technician".
    """

    class Meta:
        model = Issue
        fields = ['status', 'issue_type', 'priority', 'notes', 'asset', 'blocks_pc_use']
        labels = {'notes': 'Internal notes (staff only)', 'asset': 'Equipment (optional)'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.stored_status = self.instance.status if self.instance.pk else None
        if 'blocks_pc_use' in self.fields:
            if self.instance.pc_id:
                self.fields['blocks_pc_use'] = blocks_field('yes' if self.instance.blocks_pc_use else 'no')
            else:
                del self.fields['blocks_pc_use']
        if 'asset' in self.fields:
            # Link the report to an inventory item of the same laboratory.
            from labs.models import InventoryItem
            asset = self.fields['asset']
            asset.required = False
            asset.empty_label = 'Not linked to an inventory item'
            from django.db.models import Q
            # active items of this lab, plus whatever it is already linked to
            asset.queryset = (InventoryItem.objects
                              .filter(Q(lab_id=self.instance.lab_id) & ~Q(status__in=InventoryItem.INACTIVE_STATUSES)
                                      | Q(pk=self.instance.asset_id))
                              .select_related('assigned_pc').order_by('name', 'asset_tag'))
            asset.label_from_instance = lambda i: f'{i}' + (f' · {i.assigned_pc.pc_id}' if i.assigned_pc else '')
        if self.stored_status != 'resolved':
            # Hidden from the menu only; a posted "resolved" still reaches
            # clean_status() and gets the clear message below.
            self.fields['status'].widget.choices = [c for c in Issue.STATUS if c[0] != 'resolved']

    def clean(self):
        data = super().clean()
        asset = data.get('asset')
        if 'asset' in self.fields and asset is not None and asset.pk != self.instance.asset_id:
            # Only a newly chosen item is checked (instance still holds the
            # stored link here); an older link is left as recorded.
            error = equipment_pc_error(self.instance.pc, asset)
            if error:
                self.add_error('asset', error)
        if 'blocks_pc_use' in self.fields and not blocks_chosen(self):
            # The radio is pre-filled on this form; an older page that doesn't
            # send it keeps the stored answer.
            data['blocks_pc_use'] = self.instance.blocks_pc_use
        return data

    def clean_status(self):
        status = self.cleaned_data['status']
        if status == self.stored_status:
            return status
        if status == 'resolved':
            raise forms.ValidationError(RESOLVE_ELSEWHERE)
        if status in ('assigned', 'in_progress') and not self.instance.assigned_technician_id:
            raise forms.ValidationError(NEEDS_TECHNICIAN)
        return status


ASSIGNEE_STATUSES = ('assigned', 'in_progress')


class AssigneeIssueUpdateForm(IssueUpdateForm):
    """The assigned instructor's "Update issue": status (Assigned / In progress
    only), type, priority. No internal notes; resolving uses "Mark as resolved"."""

    class Meta(IssueUpdateForm.Meta):
        fields = ['status', 'issue_type', 'priority']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['status'].widget.choices = [c for c in Issue.STATUS if c[0] in ASSIGNEE_STATUSES]

    def clean_status(self):
        status = self.cleaned_data['status']
        if status == 'resolved':
            raise forms.ValidationError(RESOLVE_ELSEWHERE)
        if status not in ASSIGNEE_STATUSES:
            raise forms.ValidationError('Choose Assigned or In progress.')
        return status
