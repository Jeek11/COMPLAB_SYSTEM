"""Private download for Issue evidence, including while DEBUG=False."""
from pathlib import Path
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from issues.models import Issue

@login_required
def issue_evidence_download(request, pk):
    issue = get_object_or_404(Issue, pk=pk)
    user = request.user
    # Admin: all reports. Lab In-Charge: assigned laboratory only.
    # Report author: their own uploaded evidence.
    allowed = (user.role == "admin"
        or (user.role == "incharge" and user.assigned_lab_id == issue.lab_id)
        or issue.reported_by_id == user.pk)
    if not allowed:
        raise PermissionDenied
    if not issue.evidence or not issue.evidence.storage.exists(issue.evidence.name):
        raise Http404("Evidence not available")
    response = FileResponse(issue.evidence.open("rb"), as_attachment=True,
                            filename=Path(issue.evidence.name).name)
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response
