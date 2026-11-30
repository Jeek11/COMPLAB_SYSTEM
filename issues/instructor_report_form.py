"""Simple, validated issue-report form for instructors (incl. Type and Priority)."""
from django import forms
from .models import Issue


class LabPCSelect(forms.Select):
    """PC dropdown whose options carry data-lab so the page can filter by lab."""

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        instance = getattr(value, "instance", None)
        if instance is not None:
            option["attrs"]["data-lab"] = str(instance.lab_id)
        return option


class AssigneeSelect(forms.Select):
    """Assignee dropdown whose options carry data-role and data-lab (the In-Charge's lab)."""

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        instance = getattr(value, "instance", None)
        if instance is not None:
            option["attrs"]["data-role"] = instance.role
            option["attrs"]["data-lab"] = str(instance.assigned_lab_id or "")
        return option


def can_handle(technician, lab):
    """Kept for existing imports: see issues.assignment.is_eligible_assignee
    (the lab's active In-Charge, or any active Instructor)."""
    from .assignment import is_eligible_assignee
    return is_eligible_assignee(technician, lab)


def style_issue_form(form, user=None):
    """Shared UI tweaks for the Report-an-issue form (instructor and staff).
    `user` (the viewer) is only used to mark their own name "(you)"."""
    lab_field = form.fields.get("lab")
    pc_field = form.fields.get("pc")
    if lab_field is not None:
        lab_field.empty_label = "Select a laboratory"
    if pc_field is not None:
        pc_field.empty_label = "No specific PC"
        pc_field.queryset = pc_field.queryset.select_related("lab").order_by("lab__name", "pc_id")
        widget = LabPCSelect(attrs=dict(pc_field.widget.attrs))
        widget.choices = pc_field.choices
        pc_field.widget = widget
    status_field = form.fields.get("status")
    if status_field is not None:
        status_field.required = False  # an old cached page must not block staff
    tech_field = form.fields.get("assigned_technician")
    if tech_field is not None:
        from .assignment import assignee_label, candidate_assignees
        # Lab In-Charges (the page shows only the chosen lab's) + Instructors;
        # never Admins. IssueCreateView re-checks with is_eligible_assignee().
        tech_field.queryset = candidate_assignees()
        tech_field.label = "Assigned to"
        tech_field.required = True  # the reporter must choose who handles it (no auto-assign)
        tech_field.empty_label = "Select who will handle this"
        tech_field.label_from_instance = lambda u: assignee_label(u, user)
        widget = AssigneeSelect(attrs=dict(tech_field.widget.attrs))
        widget.choices = tech_field.choices
        tech_field.widget = widget
    return form


EQUIPMENT_REQUIRED = "Select the affected equipment on this PC."
NO_EQUIPMENT_ON_PC = ("No equipment is registered to this PC yet. Leave PC empty to send a general report, "
                      "or ask your Lab In-Charge to register it.")


def equipment_label(item):
    """'Keyboard (DTC-KB-0101)', or the name alone when there is no tag."""
    return f"{item.name} ({item.asset_tag})" if item.asset_tag else item.name


