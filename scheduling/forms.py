import datetime
from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone
from scheduling.models import ClassRoster, RosterStudent, Session, SessionRequest
from accounts.constants import DEPARTMENT_CHOICES

User = get_user_model()


# shared date/time widgets so the browser shows a native, selectable
# calendar/clock picker instead of a plain text box
_DATE_TIME_WIDGETS = {
    'date': forms.DateInput(attrs={'type': 'date'}),
    'start_time': forms.TimeInput(attrs={'type': 'time'}),
    'end_time': forms.TimeInput(attrs={'type': 'time'}),
}


class RosterSelect(forms.Select):
    """A <select> for the `roster` field that stamps each <option> with
    data-student-count="N" (how many students are enrolled on that
    roster). Lets the request/session form's JS auto-fill "Number of
    students" the instant a Class Roster is picked, with no extra
    request needed. `roster_student_counts` (roster pk -> count) is
    populated by RosterStudentCountMixin.__init__ below."""
    roster_student_counts = {}

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if value not in (None, ''):
            try:
                pk = int(str(value))
            except (TypeError, ValueError):
                pk = None
            if pk is not None:
                option['attrs']['data-student-count'] = self.roster_student_counts.get(pk, 0)
        return option


class RosterStudentCountMixin:
    """For requests/sessions that carry an (optional) Class Roster:

    - Wires the `roster` widget up with each roster's live enrolled-student
      count, for the "auto-fill Number of students" JS on the form.
    - Server-side, makes the selected roster the single source of truth for
      `student_count` whenever one is attached — the submitted number is
      overwritten with the roster's actual headcount, so it can't drift out
      of sync with the roster (or be tampered with client-side) and the
      capacity check in scheduling.views always checks the real headcount.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        roster_field = self.fields.get('roster')
        if roster_field is not None:
            roster_field.widget.roster_student_counts = {
                r.pk: r.students.count() for r in roster_field.queryset
            }
            self.fields['student_count'].required = False

    def clean(self):
        cleaned_data = super().clean()
        roster = cleaned_data.get('roster')
        if roster is not None:
            cleaned_data['student_count'] = roster.students.count()
        return cleaned_data


class WithinLabHoursMixin:
    """Rejects a request/session whose start or end time falls outside the
    selected lab's opening_time–closing_time (see Lab model, set on
    Manage Labs), or whose date is one of the lab's closed days.
    Applies to reservations only — Override Check-In and
    Manual Unlock (labs/views.py) deliberately stay exempt, since those
    exist specifically to handle situations that fall outside the normal
    schedule (e.g. a lab in-charge letting someone in early/late)."""

    def clean(self):
        cleaned_data = super().clean()
        lab = cleaned_data.get('lab')
        start_time = cleaned_data.get('start_time')
        end_time = cleaned_data.get('end_time')
        # Closed day (labs.operating_schedule) — re-checked by
        # scheduling.views._slot_error on save and again on approval.
        from labs.operating_schedule import closed_day_error
        closed = closed_day_error(lab, cleaned_data.get('date'))
        if closed:
            self.add_error('date', closed)
        if lab and start_time and end_time:
            if start_time < lab.opening_time or end_time > lab.closing_time:
                open_lbl = lab.opening_time.strftime('%I:%M %p').lstrip('0')
                close_lbl = lab.closing_time.strftime('%I:%M %p').lstrip('0')
                self.add_error(
                    'start_time',
                    f'{lab.name} is only open {open_lbl}–{close_lbl}. Pick a time within operating hours.'
                )
        return cleaned_data


class NoPastDateTimeMixin:
    """Rejects a request whose date + start time has already passed —
    logging (or editing) a reservation for a slot that's already over
    isn't useful to anyone; it would just sit there for an Admin/Lab
    In-Charge to approve into a slot that can no longer actually be
    used. Only checked when both fields parsed cleanly (a missing/
    invalid date or time is already reported by the field itself)."""

    def clean(self):
        cleaned_data = super().clean()
        date = cleaned_data.get('date')
        start_time = cleaned_data.get('start_time')
        if date and start_time:
            naive = datetime.datetime.combine(date, start_time)
            aware = timezone.make_aware(naive, timezone.get_current_timezone())
            if aware < timezone.localtime():
                self.add_error('date', "This date and time have already passed — pick one that hasn't started yet.")
        return cleaned_data


class RequiresRegisteredAccountMixin:
    """Enforces the policy that only accounts registered by an Admin/Lab
    In-Charge (under Users) may hold a reservation. The requester's ID
    number + requester type must match an existing, active account —
    otherwise the form is rejected before it ever saves a request/session.
    """

    def clean(self):
        cleaned_data = super().clean()
        id_number = (cleaned_data.get('requester_id_number') or '').strip()
        requester_type = cleaned_data.get('requester_type')
        if id_number and requester_type:
            # "Group of students" isn't a separate account role — the person
            # who files the request still logs in with their own student
            # account, so match against role='student' for that case.
            # "Walk-in" and "Override" aren't tied to one role either — the
            # requester could be a registered student or instructor — so
            # match against either, same as the 'any' option already used
            # by the live Override check-in search.
            qs = User.objects.filter(id_number__iexact=id_number)
            if requester_type == 'group':
                qs = qs.filter(role='student')
            elif requester_type in ('walk_in', 'override'):
                qs = qs.filter(role__in=('student', 'instructor'))
            else:
                qs = qs.filter(role=requester_type)
            account = qs.first()
            if account is None:
                self.add_error(
                    'requester_id_number',
                    'No registered account matches this ID number and requester type. '
                    'Only accounts registered by an Admin (under Users) may request a reservation — '
                    'ask an Admin to register this account first.'
                )
            elif not account.is_active:
                self.add_error(
                    'requester_id_number',
                    f'The account for "{id_number}" has been deactivated. Ask an Admin to reactivate it before requesting a reservation.'
                )
            else:
                cleaned_data['_matched_account'] = account
        return cleaned_data


class PcsRequestedRequiredMixin:
    """Walk-in and Override requests need to say how many PCs they want
    (validated for real against lab capacity in the view — see
    scheduling.utils.capacity_error); Instructor/Student/Group requests
    still reserve the whole lab, so `pcs_requested` doesn't apply to them
    and is reset to 0 to avoid a stale value lingering from a previous
    edit."""

    def clean(self):
        cleaned_data = super().clean()
        requester_type = cleaned_data.get('requester_type')
        pcs_requested = cleaned_data.get('pcs_requested') or 0
        if requester_type in ('walk_in', 'override'):
            if pcs_requested < 1:
                self.add_error('pcs_requested', 'Enter how many PCs are needed (at least 1).')
        else:
            cleaned_data['pcs_requested'] = 0
        return cleaned_data


class SessionForm(WithinLabHoursMixin, RequiresRegisteredAccountMixin, PcsRequestedRequiredMixin, RosterStudentCountMixin, forms.ModelForm):
    """Used by SessionUpdateView to edit an already-scheduled session."""
    class Meta:
        model = Session
        fields = ['requester_type', 'requester_name', 'requester_id_number',
                  'lab', 'subject', 'date', 'start_time', 'end_time', 'student_count',
                  'pcs_requested', 'roster']
        widgets = {**_DATE_TIME_WIDGETS, 'roster': RosterSelect}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['pcs_requested'].required = False


class SessionRequestForm(WithinLabHoursMixin, NoPastDateTimeMixin, RequiresRegisteredAccountMixin, PcsRequestedRequiredMixin, RosterStudentCountMixin, forms.ModelForm):
    """Used by RequestCreateView/RequestUpdateView to log or edit a pending request."""
    class Meta:
        model = SessionRequest
        fields = ['requester_type', 'requester_name', 'requester_id_number',
                  'lab', 'subject', 'date', 'start_time', 'end_time', 'student_count',
                  'pcs_requested', 'notes']
        widgets = {**_DATE_TIME_WIDGETS}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['pcs_requested'].required = False
        self.fields['date'].widget.attrs['min'] = timezone.localdate().isoformat()


class InstructorSessionRequestForm(WithinLabHoursMixin, NoPastDateTimeMixin, forms.ModelForm):
    """Self-service version of SessionRequestForm for an Instructor booking
    their own class — skips RequiresRegisteredAccountMixin's requester-
    name/ID matching entirely, since the logged-in account IS the
    requester (InstructorRequestCreateView sets requester_type/name/ID and
    .instructor straight from request.user)."""
    class Meta:
        model = SessionRequest
        fields = ['lab', 'subject', 'date', 'start_time', 'end_time', 'student_count', 'notes']
        widgets = {**_DATE_TIME_WIDGETS}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['date'].widget.attrs['min'] = timezone.localdate().isoformat()


class ClassRosterForm(forms.ModelForm):
    """Create/edit a class roster — class-level info only. Students are
    added afterwards, on the roster's detail page, by searching already-
    registered student accounts."""

    schedule_days = forms.MultipleChoiceField(
        choices=ClassRoster.DAY_CHOICES, widget=forms.CheckboxSelectMultiple, required=False,
        label='Meeting day(s)',
    )

    class Meta:
        model = ClassRoster
        fields = [
            'course_code', 'subject', 'section', 'lab', 'instructor',
            'semester', 'academic_year', 'schedule_days', 'schedule_start_time', 'schedule_end_time',
            'schedule_valid_from', 'schedule_valid_until', 'status',
        ]
        widgets = {
            'course_code': forms.TextInput(attrs={'placeholder': 'e.g. CAP102'}),
            'subject': forms.TextInput(attrs={'placeholder': 'e.g. Capstone Project 2'}),
            'section': forms.TextInput(attrs={'placeholder': 'e.g. BSIS-3A'}),
            'academic_year': forms.TextInput(attrs={'placeholder': 'e.g. 2026-2027'}),
            'schedule_start_time': forms.TimeInput(attrs={'type': 'time'}),
            'schedule_end_time': forms.TimeInput(attrs={'type': 'time'}),
            'schedule_valid_from': forms.DateInput(attrs={'type': 'date'}),
            'schedule_valid_until': forms.DateInput(attrs={'type': 'date'}),
        }
       
        labels = {
            'schedule_valid_from': 'Schedule valid from',
            'schedule_valid_until': 'Schedule valid until',
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['instructor'].queryset = User.objects.filter(role='instructor').order_by('first_name', 'last_name')
        self.fields['instructor'].required = False
        # Only Admin / Lab In-Charge assign a roster's instructor. For an
        # Instructor the field is removed (so a posted "instructor" value is
        # never even read) and the instructor is pinned: themself on create,
        # the value already saved on edit. The template shows it read-only.
        self.instructor_locked = bool(user and user.role == 'instructor')
        if self.instructor_locked:
            del self.fields['instructor']
            if not self.instance.pk:
                self.instance.instructor = user
        self.fields['course_code'].required = True
        self.fields['lab'].required = False
        self.fields['schedule_start_time'].required = False
        self.fields['schedule_end_time'].required = False
        self.fields['schedule_valid_from'].required = False
        self.fields['schedule_valid_until'].required = False
        self.fields['schedule_valid_from'].help_text = (
            
        )
        self.fields['schedule_days'].help_text = (
            'Leave all unchecked if the schedule isn\'t set yet.'
        )
        if self.instance and self.instance.pk and self.instance.schedule_days:
            self.initial['schedule_days'] = self.instance.schedule_days.split(',')

    def clean_schedule_days(self):
        # Stored as 'mon,wed' in week order, duplicates dropped. Each value
        # was already checked against DAY_CHOICES by the field itself, so a
        # tampered value (e.g. the whole string 'mon,wed' as ONE value, or
        # 'xyz') is rejected before this runs.
        from labs.operating_schedule import normalize_days
        return normalize_days(self.cleaned_data.get('schedule_days') or [])

    def schedule_conflicts(self):
        """Clashing rosters for the cleaned schedule ([] if the schedule is
        incomplete). Used by clean() and re-run by the create/edit views
        under a row lock (scheduling.utils.lock_roster_schedule)."""
        from scheduling.utils import roster_schedule_conflicts
        cleaned = self.cleaned_data
        days = cleaned.get('schedule_days')   # already the 'mon,wed' string
        start, end = cleaned.get('schedule_start_time'), cleaned.get('schedule_end_time')
        valid_from, valid_until = cleaned.get('schedule_valid_from'), cleaned.get('schedule_valid_until')
        if not (days and start and end and valid_from and valid_until):
            return []
        # A locked (instructor-pinned) form has no instructor field, so
        # check the pinned instructor's schedule instead.
        instructor = self.instance.instructor if self.instructor_locked else cleaned.get('instructor')
        return roster_schedule_conflicts(
            lab=cleaned.get('lab'), instructor=instructor, section=cleaned.get('section'),
            schedule_days=days, start_time=start, end_time=end,
            valid_from=valid_from, valid_until=valid_until,
            exclude_pk=self.instance.pk if self.instance and self.instance.pk else None,
        )

    def conflict_instructor_id(self):
        """The instructor whose schedule this roster occupies (for locking)."""
        if self.instructor_locked:
            return self.instance.instructor_id
        instructor = self.cleaned_data.get('instructor')
        return instructor.pk if instructor else None

    def clean(self):
        cleaned = super().clean()
        days = cleaned.get('schedule_days')
        start = cleaned.get('schedule_start_time')
        end = cleaned.get('schedule_end_time')
        valid_from = cleaned.get('schedule_valid_from')
        valid_until = cleaned.get('schedule_valid_until')
        if days and (not start or not end):
            raise forms.ValidationError('Set both a start and end time for the selected meeting day(s).')
        if start and end and start >= end:
            self.add_error('schedule_end_time', 'End time must be after start time.')
        if days and start and end and (not valid_from or not valid_until):
            raise forms.ValidationError(
                'Set the schedule\'s validity period (from/until) so sessions can be auto-generated for it.'
            )
        if valid_from and valid_until and valid_from > valid_until:
            self.add_error('schedule_valid_until', '"Valid until" must be on or after "valid from".')
        if days and (not cleaned.get('lab')):
            raise forms.ValidationError('Select a laboratory room to auto-generate sessions for this schedule.')
        if days and cleaned.get('lab'):
            # Weekend (or any) meeting days are only allowed on days the
            # selected laboratory actually operates (labs.operating_schedule).
            from labs.operating_schedule import closed_days_in, operating_days_label
            lab = cleaned['lab']
            closed = closed_days_in(lab, days)
            if closed:
                labels = ', '.join(ClassRoster.DAY_LABELS.get(d, d) for d in closed)
                self.add_error(
                    'schedule_days',
                    f'{lab.name} is closed on {labels}. Please choose an operating day '
                    f'({operating_days_label(lab)}).'
                )
        if start and end and cleaned.get('lab'):
            lab = cleaned['lab']
            if start < lab.opening_time or end > lab.closing_time:
                open_lbl = lab.opening_time.strftime('%I:%M %p').lstrip('0')
                close_lbl = lab.closing_time.strftime('%I:%M %p').lstrip('0')
                self.add_error(
                    'schedule_end_time',
                    f'{lab.name} is only open {open_lbl}–{close_lbl}. Adjust the meeting time to fit within operating hours.'
                )

        # Schedule-conflict check — instructor's schedule, the classroom's
        # schedule, and the section's schedule must all be free for this
        # day(s)/time/validity-period combination before the roster can be
        # submitted at all.
        # (`days` is the 'mon,wed' string from clean_schedule_days — it used
        # to be passed through ','.join() again here, which split it into
        # single characters so no conflict could ever be found.)
        if days and start and end and valid_from and valid_until:
            from scheduling.utils import roster_conflict_message
            conflicts = self.schedule_conflicts()
            if conflicts:
                raise forms.ValidationError([roster_conflict_message(c) for c in conflicts])
        return cleaned


class RosterAddStudentForm(forms.Form):
    """Adds one already-registered student account (role='student') to a
    roster, picked via the search-and-select UI on the roster detail page —
    not typed in freehand, so only officially registered students can be
    enrolled and there's no duplicate/typo'd entry risk."""
    student_id = forms.IntegerField()

    def clean_student_id(self):
        pk = self.cleaned_data['student_id']
        try:
            student = User.objects.get(pk=pk, role='student')
        except User.DoesNotExist:
            raise forms.ValidationError('That student account was not found — it may have been removed.')
        if not student.is_active:
            raise forms.ValidationError(f'The account for "{student.display_name}" is deactivated.')
        self.cleaned_data['student'] = student
        return pk



class RosterImportStudentsForm(forms.Form):
    """Step one of the roster's 'Import Students (Excel/CSV)': pick the
    Department to match against, then upload a file of ID Numbers. Only
    already-registered student accounts in that Department get added —
    matching the roster's existing 'only officially registered students'
    rule, just done in bulk instead of one search-and-add at a time."""
    department = forms.ChoiceField(choices=DEPARTMENT_CHOICES, label='Department')
    file = forms.FileField(
        label='Excel or CSV file',
        help_text='Needs an ID Number column at minimum; Name columns are only used for reference.'
    )

    def clean_file(self):
        f = self.cleaned_data['file']
        name = (f.name or '').lower()
        if not (name.endswith('.csv') or name.endswith('.xlsx')):
            raise forms.ValidationError('Please upload a .csv or .xlsx file.')
        return f