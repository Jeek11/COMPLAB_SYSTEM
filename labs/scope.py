"""The ONE lab rule for a Lab In-Charge, shared by every module.

Admin works on all labs. A Lab In-Charge works only on their own lab
(User.assigned_lab); an In-Charge with no lab assigned yet sees nothing
(never every lab). Lists, detail pages, exports, POST actions, dropdowns and
badges all go through these helpers so they can't drift apart.
"""
from django import forms
from django.utils.html import format_html
from django.utils.safestring import mark_safe

# Matches no laboratory: what an In-Charge without an assigned lab is limited to.
NO_LAB_ASSIGNED = -1
NO_LAB_MESSAGE = 'No laboratory is assigned to your account. Contact the Admin.'


def incharge_lab_id(user):
    """The lab a Lab In-Charge is limited to (NO_LAB_ASSIGNED if they have
    none yet), or None for no limit (Admin and every other role)."""
    if getattr(user, 'role', None) == 'incharge':
        return getattr(user, 'assigned_lab_id', None) or NO_LAB_ASSIGNED
    return None


def scope_to_incharge_lab(queryset, user, lab_field):
    """Filter `queryset` to the user's lab via `lab_field` (e.g. 'lab_id',
    'pc__lab_id', 'equipment__lab_id', 'pk' for Lab itself). Enforced on the
    server for list pages, detail pages, exports and POST actions alike."""
    lab_id = incharge_lab_id(user)
    return queryset.filter(**{lab_field: lab_id}) if lab_id else queryset


def scope_maintenance(queryset, user):
    """Maintenance records of the user's lab: through the equipment, or the
    PC for a record with no equipment linked (Phase 4)."""
    lab_id = incharge_lab_id(user)
    return queryset.filter(maintenance_lab_q(lab_id)) if lab_id else queryset


def maintenance_lab_q(lab_id):
    from django.db.models import Q
    return Q(equipment__lab_id=lab_id) | Q(equipment__isnull=True, pc__lab_id=lab_id)


class LockedLabInput(forms.HiddenInput):
    """A Lab In-Charge's lab in a form: the hidden value the form posts plus
    the lab name as read-only text (keeps the same id, so page scripts that
    read the lab field's value keep working)."""

    def render(self, name, value, attrs=None, renderer=None):
        from labs.models import Lab
        hidden = super().render(name, value, attrs, renderer)
        lab = Lab.objects.filter(pk=value).first() if str(value or '').isdigit() else None
        text = lab.name if lab else 'No laboratory assigned'
        return mark_safe(hidden + format_html(
            '<div class="form-control locked-lab-field" aria-readonly="true">{}</div>', text))


def lock_lab_field(form, user, field='lab'):
    """For a Lab In-Charge: the form's lab is their own lab, preselected and
    read-only; a posted other-lab id is an invalid choice. No-op otherwise."""
    if getattr(user, 'role', None) != 'incharge' or field not in form.fields:
        return form
    lab_id = incharge_lab_id(user)
    lab_field = form.fields[field]
    lab_field.queryset = lab_field.queryset.filter(pk=lab_id)
    lab_field.required = True
    lab_field.widget = LockedLabInput()
    if not form.is_bound and user.assigned_lab_id:
        form.initial[field] = user.assigned_lab_id
    return form
