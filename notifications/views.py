from django.views.generic import ListView, FormView
from django.shortcuts import get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib import messages
from django.urls import reverse_lazy
from django.http import HttpResponseRedirect
from django.utils.http import url_has_allowed_host_and_scheme
from accounts.mixins import RoleRequiredMixin, ModalFormMixin
from notifications.models import Notification, AlertSettings
from notifications.forms import NotificationComposeForm, AlertSettingsForm
from notifications.filters import apply_filters, stat_counts, CATEGORY_CHOICES


# all notifications for current user (generic feed — Admin/In-Charge use
# the richer labs.AlertsView "Notifications & Alerts" page instead, see
# labs/views.py AlertsView + templates/labs/alerts.html)
class NotificationsView(LoginRequiredMixin, ListView):
    template_name = 'notifications/notifications.html'
    context_object_name = 'notifications'

    def get_base_queryset(self):
        return Notification.objects.filter(user=self.request.user)

    def get_queryset(self):
        return apply_filters(self.get_base_queryset(), self.request)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['stats'] = stat_counts(self.get_base_queryset())
        ctx['category_choices'] = CATEGORY_CHOICES
        ctx['selected_category'] = self.request.GET.get('category', 'all')
        ctx['q'] = self.request.GET.get('q', '')
        ctx['sort'] = self.request.GET.get('sort', 'latest')
        return ctx


# instructor-specific notifications — instructors only ever see notifications
# tied to their own reservations/sessions, since those are the only ones
# ever addressed to them (see notifications/services.py)
class InstructorAlertsView(RoleRequiredMixin, ListView):
    allowed_roles = ['instructor']
    template_name = 'notifications/instructor_alerts.html'
    context_object_name = 'notifications'

    def get_base_queryset(self):
        return Notification.objects.filter(user=self.request.user)

    def get_queryset(self):
        return apply_filters(self.get_base_queryset(), self.request)[:50]

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['stats'] = stat_counts(self.get_base_queryset())
        ctx['category_choices'] = CATEGORY_CHOICES
        ctx['selected_category'] = self.request.GET.get('category', 'all')
        ctx['q'] = self.request.GET.get('q', '')
        ctx['sort'] = self.request.GET.get('sort', 'latest')
        return ctx


# mark one notification as read
@login_required
@require_POST  # state change: never on GET (CSRF-protected forms only)
def mark_read(request, pk):
    notif = get_object_or_404(Notification, pk=pk, user=request.user)
    notif.read = True
    notif.save()
    return redirect(request.META.get('HTTP_REFERER', 'notifications'))


def _alerts_page_for(user):
    if user.role in ('admin', 'incharge'):
        return 'alerts'
    return 'inst_alerts' if user.role == 'instructor' else 'notifications'


# Detail pages whose list opens the same item in the modal (?open=<pk>).
# Notifications stored before that change hold the detail URL; send them to
# the list + modal too, so every notification opens the item the same way.
# (The detail URLs themselves still work as full pages.)
LIST_FOR_DETAIL = {
    'issue_detail': 'issues',
    'my_issue_detail': 'my_issues',
    'request_detail': 'manage_requests',
    'equipment_issue_detail': 'equipment_issues',
}


def _as_list_modal(target):
    from django.urls import Resolver404, resolve, reverse
    if not target.startswith('/') or '?' in target:
        return target
    try:
        match = resolve(target)
    except Resolver404:
        return target
    list_name = LIST_FOR_DETAIL.get(match.url_name)
    pk = match.kwargs.get('pk')
    return f'{reverse(list_name)}?open={pk}' if list_name and pk else target


