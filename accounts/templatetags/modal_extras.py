"""{% auto_open_modal 'detail_url_name' %}: open a list item's modal on page load.

A list page whose "View" buttons open the shared modal (js-modal-link) puts
this tag once in its content. When the page is requested with ?open=<pk>
(e.g. from a notification), it renders a hidden marker holding that item's
detail URL; the shared modal script in base.html opens it exactly as if
"View" had been clicked. Only the URL is rendered, never the item's data:
the detail view itself checks access (404/403 -> "no longer available").
"""
from django import template
from django.urls import NoReverseMatch, reverse
from django.utils.html import format_html

register = template.Library()


@register.simple_tag(takes_context=True)
def auto_open_modal(context, url_name, param='open'):
    """`param`: the query parameter holding the pk (default ?open=). A page
    listing two kinds of record gives the second its own parameter."""
    request = context.get('request')
    pk = (request.GET.get(param, '') if request else '').strip()
    if not pk.isdigit():
        return ''
    try:
        url = reverse(url_name, args=[int(pk)])
    except NoReverseMatch:
        return ''
    return format_html('<div hidden data-auto-open-modal="{}"></div>', url)
