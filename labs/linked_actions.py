"""PC Power Status -> Linked equipment -> row Actions.

The actions reuse the Inventory forms and views unchanged in behaviour
(Report issue -> issues.IssueCreateView, Start maintenance ->
MaintenanceScheduleCreateView, View maintenance -> maintenance_complete,
Retire -> inventory_status_update). The only addition is `return_to`: the
Linked equipment URL of the PC the action was started from. Every form
carries it; after a successful save (or a Cancel) the modal goes back to that
same PC's Linked equipment, which re-reads the database, so its list, counts
and restriction indicators are current.

Only a path that resolves to `pc_linked_equipment` is accepted, so the
parameter can never send anyone elsewhere.
"""
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import Resolver404, resolve


def linked_return_url(request):
    """The validated Linked equipment URL to go back to, or ''."""
    value = (request.POST.get('return_to') or request.GET.get('return_to') or '').strip()
    if not value.startswith('/') or value.startswith('//') or '?' in value or '#' in value:
        return ''
    try:
        match = resolve(value)
    except Resolver404:
        return ''
    return value if match.url_name == 'pc_linked_equipment' else ''


def linked_success(request, response):
    """After a successful save: back to the PC's Linked equipment (reloaded in
    the modal), or the view's own response when not started from there."""
    from accounts.mixins import is_modal_request
    url = linked_return_url(request)
    if not url:
        return response
    if is_modal_request(request):
        return JsonResponse({'success': True, 'modal_url': url})
    return redirect(url)
