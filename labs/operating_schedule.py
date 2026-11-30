"""
Laboratory operating schedule — the single source of truth for "is this
laboratory open?".

A Lab is open when BOTH hold:
  * the day is one of its configured operating days (Lab.operating_days,
    set on Manage Labs -> Add/Edit Laboratory), and
  * the time is within opening_time–closing_time (inclusive at both ends,
    the same boundary rule the system has always used).

Everything that needs to know whether a lab is open, how many hours it is
open over a date range, or how to describe its schedule goes through here:
reservation validation (scheduling.forms / scheduling.views._slot_error),
recurring Class Rosters, PC check-in and the lock-screen info API, the PC
Power Status "Closed" pill, the after-hours auto-lock, and every
utilization figure (dashboard, analytics, reports and their exports).

Day keys are 'mon'..'sun'; their index in DAY_KEYS equals date.weekday()
(Monday=0 ... Sunday=6), the same convention ClassRoster.WEEKDAY_KEYS uses.
"""
from datetime import date as date_cls, datetime, timedelta

from django.utils import timezone

DAY_KEYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')
DAY_CHOICES = [
    ('mon', 'Monday'), ('tue', 'Tuesday'), ('wed', 'Wednesday'), ('thu', 'Thursday'),
    ('fri', 'Friday'), ('sat', 'Saturday'), ('sun', 'Sunday'),
]
DAY_LABELS = dict(DAY_CHOICES)
DAY_SHORT = {key: label[:3] for key, label in DAY_CHOICES}

# Stored on every lab that existed before operating days were configurable
# (see migration 0029) and the model-level default, so a lab that was never
# given a schedule keeps behaving exactly as before: open every day.
ALL_DAYS = ','.join(DAY_KEYS)
# What the Add Laboratory form pre-selects for a NEW laboratory.
DEFAULT_NEW_LAB_DAYS = ','.join(DAY_KEYS[:5])

CLOSED_DAY_MESSAGE = 'This laboratory is closed on the selected day. Please choose an operating day.'


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def parse_days(value):
    """Day keys from a stored/submitted value, in Monday→Sunday order.
    Unknown keys and duplicates are dropped; accepts a comma-separated
    string or any iterable of keys."""
    if value is None:
        return []
    if isinstance(value, str):
        items = value.split(',')
    else:
        items = list(value)
    wanted = {str(v).strip().lower() for v in items}
    return [key for key in DAY_KEYS if key in wanted]


def normalize_days(value):
    """Canonical stored form: 'mon,tue,...' in week order."""
    return ','.join(parse_days(value))


def operating_weekdays(lab):
    """Set of date.weekday() numbers the lab operates on."""
    return {DAY_KEYS.index(key) for key in parse_days(getattr(lab, 'operating_days', ALL_DAYS))}


# ---------------------------------------------------------------------------
# Open / closed
# ---------------------------------------------------------------------------

def is_operating_day(lab, day):
    """True if `day` (a date) is one of the lab's operating days."""
    return day.weekday() in operating_weekdays(lab)


def is_within_hours(lab, at_time):
    """True if `at_time` is within opening_time–closing_time (inclusive)."""
    return lab.opening_time <= at_time <= lab.closing_time


def is_lab_open(lab, when=None):
    """Is the lab open at `when` (an aware datetime; default: now)?
    Uses Django's configured timezone for the local date and time."""
    local = timezone.localtime(when) if when is not None else timezone.localtime()
    return is_operating_day(lab, local.date()) and is_within_hours(lab, local.time())


def closed_day_error(lab, day):
    """The standard error for a reservation on a closed day, else None."""
    if day is None or lab is None:
        return None
    return None if is_operating_day(lab, day) else CLOSED_DAY_MESSAGE


def closed_days_in(lab, day_keys):
    """Which of `day_keys` (e.g. a roster's meeting days) the lab is closed on."""
    open_keys = set(parse_days(getattr(lab, 'operating_days', ALL_DAYS)))
    return [key for key in parse_days(day_keys) if key not in open_keys]


def closed_reason(lab, when=None):
    """Why the lab is closed at `when`, or '' if it is open."""
    local = timezone.localtime(when) if when is not None else timezone.localtime()
    if not is_operating_day(lab, local.date()):
        return f'Closed on {DAY_LABELS[DAY_KEYS[local.weekday()]]}s'
    if not is_within_hours(lab, local.time()):
        return f'Outside operating hours ({hours_label(lab)})'
    return ''


def outside_schedule_note(lab, when=None):
    """Audit-log suffix for an authorized exception (Override Check-In /
    Manual Unlock) granted while the lab is closed; '' while it is open."""
    reason = closed_reason(lab, when)
    if not reason:
        return ''
    return f' Granted while {lab.name} was closed ({reason}) — authorized exception.'