# open a notification: mark it read, then go to the page it is about.
# Own rows only (404 otherwise). target_url is stored by the server, but it
# is still checked to be a same-site path so a bad value can never send the
# user to another site; anything else falls back to the user's alerts page.
@login_required
@require_POST  # state change: never on GET (CSRF-protected forms only)
def open_notification(request, pk):
    notif = get_object_or_404(Notification, pk=pk, user=request.user)
    if not notif.read:
        notif.read = True
        notif.save(update_fields=['read'])
    target = _as_list_modal((notif.target_url or '').strip())
    if target.startswith('/') and url_has_allowed_host_and_scheme(
            target, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return HttpResponseRedirect(target)
    return redirect(_alerts_page_for(request.user))


# mark one notification as unread
@login_required
@require_POST  # state change: never on GET (CSRF-protected forms only)
def mark_unread(request, pk):
    notif = get_object_or_404(Notification, pk=pk, user=request.user)
    notif.read = False
    notif.save()
    return redirect(request.META.get('HTTP_REFERER', 'notifications'))


# mark all notifications as read
@login_required
@require_POST  # state change: never on GET (CSRF-protected forms only)
def mark_all_read(request):
    Notification.objects.filter(
        user=request.user, read=False
    ).update(read=True)
    return redirect(request.META.get('HTTP_REFERER', 'notifications'))


# pin/unpin a notification so it stays at the top of the list
@login_required
@require_POST  # state change: never on GET (CSRF-protected forms only)
def toggle_pin(request, pk):
    notif = get_object_or_404(Notification, pk=pk, user=request.user)
    notif.pinned = not notif.pinned
    notif.save()
    return redirect(request.META.get('HTTP_REFERER', 'notifications'))


# delete a single notification — Admin can delete any notification in the
# system (moderation); everyone else may only delete their own.
@login_required
@require_POST  # state change: never on GET (CSRF-protected forms only)
def delete_notification(request, pk):
    if request.user.role == 'admin':
        notif = get_object_or_404(Notification, pk=pk)
    else:
        notif = get_object_or_404(Notification, pk=pk, user=request.user)
    notif.delete()
    return redirect(request.META.get('HTTP_REFERER', 'notifications'))


# bulk-delete one or more checked notifications from the "Delete Selected"
# toolbar on the Notifications dashboard — same per-row rule as
# delete_notification above (own notifications, or any notification if
# admin), just applied to however many rows were checked.
@login_required
def notifications_bulk_delete(request):
    if request.method != 'POST':
        return redirect(request.META.get('HTTP_REFERER', 'notifications'))
    ids = [v for v in request.POST.getlist('selected_ids') if v]
    if request.user.role == 'admin':
        qs = Notification.objects.filter(pk__in=ids)
    else:
        qs = Notification.objects.filter(pk__in=ids, user=request.user)
    count = qs.count()
    qs.delete()
    if count:
        messages.success(request, f'Deleted {count} notification{"s" if count != 1 else ""}.')
    else:
        messages.error(request, 'No notifications were selected.')
    return redirect(request.META.get('HTTP_REFERER', 'notifications'))


# admin/incharge: compose and broadcast a manual notification to chosen
# recipients (announcements, schedule changes, closure notices, etc.) —
# manual notifications always send regardless of the Alert Settings
# toggles, since a human explicitly chose to send them.
class NotificationComposeView(RoleRequiredMixin, ModalFormMixin, FormView):
    allowed_roles = ['admin', 'incharge']
    template_name = 'notifications/compose.html'
    form_class = NotificationComposeForm

    def get_success_url(self):
        return reverse_lazy('alerts') if self.request.user.role in ('admin', 'incharge') else reverse_lazy('notifications')

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        from labs.scope import LockedLabInput, incharge_lab_id
        own = incharge_lab_id(self.request.user)
        if own:
            # Lab In-Charge: the reminder's lab is their own lab (read-only) and
            # only their lab's equipment is offered; other labs' ids are invalid.
            lab = form.fields['reminder_lab']
            lab.queryset = lab.queryset.filter(pk=own)
            lab.widget = LockedLabInput()
            if not form.is_bound and self.request.user.assigned_lab_id:
                form.initial['reminder_lab'] = self.request.user.assigned_lab_id
            equipment = form.fields['maintenance_equipment']
            equipment.queryset = equipment.queryset.filter(lab_id=own)
        return form

    def form_valid(self, form):
        title, message = form.build_title_and_message()
        recipients = form.resolve_recipients()
        n_type = form.cleaned_data['notification_type']

        count = 0
        for recipient in recipients:
            # Don't notify the sender about their own broadcast — this used
            # to leave admins with a stuck "unread" badge for a notification
            # that never showed up anywhere they could read/dismiss it.
            if recipient.pk == self.request.user.pk:
                continue
            Notification.objects.create(
                user=recipient,
                title=title,
                message=message,
                notification_type=n_type,
            )
            count += 1

        messages.success(self.request, f'Notification sent to {count} recipient{"s" if count != 1 else ""}.')
        return super().form_valid(form)


# Admin-only: turn categories of auto-generated notifications on/off.
class NotificationSettingsView(RoleRequiredMixin, ModalFormMixin, FormView):
    allowed_roles = ['admin']
    template_name = 'notifications/settings.html'
    form_class = AlertSettingsForm
    success_url = reverse_lazy('notification_settings')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = AlertSettings.get_solo()
        return kwargs

    def form_valid(self, form):
        form.save()
        messages.success(self.request, 'Alert settings updated.')
        return super().form_valid(form)
