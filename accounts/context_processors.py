# accounts/context_processors.py
from notifications.models import Notification
from issues.models import Issue
from scheduling.models import SessionRequest
from django.conf import settings

def app_version(request):
    return {'APP_VERSION': getattr(settings, 'APP_VERSION', '')}

def sidebar_counts(request):
    if not request.user.is_authenticated:
        return {}
    open_issues_count = 0
    if request.user.role in ['admin', 'incharge']:
        # Same scope as the Manage issues page: Admin every lab, an
        # In-Charge only their lab (+ issues assigned to them). It used to
        # count every lab for an In-Charge, so the badge didn't match.
        from issues.views import scope_issues
        open_issues_count = scope_issues(Issue.objects.filter(status='open'), request.user).count()
    pending_issue_reports_count = 0
    if request.user.role == 'admin':
        pending_issue_reports_count = Issue.objects.pending().count()
    elif request.user.role == 'incharge' and request.user.assigned_lab_id:
        # Only the reports this In-Charge may review: their own lab's.
        pending_issue_reports_count = Issue.objects.pending().filter(lab_id=request.user.assigned_lab_id).count()
    pending_requests_count = 0
    if request.user.role in ['admin', 'incharge']:
        # Same scope as the Manage requests page: Admin every lab, an
        # In-Charge only their own lab (it used to count every lab).
        from labs.views import scope_to_incharge_lab
        pending_requests_count = scope_to_incharge_lab(
            SessionRequest.objects.filter(status='pending'), request.user, 'lab_id',
        ).count()
    # A Lab In-Charge works only in their own lab: filter bars show that lab
    # as plain text instead of a "Lab / All labs" dropdown (see
    # partials/locked_lab_field.html), and an In-Charge with no lab gets a notice.
    lab_locked = request.user.role == 'incharge'
    return {
        'unread_notifications_count': Notification.objects.filter(
            user=request.user, read=False
        ).count(),
        'open_issues_count': open_issues_count,
        'pending_issue_reports_count': pending_issue_reports_count,
        'pending_requests_count': pending_requests_count,
        'lab_locked': lab_locked,
        'locked_lab': request.user.assigned_lab if lab_locked else None,
        'incharge_without_lab': lab_locked and not request.user.assigned_lab_id,
    }