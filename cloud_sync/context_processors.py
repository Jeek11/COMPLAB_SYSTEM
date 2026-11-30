from django.conf import settings


def cloud_role(request):
    """Tells templates whether this is the cloud and whether the lab server is reporting."""
    is_cloud = getattr(settings, 'CLOUD_SYNC_ROLE', 'edge') == 'cloud'
    ctx = {'IS_CLOUD': is_cloud}
    user = getattr(request, 'user', None)
    if is_cloud and user is not None and user.is_authenticated:
        from django.utils import timezone

        from .mirror import edge_last_seen

        seen = edge_last_seen()
        interval = getattr(settings, 'CLOUD_SYNC_INTERVAL_SECONDS', 60)
        ctx['EDGE_LAST_SEEN'] = seen
        ctx['EDGE_ONLINE'] = bool(seen) and (timezone.now() - seen).total_seconds() <= interval * 3
    return ctx
