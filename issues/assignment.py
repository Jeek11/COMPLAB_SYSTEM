"""Who can be assigned to handle an issue (one rule for every assignment path).

Eligible: active Lab In-Charge(s) of the ISSUE'S lab, and active Instructors.
Not: Admins, In-Charges of other labs, inactive accounts, students.
Used by issue_assign, the staff "Log issue" form and the staff detail modal.
"""
from django.contrib.auth import get_user_model
from django.db.models import Case, IntegerField, Q, Value, When


def eligible_assignees(lab):
    """Queryset of users who may handle an issue in `lab` (In-Charge first)."""
    User = get_user_model()
    if lab is None:
        return User.objects.none()
    lab_id = getattr(lab, 'pk', lab)
    return (User.objects.filter(is_active=True)
            .filter(Q(role='incharge', assigned_lab_id=lab_id) | Q(role='instructor'))
            .select_related('assigned_lab')
            .annotate(_incharge_first=Case(When(role='incharge', then=Value(0)), default=Value(1),
                                           output_field=IntegerField()))
            .order_by('_incharge_first', 'first_name', 'last_name', 'email'))


def candidate_assignees():
    """Everyone who could be eligible for SOME lab (the staff "Log issue" form,
    before a lab is chosen): active In-Charges of any lab + active Instructors.
    The page shows only the chosen lab's In-Charge; the server re-checks with
    is_eligible_assignee()."""
    User = get_user_model()
    return (User.objects.filter(is_active=True, role__in=('incharge', 'instructor'))
            .select_related('assigned_lab')
            .annotate(_incharge_first=Case(When(role='incharge', then=Value(0)), default=Value(1),
                                           output_field=IntegerField()))
            .order_by('_incharge_first', 'first_name', 'last_name', 'email'))


def is_eligible_assignee(user, lab):
    if user is None or lab is None:
        return False
    lab_id = getattr(lab, 'pk', lab)
    if not user.is_active:
        return False
    if user.role == 'instructor':
        return True
    return user.role == 'incharge' and user.assigned_lab_id == lab_id


def assignee_label(user, current_user=None):
    """'Name (Lab In-Charge · Lab 01)' / 'Name (Instructor)', '(you)' for the viewer."""
    if user.role == 'incharge':
        lab = user.assigned_lab.name if user.assigned_lab_id else 'no lab'
        label = f'{user.display_name} (Lab In-Charge · {lab})'
    else:
        label = f'{user.display_name} (Instructor)'
    if current_user is not None and user.pk == current_user.pk:
        label += ' (you)'
    return label