# ---------------------------------------------------------------------------
# Labels
# ---------------------------------------------------------------------------

def days_label(value):
    """'Mon–Fri', 'Mon–Sat', 'Every day', 'Mon, Wed, Fri', 'No operating days'."""
    keys = parse_days(value)
    if not keys:
        return 'No operating days'
    if len(keys) == 7:
        return 'Every day'
    idx = [DAY_KEYS.index(k) for k in keys]
    if len(idx) >= 3 and idx == list(range(idx[0], idx[0] + len(idx))):
        return f'{DAY_SHORT[keys[0]]}–{DAY_SHORT[keys[-1]]}'
    return ', '.join(DAY_SHORT[k] for k in keys)


def operating_days_label(lab):
    return days_label(getattr(lab, 'operating_days', ALL_DAYS))


def _fmt_time(t):
    return t.strftime('%I:%M %p').lstrip('0')


def hours_label(lab):
    return f'{_fmt_time(lab.opening_time)}–{_fmt_time(lab.closing_time)}'


def schedule_label(lab):
    """'Mon–Fri · 7:00 AM–9:00 PM'."""
    return f'{operating_days_label(lab)} · {hours_label(lab)}'


def schedule_payload(lab):
    """JSON-friendly description used by forms/calendars on the client
    side (hints only — the server re-validates everything)."""
    return {
        'days': parse_days(getattr(lab, 'operating_days', ALL_DAYS)),
        # JavaScript Date.getDay() numbers (Sunday=0) for convenience.
        'js_days': sorted((DAY_KEYS.index(k) + 1) % 7 for k in parse_days(getattr(lab, 'operating_days', ALL_DAYS))),
        'label': schedule_label(lab),
        'name': lab.name,
    }


# ---------------------------------------------------------------------------
# Capacity (utilization)
# ---------------------------------------------------------------------------

def daily_open_hours(lab):
    """Hours the lab is open on one operating day (never negative)."""
    span = datetime.combine(date_cls.min, lab.closing_time) - datetime.combine(date_cls.min, lab.opening_time)
    return max(span.total_seconds(), 0) / 3600


def operating_day_count(lab, date_from, date_to):
    """How many operating days of `lab` fall in date_from..date_to (inclusive)."""
    if date_from is None or date_to is None or date_to < date_from:
        return 0
    weekdays = operating_weekdays(lab)
    if not weekdays:
        return 0
    total_days = (date_to - date_from).days + 1
    full_weeks, remainder = divmod(total_days, 7)
    count = full_weeks * len(weekdays)
    start = date_from.weekday()
    count += sum(1 for i in range(remainder) if (start + i) % 7 in weekdays)
    return count


def capacity_hours(lab, date_from, date_to):
    """Bookable hours of `lab` over date_from..date_to: open hours per day ×
    operating days only (closed days contribute nothing)."""
    return daily_open_hours(lab) * operating_day_count(lab, date_from, date_to)


def capacity_hours_on(labs, day):
    """Combined bookable hours of `labs` on a single date."""
    return sum(daily_open_hours(lab) for lab in labs if is_operating_day(lab, day))


def utilization_pct(booked_hours, capacity):
    """Booked/capacity as a percentage; 0 when there is no capacity."""
    return (booked_hours / capacity * 100) if capacity > 0 else 0


# ---------------------------------------------------------------------------
# Impact of a schedule change
# ---------------------------------------------------------------------------

def sessions_on_closed_days(lab, from_date=None):
    """Upcoming (today or later) approved Sessions of `lab` that fall on a
    day the lab no longer operates. Nothing is changed or cancelled — this
    only identifies them so an Admin can decide what to do."""
    from scheduling.models import Session

    from_date = from_date or timezone.localdate()
    closed = [i for i in range(7) if i not in operating_weekdays(lab)]
    if not closed:
        return []
    # Django's week_day lookup: Sunday=1 ... Saturday=7.
    django_days = [((i + 1) % 7) + 1 for i in closed]
    return list(
        Session.objects.filter(lab=lab, date__gte=from_date, date__week_day__in=django_days)
        .order_by('date', 'start_time')
    )


def rosters_meeting_on_closed_days(lab):
    """Active, pending/approved Class Rosters of `lab` whose weekly meeting
    days include a day the lab no longer operates."""
    from scheduling.models import ClassRoster

    out = []
    for roster in ClassRoster.objects.filter(
        lab=lab, status='active', approval_status__in=('pending', 'approved'),
    ).exclude(schedule_days=''):
        if closed_days_in(lab, roster.schedule_days):
            out.append(roster)
    return out


def iter_days(date_from, date_to):
    day = date_from
    while day <= date_to:
        yield day
        day += timedelta(days=1)
