"""Conditional steps for inventory registration; no database writes before final Save."""
from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone
from labs.forms import maintenance_technicians, technician_label, LabTaggedSelect
from issues.models import Issue


class RegistrationMaintenanceForm(forms.Form):
    maintenance_date = forms.DateField(label='Planned Date', widget=forms.DateInput(attrs={'type':'date'}))
    maintenance_problem = forms.CharField(label='Problem', widget=forms.Textarea(attrs={'rows': 2}))
    maintenance_technician = forms.ModelChoiceField(label='Assigned Technician', required=False,
        queryset=get_user_model().objects.none())
    maintenance_notes = forms.CharField(label='Notes', required=False, widget=forms.Textarea(attrs={'rows': 2}))
    maintenance_start_now = forms.BooleanField(label='Start Now', required=False)

    def __init__(self, *args, lab=None, **kwargs):
        super().__init__(*args, **kwargs)
        technicians = maintenance_technicians()
        if lab:
            technicians = technicians.filter(Q(role='admin') | Q(role='incharge', assigned_lab=lab))
        self.fields['maintenance_technician'].queryset = technicians
        self.fields['maintenance_technician'].label_from_instance = technician_label
        self.fields['maintenance_technician'].widget = LabTaggedSelect(choices=self.fields['maintenance_technician'].choices)

    def clean_maintenance_date(self):
        date = self.cleaned_data['maintenance_date']
        if date < timezone.localdate():
            raise forms.ValidationError('Choose today or a future planned date.')
        return date

    def clean(self):
        data = super().clean()
        if data.get('maintenance_start_now') and data.get('maintenance_date') != timezone.localdate():
            self.add_error('maintenance_date', 'When starting now, choose today as the planned date.')
        return data


class RegistrationIssueForm(forms.Form):
    issue_title = forms.CharField(label='Title', max_length=200)
    issue_description = forms.CharField(label='Description', widget=forms.Textarea(attrs={'rows': 3}))
    issue_type = forms.ChoiceField(label='Type', choices=Issue.TYPE)
    issue_priority = forms.ChoiceField(label='Priority', choices=Issue.PRIORITY)
    # Resolved is refused by clean_issue_status() with its own message (repair verification first).
    issue_status = forms.ChoiceField(label='Status', choices=Issue.STATUS, initial='open')
    issue_assigned_to = forms.ModelChoiceField(label='Assigned To', queryset=get_user_model().objects.none())

    def __init__(self, *args, lab=None, **kwargs):
        super().__init__(*args, **kwargs)
        queryset = get_user_model().objects.filter(is_active=True).filter(
            Q(role='instructor') | Q(role='incharge', assigned_lab=lab) if lab else Q(role='instructor') | Q(role='incharge')
        ).order_by('role', 'first_name', 'last_name', 'email')
        self.fields['issue_assigned_to'].queryset = queryset
        self.fields['issue_assigned_to'].label_from_instance = technician_label
        self.fields['issue_assigned_to'].widget = LabTaggedSelect(choices=self.fields['issue_assigned_to'].choices)
        self.lab = lab

    def clean_issue_status(self):
        status = self.cleaned_data['issue_status']
        if status == 'resolved':
            raise forms.ValidationError('Resolve the report through the verified Issue Resolution workflow after registration.')
        return status

    def clean_issue_assigned_to(self):
        user = self.cleaned_data['issue_assigned_to']
        from issues.instructor_report_form import can_handle
        if not self.lab or not can_handle(user, self.lab):
            raise forms.ValidationError('Choose this laboratory’s In-Charge or an Instructor.')
        return user
