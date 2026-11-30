from django import forms
from django.db.models import Q
from django.contrib.auth import get_user_model
from labs.models import MaintenanceLog, Lab, InventoryItem, PC
from labs.operating_schedule import DAY_CHOICES as OPERATING_DAY_CHOICES
import ipaddress


class PCImportForm(forms.Form):
    file = forms.FileField(
        label='CSV or Excel file',
        help_text='Columns: Lab, PC ID, IP Address, Status (optional).'
    )

    def clean_file(self):
        f = self.cleaned_data['file']
        name = f.name.lower()
        if not (name.endswith('.csv') or name.endswith('.xlsx')):
            raise forms.ValidationError('Please upload a .csv or .xlsx file.')
        return f


class LabForm(forms.ModelForm):
    """Add/Edit Laboratory. Operating days are checkboxes (Monday→Sunday);
    a new laboratory starts with Monday–Friday checked.

    The template always posts a hidden `operating_days_submitted` marker
    next to the checkboxes. Unchecking every box posts no day at all, which
    looks exactly like a client that never sent the field (an older page,
    a script). The marker tells the two apart: without it the days are
    left as they are (an existing lab keeps its schedule; a new lab gets
    Monday–Friday) so a lab is never closed by accident."""
    operating_days = forms.MultipleChoiceField(
        choices=OPERATING_DAY_CHOICES, widget=forms.CheckboxSelectMultiple, required=False,
        label='Operating days',
    )
    operating_days_submitted = forms.CharField(required=False, widget=forms.HiddenInput)

    class Meta:
        model = Lab
        fields = ['name', 'location', 'operating_days', 'opening_time', 'closing_time']
        widgets = {
            'opening_time': forms.TimeInput(attrs={'type': 'time'}),
            'closing_time': forms.TimeInput(attrs={'type': 'time'}),
        }

    def __init__(self, *args, **kwargs):
        from labs.operating_schedule import DEFAULT_NEW_LAB_DAYS, parse_days
        super().__init__(*args, **kwargs)
        self.fields['operating_days_submitted'].initial = '1'
        if self.instance and self.instance.pk:
            self.initial['operating_days'] = parse_days(self.instance.operating_days)
        else:
            self.initial['operating_days'] = parse_days(DEFAULT_NEW_LAB_DAYS)

    def clean_operating_days(self):
        from labs.operating_schedule import DEFAULT_NEW_LAB_DAYS, normalize_days
        submitted = self.data.get(self.add_prefix('operating_days_submitted')) if self.is_bound else None
        days = self.cleaned_data.get('operating_days') or []
        if not submitted:
            # Field not sent at all: keep what the lab has (or the new-lab default).
            if days:
                return normalize_days(days)
            if self.instance and self.instance.pk:
                return normalize_days(self.instance.operating_days)
            return DEFAULT_NEW_LAB_DAYS
        if not days:
            raise forms.ValidationError('Select at least one operating day.')
        return normalize_days(days)


