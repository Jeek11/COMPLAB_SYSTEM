"""Local-date helpers that do not depend on MariaDB time-zone tables.

With USE_TZ=True, Django turns `some_datetime__date=...` lookups into
`CONVERT_TZ(column, 'UTC', 'Asia/Manila')` on MySQL/MariaDB. On servers where
the named time-zone tables were never loaded (the default for XAMPP/Laragon,
and the case on the CompuLab server) CONVERT_TZ returns NULL, so those
lookups silently match nothing. Filtering on aware datetime boundaries
computed here in Python works everywhere (same approach as
labs.views._local_day_bounds).
"""
from datetime import date, datetime, time, timedelta

from django.utils import timezone
from django.utils.dateparse import parse_date


def as_date(value):
    """A date from a date or 'YYYY-MM-DD' string; None if blank or invalid."""
    if isinstance(value, datetime):
        return timezone.localtime(value).date() if timezone.is_aware(value) else value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return parse_date(str(value).strip())
    except ValueError:
        return None


def local_day_start(day):
    """Aware datetime for local midnight at the start of `day`."""
    return timezone.make_aware(datetime.combine(day, time.min))


def local_day_bounds(day):
    """(start, end) aware datetimes covering one local calendar day, end exclusive.
    (None, None) when `day` is blank or not a valid date."""
    day = as_date(day)
    if day is None:
        return None, None
    return local_day_start(day), local_day_start(day + timedelta(days=1))


def filter_local_date_range(queryset, field, date_from=None, date_to=None):
    """Keep rows whose `field` (a DateTimeField) falls on local dates
    date_from..date_to inclusive. Blank or invalid bounds are ignored."""
    start_day, end_day = as_date(date_from), as_date(date_to)
    if start_day is not None:
        queryset = queryset.filter(**{f'{field}__gte': local_day_start(start_day)})
    if end_day is not None:
        queryset = queryset.filter(**{f'{field}__lt': local_day_start(end_day + timedelta(days=1))})
    return queryset
