"""{% load pc_lifecycle %} -> {{ pc|pc_name }}: a PC's name with a small
"Inactive" / "Retired" badge (labs.pc_lifecycle), for old records such as
the activity log, issues, maintenance and PC activity pages. Plain text
(exports, attendance rows) uses PC.label instead: "PC 01 (Retired)"."""
from django import template
from django.utils.html import format_html

register = template.Library()


@register.filter
def pc_name(pc, empty='—'):
    if pc is None or pc == '':
        return empty
    pc_id = getattr(pc, 'pc_id', None)
    if pc_id is None:
        return pc
    badge = getattr(pc, 'lifecycle_badge', '')
    if not badge:
        return pc_id
    return format_html('{} <span class="pc-life-badge pc-life-{}">{}</span>', pc_id, pc.lifecycle, badge)


@register.filter
def pc_badge(pc):
    """Only the badge (or '') — for templates that already print the name."""
    badge = getattr(pc, 'lifecycle_badge', '') if pc else ''
    if not badge:
        return ''
    return format_html(' <span class="pc-life-badge pc-life-{}">{}</span>', pc.lifecycle, badge)


@register.simple_tag
def reservable_pc_counts():
    """{lab pk: active reservable PCs} for the request forms' sharing note
    (same rule as scheduling.allocation.eligible_pc_ids)."""
    from django.db.models import Count
    from labs.models import PC
    from labs.pc_state import reservable
    rows = reservable(PC.objects.all()).values_list('lab_id').annotate(n=Count('pk')).order_by()
    return {str(lab_id): n for lab_id, n in rows}