class AffectedEquipmentSelect(forms.Select):
    """Options carry data-lab / data-pc, so the page can list only the chosen
    PC's equipment (the server re-checks the choice)."""

    def __init__(self, *args, item_places=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.item_places = item_places or {}

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        place = self.item_places.get(str(value))
        if place:
            option["attrs"]["data-lab"], option["attrs"]["data-pc"] = str(place[0]), str(place[1])
        return option


class InstructorIssueReportForm(forms.ModelForm):
    """An instructor reports a problem; Admin / the lab's In-Charge confirm or
    reject it (it is saved as Pending confirmation and changes nothing until
    then).

      Laboratory          required
      PC                  optional; only PCs of the chosen laboratory
      Affected equipment  required once a PC is chosen: ACTIVE equipment
                          allocated to THAT PC (and lab) only. On confirm the
                          item becomes Has issue; the reviewer decides
                          "Block this PC?".
    No PC = a general laboratory report (software, network, other): it never
    changes Inventory, equipment status or PC Power Status. Fields an older
    page may still send (report kind, typed equipment name / category,
    "Is the PC still usable?") are ignored. Submitting never creates or edits
    Inventory. No assignee here (IssueCreateView also forces
    assigned_technician = None for instructors, whatever is posted).
    """

    asset = forms.ChoiceField(label="Affected equipment", required=False)

    class Meta:
        model = Issue
        fields = ["lab", "pc", "title", "description", "issue_type", "priority"]
        widgets = {
            "title": forms.TextInput(attrs={
                "placeholder": "e.g. PC 01 won't turn on",
                "maxlength": "200",
            }),
            "description": forms.Textarea(attrs={
                "rows": 4,
                "placeholder": "What happened and when did you notice it?",
                "style": "min-height:110px;resize:vertical",
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["title"].required = True
        self.fields["description"].required = True
        self.fields["title"].widget.attrs["required"] = "required"
        self.fields["description"].widget.attrs["required"] = "required"
        self.fields["issue_type"].label = "Type"
        self.fields["priority"].label = "Priority"
        # An old cached page that does not send them must not block a report.
        self.fields["issue_type"].required = False
        self.fields["priority"].required = False
        self.fields["pc"].required = False
        from labs.models import InventoryItem
        items = list(InventoryItem.objects.exclude(status__in=InventoryItem.INACTIVE_STATUSES)
                     .filter(assigned_pc__isnull=False).order_by("name", "asset_tag", "pk"))
        asset = self.fields["asset"]
        asset.choices = [("", "Select equipment")] + [(str(i.pk), equipment_label(i)) for i in items]
        asset.widget = AffectedEquipmentSelect(
            choices=asset.choices, attrs={"class": "form-control"},
            item_places={str(i.pk): (i.lab_id, i.assigned_pc_id) for i in items})

    def clean_issue_type(self):
        return self.cleaned_data.get("issue_type") or "other"

    def clean_priority(self):
        return self.cleaned_data.get("priority") or "medium"

    def clean_title(self):
        title = self.cleaned_data["title"].strip()
        if not title:
            raise forms.ValidationError("Enter what is broken or needs attention.")
        return title

    def clean_description(self):
        description = self.cleaned_data["description"].strip()
        if not description:
            raise forms.ValidationError("Describe the problem before submitting.")
        return description

    def clean(self):
        data = super().clean()
        lab = data.get("lab")
        pc = data.get("pc")
        choice = (data.get("asset") or "").strip()
        self._item = None
        if pc is None:
            return data                                # general laboratory report
        if lab is not None and pc.lab_id != lab.pk:
            self.add_error("pc", "Select a PC registered in this laboratory.")
            return data
        from labs.models import InventoryItem
        active = InventoryItem.objects.exclude(status__in=InventoryItem.INACTIVE_STATUSES)
        if not choice:
            has_equipment = active.filter(assigned_pc=pc).exists()
            self.add_error("asset", EQUIPMENT_REQUIRED if has_equipment else NO_EQUIPMENT_ON_PC)
            return data
        item = active.select_related("assigned_pc").filter(pk=int(choice)).first() if choice.isdigit() else None
        if item is None:
            self.add_error("asset", "Select equipment that is registered and in service.")
            return data
        if lab is not None and item.lab_id != lab.pk:
            self.add_error("asset", "That equipment is in another laboratory.")
            return data
        from .forms import equipment_pc_error
        error = equipment_pc_error(pc, item, require_pc=True)
        if error:
            self.add_error("asset", error)
            return data
        self._item = item
        return data

    def _post_clean(self):
        super()._post_clean()
        item = getattr(self, "_item", None)
        # PC + equipment = an equipment issue; laboratory only = a general report.
        self.instance.issue_kind = "equipment" if item is not None else "general"
        self.instance.asset = item
        self.instance.reported_equipment_name = self.instance.reported_equipment_category = ""
        self.instance.pc_usable_hint = ""
        self.instance.blocks_pc_use = False           # the reviewer decides on Confirm
