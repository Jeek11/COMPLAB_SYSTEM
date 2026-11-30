"""Presentation-only helpers for Instructor Attendance class cards."""

from django import template

register = template.Library()


def _split_subject_label(value):
    """Split common roster labels, e.g. 'CAPS 102 — Capstone 2'.

    A roster name without a separator is displayed as-is, without inventing
    a course code. This logic does not modify stored roster names.
    """
    label = str(value or "").strip()
    for separator in (" — ", " – ", " - "):
        if separator in label:
            code, title = label.split(separator, 1)
            if code.strip() and title.strip():
                return code.strip(), title.strip()
    return "", label


@register.filter
def attendance_subject_code(value):
    return _split_subject_label(value)[0]


@register.filter
def attendance_subject_title(value):
    return _split_subject_label(value)[1]