class PCForm(forms.ModelForm):
    """
    Same fields as the plain PC ModelForm, plus two guardrails:
    - IP Address is required (even though the model field itself stays
      optional for backward compatibility with older records) — remote
      Shutdown/Restart/Lock and the automatic online/offline checker all
      need it, so a PC without one can't actually be monitored/managed.
    - Loopback/reserved IPs (127.0.0.0/8, 0.0.0.0, etc) are rejected.
      Those always "ping back" the server itself, not the actual lab PC,
      so the status checker would report the PC as online forever
      regardless of whether it's really on — a confusing, hard-to-debug
      false positive.
    No Status field (Phase 4): the status is automatic (pings, the PC agent,
    sessions); the status is not manually editable.
    """
    class Meta:
        model = PC
        fields = ['lab', 'pc_id', 'ip_address']

    # Accessibility: wire each widget's aria-describedby to its helptext /
    # error message ids (see labs/pc_edit_form.html, which renders those
    # ids as "id_<field>_help" / "id_<field>_error"), and flag aria-invalid
    # on fields that failed validation, so the "Add PC" modal announces
    # errors properly to screen readers instead of relying on color alone.
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Model field stays optional (blank=True) so existing PCs added
        # before this rule took effect don't break — but every NEW/edited
        # PC going through this form must supply one, since remote
        # Shutdown/Restart/Lock and the automatic online/offline checker
        # all depend on it.
        self.fields['ip_address'].required = True
        help_ids = {'ip_address': 'id_ip_address_help'}
        for name, field in self.fields.items():
            described_by = []
            if name in help_ids:
                described_by.append(help_ids[name])
            if self.is_bound and self.errors.get(name):
                field.widget.attrs['aria-invalid'] = 'true'
                described_by.append(f'id_{name}_error')
            if described_by:
                field.widget.attrs['aria-describedby'] = ' '.join(described_by)

    def clean_ip_address(self):
        ip_address = self.cleaned_data.get('ip_address')
        if not ip_address:
            return ip_address
        try:
            addr = ipaddress.ip_address(ip_address)
        except ValueError:
            return ip_address  # let the model field's own validator handle malformed input
        if addr.is_loopback:
            raise forms.ValidationError(
                'This is a loopback address (127.x.x.x) — it always pings back the '
                'server itself, not the lab PC, so status checks would be meaningless. '
                'Enter the PC\'s real network IP address, or leave this field blank.'
            )
        # The pc-agent-* endpoints (labs/views.py) resolve "which PC is this?"
        # with PC.objects.filter(ip_address=...).first() — if two PC records
        # share one IP, that lookup always returns the SAME one (whichever
        # sorts first), so every other PC on that IP silently gets treated
        # as that one PC (e.g. the lock screen keeps showing "PC 01").
        # Block that at the source instead of letting it happen silently.
        dupe = PC.objects.filter(ip_address=ip_address)
        if self.instance and self.instance.pk:
            dupe = dupe.exclude(pk=self.instance.pk)
        existing = dupe.select_related('lab').first()
        if existing:
            raise forms.ValidationError(
                f'This IP address is already assigned to "{existing.pc_id}" ({existing.lab.name}). '
                f'Each PC needs its own unique IP address — the system identifies which PC is talking '
                f'to it by IP, so two PCs sharing one IP will make the agent show the wrong PC ID.'
            )
        return ip_address


TECHNICIAN_ERROR = "Choose an Admin or the In-Charge of this item's lab."


def maintenance_technicians():
    """Active Admins + active In-Charges who have a lab (any lab here; the
    item's lab is enforced in MaintenanceScheduleForm.clean())."""
    from django.db.models import Q
    return (get_user_model().objects.filter(is_active=True)
            .filter(Q(role='admin') | Q(role='incharge', assigned_lab__isnull=False))
            .select_related('assigned_lab').order_by('role', 'first_name', 'last_name', 'email'))


def technician_label(user):
    if user.role == 'incharge' and user.assigned_lab_id:
        return f'{user.display_name} (Lab In-Charge \u00b7 {user.assigned_lab.name})'
    return f'{user.display_name} ({user.get_role_display()})'


class LabTaggedSelect(forms.Select):
    """Options carry data-lab: an item's lab, or an In-Charge's lab, so the
    schedule form can show only the chosen item's lab staff (server re-checks)."""

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        obj = getattr(value, 'instance', None)
        if obj is not None:
            lab_id = getattr(obj, 'lab_id', None) or getattr(obj, 'assigned_lab_id', None)
            option['attrs']['data-lab'] = str(lab_id or '')
            if hasattr(obj, 'role'):
                option['attrs']['data-role'] = obj.role
            if hasattr(obj, 'assigned_pc_id'):
                # equipment: the workstation it is linked to (issue forms
                # narrow the list to the chosen PC; the server re-checks)
                option['attrs']['data-pc'] = str(obj.assigned_pc_id or '')
        return option


# Condition vs Status: a Damaged item can't be In service (start maintenance,
# or mark it for disposal). Every other pair is allowed: an item that is
# Under maintenance, Missing, For disposal, Retired or Disposed keeps the
# condition it was last seen in.
BAD_CONDITIONS = ('damaged',)


