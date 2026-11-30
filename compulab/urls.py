
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404
from django.urls import path, include, reverse_lazy
from django.views.generic import RedirectView

from accounts.views import (
    role_redirect,
    CompulabLoginView,
    CompulabPasswordResetView,
    CompulabPasswordResetConfirmView,
)


# Serve the logged-in user's profile picture
@login_required
def serve_profile_avatar(request, filename):
    avatar = getattr(request.user, "avatar", None)
    name = f"avatars/{filename}"

    # Everyone may load their own avatar. Admins may also load other
    # accounts' avatars, which the admin-only Users list and user detail
    # pages display.
    if not avatar or avatar.name != name:
        avatar = None
        if getattr(request.user, "role", None) == "admin":
            from accounts.models import User
            owner = User.objects.filter(avatar=name).only("avatar").first()
            avatar = owner.avatar if owner else None

    if not avatar:
        raise Http404("Profile picture not found")

    if not avatar.storage.exists(avatar.name):
        raise Http404("Profile picture file not found")

    return FileResponse(
        avatar.open("rb"),
        as_attachment=False,
    )


@login_required
def serve_activity_log_backup(request, filename):
    """Download an archived PC activity log (.xlsx).
    Only Admins may access these files.
    """
    from pathlib import Path
    from django.core.exceptions import PermissionDenied

    if getattr(request.user, "role", None) != "admin":
        raise PermissionDenied

    folder = (
        Path(settings.MEDIA_ROOT) / "activity_log_backups"
    ).resolve()

    target = (folder / filename).resolve()

    if (
        target.parent != folder
        or target.suffix.lower() != ".xlsx"
        or not target.is_file()
    ):
        raise Http404("Backup not found")

    response = FileResponse(
        target.open("rb"),
        as_attachment=True,
        filename=target.name,
    )

    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"

    return response


urlpatterns = [
    # Django Admin
    path("admin/", admin.site.urls),

    # Homepage / Role-based redirect
    path("", role_redirect, name="home"),

    # Compatibility redirects for old login URLs
    path(
        "login",
        RedirectView.as_view(
            url=reverse_lazy("login"),
            permanent=False,
            query_string=True,
        ),
    ),

    path(
        "login/",
        RedirectView.as_view(
            url=reverse_lazy("login"),
            permanent=False,
            query_string=True,
        ),
    ),

    # Main SCLAMS Login
    path(
        "accounts/login/",
        CompulabLoginView.as_view(),
        name="login",
    ),

    # Password Reset
    path(
        "accounts/password_reset/",
        CompulabPasswordResetView.as_view(),
        name="password_reset",
    ),

    path(
        "accounts/reset/<uidb64>/<token>/",
        CompulabPasswordResetConfirmView.as_view(),
        name="password_reset_confirm",
    ),

    # Account URLs
    path("accounts/", include("django.contrib.auth.urls")),
    path("accounts/", include("accounts.urls")),

    # SCLAMS Modules
    path("labs/", include("labs.urls")),
    path("schedule/", include("scheduling.urls")),
    path("issues/", include("issues.urls")),
    path("notifications/", include("notifications.urls")),

    # Protected profile avatar serving
    path(
        "media/avatars/<str:filename>",
        serve_profile_avatar,
        name="profile_avatar",
    ),

    # Protected PC activity-log backups
    path(
        "media/activity_log_backups/<str:filename>",
        serve_activity_log_backup,
        name="activity_log_backup",
    ),
]

# Media files are not publicly served.
# Access remains restricted to the authenticated routes above.