def inventory_state_error(condition, status):
    """Why this condition + status pair is not allowed, or '' if it is."""
    if status == 'in_service' and condition in BAD_CONDITIONS:
        return ("A Damaged item can't be In service. Record the repair in Maintenance Logs (it sets the "
                "condition when it is done), or change the condition first if it was recorded by mistake.")
    return ''


def _tidy(text):
    """Trim and collapse inner whitespace ("  Monitor   arm " -> "Monitor arm")."""
    return ' '.join((text or '').split())


def timezone_today():
    from django.utils import timezone
    return timezone.localdate()


class MaintenanceScheduleForm(forms.ModelForm):
    start_now = forms.BooleanField(
        label='Start now (the item goes Under maintenance today)', required=False)

    class Meta:
        model = MaintenanceLog
        fields = ['equipment', 'problem', 'maintenance_date', 'assigned_technician', 'notes', 'issue']
        labels = {'maintenance_date': 'Planned date', 'problem': 'Problem', 'notes': 'Notes'}
        widgets = {
            'maintenance_date': forms.DateInput(attrs={'type': 'date'}),
            'problem': forms.Textarea(attrs={'rows': 2}),
            'notes': forms.Textarea(attrs={'rows': 2}),
            'issue': forms.HiddenInput(),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        from issues.models import Issue
        from labs.scope import scope_to_incharge_lab
        self.fields['problem'].required = True
        self.fields['issue'].required = False
        self.fields['issue'].queryset = Issue.objects.active()
        # Who may be assigned: ACTIVE Admins and the In-Charge(s) of the
        # item's lab (checked in clean(), since the item is chosen on the same
        # form). Never deactivated accounts, instructors or students.
        tech = self.fields['assigned_technician']
        tech.queryset = maintenance_technicians()
        tech.required = False
        tech.widget = LabTaggedSelect(choices=tech.choices)
        tech.label_from_instance = technician_label
        equipment = self.fields['equipment']
        # Active equipment only (not Retired / Disposed); a Lab In-Charge sees their own lab.
        equipment.queryset = equipment.queryset.select_related('lab').exclude(
            status__in=InventoryItem.INACTIVE_STATUSES).order_by('lab__name', 'name')
        if user is not None:
            equipment.queryset = scope_to_incharge_lab(equipment.queryset, user, 'lab_id')
        equipment.widget = LabTaggedSelect(choices=equipment.choices, attrs={
            # Convenience only (the server re-checks in clean()): after picking an
            # item, hide In-Charges of other labs in the technician list.
            'onchange': (
                "var lab=(this.options[this.selectedIndex]||{}).dataset.lab||'';"
                "var t=this.form.elements['assigned_technician'];if(!t)return;"
                "Array.prototype.forEach.call(t.options,function(o){"
                "var hide=o.dataset.role==='incharge'&&lab!==''&&o.dataset.lab!==lab;"
                "o.hidden=hide;o.disabled=hide;if(hide&&o.selected){t.value='';}});"
            ),
        })

    def clean(self):
        data = super().clean()
        tech, item, issue = data.get('assigned_technician'), data.get('equipment'), data.get('issue')
        if tech and item and tech.role == 'incharge' and tech.assigned_lab_id != item.lab_id:
            self.add_error('assigned_technician', TECHNICIAN_ERROR)
        if issue and item:
            if issue.lab_id != item.lab_id or (issue.asset_id and issue.asset_id != item.pk):
                self.add_error('equipment', 'This is not the equipment of the linked report.')
        if item and data.get('start_now') and item.status in ('missing', 'for_disposal'):
            self.add_error('start_now', f'{item.get_status_display()} equipment can\'t go into maintenance.')
        return data


ASSET_TAG_REQUIRED = 'Enter the asset / property tag. Every individually tracked item needs its own tag.'


class InventoryItemForm(forms.ModelForm):
    """Add / Edit equipment, grouped Identification - Assignment - Condition.
    Workstations and custodians are shown for the chosen laboratory only
    (convenience); clean() re-checks everything on the server."""

    class Meta:
        model = InventoryItem
        # `category` is intentionally not editable: Add fills it from the
        # Equipment Type and Edit keeps the stored value (see clean()).
        fields = ['asset_type', 'asset_tag', 'name', 'brand', 'model_name', 'serial_number',
                  'lab', 'assigned_pc', 'custodian',
                  'condition', 'quantity', 'date_received', 'notes']
        labels = {
            'asset_type': 'Equipment Type', 'asset_tag': 'Asset tag', 'name': 'Equipment Name', 'model_name': 'Model',
            'serial_number': 'Serial number', 'lab': 'Laboratory', 'assigned_pc': 'Workstation (PC)',
            'custodian': 'Custodian', 'date_received': 'Date received',
        }
        widgets = {
            'date_received': forms.DateInput(attrs={'type': 'date'}),
            'notes': forms.Textarea(attrs={'rows': 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from labs.asset_types import ASSET_TYPE_CHOICES
        self.fields['asset_type'].required = True
        self.fields['asset_type'].choices = [('', 'Select type')] + ASSET_TYPE_CHOICES
        # Type-dependent requiredness is enforced in clean(), not by a static
        # HTML required flag: blank tags are valid on Other / bulk items.
        self.fields['asset_tag'].required = False
        self.fields['asset_tag'].help_text = (
            'School-assigned ID used to track this item in inventory.'
        )
        self.fields['serial_number'].required = False
        self.fields['serial_number'].help_text = (
            'Manufacturer’s ID, usually printed on the device. Enter it if available.'
        )
        self.fields['quantity'].help_text = (
            'For individually tracked types, quantity is always 1. '
            'For Other / bulk item, enter the total number of units.'
        )
        self.fields['condition'].choices = [('', 'Select condition')] + InventoryItem.CONDITION
        today = timezone_today().isoformat()
        for name in ('date_received',):
            self.fields[name].widget.attrs['max'] = today   # the date picker can't pick tomorrow

        pc = self.fields['assigned_pc']
        pc.required = False
        pc.queryset = PC.objects.select_related('lab').order_by('lab__name', 'pc_id')
        pc.widget = LabTaggedSelect(choices=pc.choices)
        pc.empty_label = 'Not assigned to a workstation'
        pc.label_from_instance = lambda p: f'{p.pc_id} ({p.lab.name})'

        custodian = self.fields['custodian']
        custodian.required = False
        custodian.queryset = maintenance_technicians()
        custodian.widget = LabTaggedSelect(choices=custodian.choices)
        custodian.empty_label = 'No custodian'
        custodian.label_from_instance = technician_label

        if not self.instance.pk and not self.is_bound:
            # An only-lab convenience may preselect the laboratory, but NEVER
            # silently assign a custodian. The user must choose one explicitly.
            lab_id = self.initial.get('lab')
            if not lab_id and Lab.objects.count() == 1:
                lab_id = Lab.objects.values_list('pk', flat=True).first()
            if lab_id:
                self.initial.setdefault('lab', lab_id)

        # Examples are hints only and are NOT saved as entered data.
        examples = {
            'name': 'e.g. Dell 24-inch Monitor',
            'asset_tag': 'e.g. MON-002',
            'serial_number': 'e.g. CN-0ABC123',
            'brand': 'e.g. Dell',
            'model_name': 'e.g. P2422H',
            'quantity': 'e.g. 10 for bulk items',
            'notes': 'e.g. Donated equipment; stored in Lab 01',
        }
        for field_name, placeholder in examples.items():
            self.fields[field_name].widget.attrs['placeholder'] = placeholder
        self.fields['asset_type'].help_text = 'Example: select Monitor for a computer display.'
        self.fields['name'].help_text = 'Example: Dell 24-inch Monitor (specific item name).'
        self.fields['lab'].help_text = 'Example: Lab 01 (where the item is located).'
        self.fields['assigned_pc'].help_text = 'Example: PC 02 (Lab 01); leave blank if shared or unassigned.'
        self.fields['custodian'].help_text = 'Optional. Default: No custodian. Choose an Admin or Lab In-Charge yourself.'
        self.fields['condition'].help_text = 'Example: Good = working; Fair = needs attention; Damaged = defective.'
        self.fields['date_received'].help_text = 'Example: 2026-11-17; leave blank if unknown.'
        self.fields['notes'].help_text = 'Example: Replaced old monitor in PC 02; optional.'

    def clean_name(self):
        return _tidy(self.cleaned_data.get('name'))

    def clean_brand(self):
        return _tidy(self.cleaned_data.get('brand'))

    def clean_model_name(self):
        return _tidy(self.cleaned_data.get('model_name'))

    def clean_serial_number(self):
        return _tidy(self.cleaned_data.get('serial_number'))

    def clean_asset_tag(self):
        tag = _tidy(self.cleaned_data.get('asset_tag'))
        if not tag:
            return None
        twin = (InventoryItem.objects.filter(asset_tag__iexact=tag).exclude(pk=self.instance.pk)
                .select_related('lab').first())
        if twin:
            raise forms.ValidationError(f'Asset tag {tag} is already used by "{twin.name}" ({twin.lab.name}).')
        return tag

    def clean_quantity(self):
        quantity = self.cleaned_data.get('quantity')
        if quantity is not None and quantity < 1:
            raise forms.ValidationError(
                'Quantity must be at least 1. To take an item out of use, set its status to Retired instead.')
        return quantity

    def _no_future(self, name, label):
        value = self.cleaned_data.get(name)
        if value and value > timezone_today():
            raise forms.ValidationError(f"{label} can't be in the future.")
        return value

    def clean_date_received(self):
        return self._no_future('date_received', 'Date received')

    def clean(self):
        from labs.asset_types import ASSET_TYPE_CHOICES, is_tracked
        data = super().clean()
        asset_type, lab = data.get('asset_type'), data.get('lab')
        pc, custodian, quantity = data.get('assigned_pc'), data.get('custodian'), data.get('quantity')
        tracked = is_tracked(asset_type)

        # The descriptive category (still required by the database) is not
        # shown in the form. A new record takes it from the Equipment Type;
        # an existing record keeps its stored value. It never affects
        # tracking rules.
        if asset_type and not (self.instance.category or '').strip():
            self.instance.category = dict(ASSET_TYPE_CHOICES).get(asset_type, '')[:100]
        data['category'] = self.instance.category

        if tracked:
            if not data.get('asset_tag') and 'asset_tag' not in self.errors:
                self.add_error('asset_tag', ASSET_TAG_REQUIRED)

            # Check the persisted value, not merely a browser-submitted 1.
            # A bulk group of 5 must never silently turn into one tracked item.
            previous_type = self.instance.asset_type if self.instance.pk else None
            previous_quantity = self.instance.quantity if self.instance.pk else None
            if (previous_type == 'other' and previous_quantity is not None
                    and previous_quantity > 1):
                type_label = dict(ASSET_TYPE_CHOICES).get(asset_type, 'equipment').lower()
                self.add_error(
                    'asset_type',
                    f'This record contains {previous_quantity} units. Each {type_label} '
                    'needs its own inventory record and unique asset tag.'
                )
            if quantity is not None and quantity != 1 and 'quantity' not in self.errors:
                self.add_error('quantity',
                               'Individually tracked equipment must have quantity 1. '
                               'Register each physical unit separately with a unique asset tag.')
        # For Other / bulk items, quantity is a positive integer, and both
        # identifiers may be empty; nonblank tags remain unique via clean_asset_tag.
        if pc is not None:
            if lab is not None and pc.lab_id != lab.pk:
                self.add_error('assigned_pc', f'{pc.pc_id} is in {pc.lab.name}, not in the selected laboratory.')
            elif tracked:
                clash = self._assignment_clash(pc, asset_type)
                if clash:
                    self.add_error('assigned_pc', clash)
        if custodian is not None and lab is not None and custodian.role == 'incharge' \
                and custodian.assigned_lab_id != lab.pk:
            self.add_error('custodian', "Choose an Admin or the In-Charge of this item's laboratory.")
        return data

    def _assignment_clash(self, pc, asset_type):
        """One active item of each tracked type per workstation."""
        other = (InventoryItem.objects.filter(assigned_pc=pc, asset_type=asset_type)
                 .exclude(status__in=InventoryItem.INACTIVE_STATUSES).exclude(pk=self.instance.pk).first())
        if other:
            label = other.get_asset_type_display().lower()
            return (f'{pc.pc_id} already has a {label}: "{other}". Move or retire that one first '
                    f'(a workstation can have several accessories, but one of each type).')
        return ''

    def same_name_in_lab(self):
        """Another item with this name (any letter case) in the same lab, or None.
        Only a warning: a healthy batch and a damaged batch of the same bulk item may be separate rows."""
        name, lab = self.cleaned_data.get('name'), self.cleaned_data.get('lab')
        if not name or not lab:
            return None
        return InventoryItem.objects.filter(lab=lab, name__iexact=name).exclude(pk=self.instance.pk).first()

    def save(self, commit=True):
        from django.db import transaction
        item = super().save(commit=False)
        # A Damaged item can't stay In service: it goes Under maintenance.
        # Never set back to In service automatically (that is a deliberate
        # step: maintenance completion / status update).
        if item.condition in BAD_CONDITIONS and item.status == 'in_service':
            item.status = 'under_maintenance'
        if not commit:
            return item
        with transaction.atomic():
            if item.assigned_pc_id and item.is_tracked:
                # Two saves at the same moment can't both give a PC "the" monitor:
                # lock the PC row, then check again.
                pc = PC.objects.select_for_update().get(pk=item.assigned_pc_id)
                clash = self._assignment_clash(pc, item.asset_type)
                if clash:
                    raise forms.ValidationError(clash)
            item.save()
            self._save_m2m()
        return item


class ReservationPCLoginForm(forms.Form):
    """
    Shown on a locked lab computer. The person enters the Student/Instructor
    ID and reservation code that the Admin or Lab In-Charge gave them when
    the reservation was approved. This never signs anyone into the web
    system — labs.views.ReservationPCLoginView matches it against the
    official schedule to decide whether to unlock the machine they're
    sitting at.
    """
    id_number = forms.CharField(label='Student ID / Instructor ID', max_length=50)
    reservation_code = forms.CharField(label='Reservation code', max_length=12)

# ---------------------------------------------------------------------------
# Phase 2: inspection, transfer, replacement (the rules themselves live in
# labs.asset_workflows and are checked again there, under row locks)
# ---------------------------------------------------------------------------
class InspectionForm(forms.Form):
    inspected_on = forms.DateField(label='Inspection date', widget=forms.DateInput(attrs={'type': 'date'}))
    located = forms.ChoiceField(label='Physically located?', widget=forms.RadioSelect,
                                choices=[('yes', 'Yes, found it'), ('no', 'No, not found')])
    observed_condition = forms.ChoiceField(label='Observed condition', required=False,
                                           choices=[('', 'Select condition')] + InventoryItem.CONDITION)
    findings = forms.CharField(label='Findings / discrepancies', required=False,
                               widget=forms.Textarea(attrs={'rows': 3}),
                               help_text='Required when the item was not found: where you looked.')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        today = timezone_today()
        self.fields['inspected_on'].initial = today
        self.fields['inspected_on'].widget.attrs['max'] = today.isoformat()

    def clean(self):
        data = super().clean()
        if data.get('inspected_on') and data['inspected_on'] > timezone_today():
            self.add_error('inspected_on', "The inspection date can't be in the future.")
        if data.get('located') == 'yes' and not data.get('observed_condition'):
            self.add_error('observed_condition', 'Choose the condition you observed.')
        if data.get('located') == 'no' and not (data.get('findings') or '').strip():
            self.add_error('findings', 'Describe where you looked and what is missing.')
        return data


class TransferForm(forms.Form):
    to_lab = forms.ModelChoiceField(label='New laboratory', queryset=Lab.objects.order_by('name'))
    to_pc = forms.ModelChoiceField(label='New workstation (PC)', required=False,
                                   queryset=PC.objects.select_related('lab').order_by('lab__name', 'pc_id'))
    moved_on = forms.DateField(label='Transfer date', widget=forms.DateInput(attrs={'type': 'date'}))
    reason = forms.CharField(label='Reason', widget=forms.Textarea(attrs={'rows': 2}))

    def __init__(self, *args, user=None, asset=None, **kwargs):
        super().__init__(*args, **kwargs)
        from labs.scope import lock_lab_field
        today = timezone_today()
        self.fields['moved_on'].initial = today
        self.fields['moved_on'].widget.attrs['max'] = today.isoformat()
        pc = self.fields['to_pc']
        pc.widget = LabTaggedSelect(choices=pc.choices)
        pc.empty_label = 'Not assigned to a workstation'
        pc.label_from_instance = lambda p: f'{p.pc_id} ({p.lab.name})'
        if asset is not None and not self.is_bound:
            self.initial.setdefault('to_lab', asset.lab_id)
        lock_lab_field(self, user, field='to_lab')

    def clean(self):
        data = super().clean()
        lab, pc = data.get('to_lab'), data.get('to_pc')
        if lab and pc and pc.lab_id != lab.pk:
            self.add_error('to_pc', f'{pc.pc_id} is in {pc.lab.name}, not in {lab.name}.')
        if data.get('moved_on') and data['moved_on'] > timezone_today():
            self.add_error('moved_on', "The transfer date can't be in the future.")
        return data


class MaintenanceCompletionForm(forms.Form):
    """Completing maintenance needs an outcome; only Fixed (with the condition
    after the repair) returns the item to service."""
    completed_on = forms.DateField(label='Completion date', widget=forms.DateInput(attrs={'type': 'date'}))
    outcome = forms.ChoiceField(label='Outcome', choices=MaintenanceLog.OUTCOME, widget=forms.RadioSelect)
    work_performed = forms.CharField(label='Work performed', widget=forms.Textarea(attrs={'rows': 3}))
    resulting_condition = forms.ChoiceField(
        label='Condition after repair', required=False,
        choices=[('', 'Select condition'), ('good', 'Good'), ('fair', 'Fair')],
        help_text='Needed when the outcome is Fixed.')
    resolve_issue = forms.BooleanField(label='Also mark the linked report as Resolved', required=False)

    def __init__(self, *args, log=None, **kwargs):
        super().__init__(*args, **kwargs)
        today = timezone_today()
        self.fields['completed_on'].initial = today
        self.fields['completed_on'].widget.attrs['max'] = today.isoformat()
        if log is None or log.issue_id is None or log.issue.status == 'resolved':
            del self.fields['resolve_issue']
        self.has_item = bool(log is None or log.equipment_id)
        if not self.has_item:
            # Recorded against the whole workstation (no equipment linked): no item
            # to retire or dispose of, and no item condition to set.
            self.fields['outcome'].choices = [c for c in MaintenanceLog.OUTCOME if c[0] in ('fixed', 'not_fixed')]
            del self.fields['resulting_condition']
        # The PC this maintenance keeps out of use. Its restriction is released
        # automatically on completion when nothing else blocks it (there is no
        # separate "return to service" step): labs.pc_restrictions.
        self.restricted_pc = None
        if log is not None:
            from labs.models import PC
            self.restricted_pc = PC.objects.filter(condition='maintenance', condition_maintenance=log).first()

    def clean(self):
        data = super().clean()
        if data.get('outcome') == 'fixed' and self.has_item and not data.get('resulting_condition'):
            self.add_error('resulting_condition', 'Choose the condition after the repair (Good or Fair).')
        if data.get('completed_on') and data['completed_on'] > timezone_today():
            self.add_error('completed_on', "The completion date can't be in the future.")
        return data
