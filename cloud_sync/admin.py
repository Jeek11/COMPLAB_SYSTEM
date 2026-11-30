from django.contrib import admin

from .models import ChangeLog, ReplicaPending, SyncConflictLog, SyncedBooking, SyncObject, SyncQueue


@admin.register(SyncedBooking)
class SyncedBookingAdmin(admin.ModelAdmin):
    list_display = ('sync_uuid', 'origin', 'state', 'session', 'updated_at')
    list_filter = ('origin', 'state')


@admin.register(SyncConflictLog)
class SyncConflictLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'kind', 'message')
    list_filter = ('kind',)


@admin.register(SyncQueue)
class SyncQueueAdmin(admin.ModelAdmin):
    list_display = ('object_type', 'local_id', 'synced', 'attempts', 'created_at')
    list_filter = ('object_type', 'synced')


@admin.register(ReplicaPending)
class ReplicaPendingAdmin(admin.ModelAdmin):
    """Changes from the other server that are waiting for a parent row, or that failed."""
    list_display = ('created_at', 'model_label', 'op', 'failed', 'attempts', 'last_error')
    list_filter = ('failed', 'model_label')


@admin.register(ChangeLog)
class ChangeLogAdmin(admin.ModelAdmin):
    """This server's changes still waiting to be read by the other server."""
    list_display = ('id', 'created_at', 'model_label', 'op')
    list_filter = ('model_label', 'op')


@admin.register(SyncObject)
class SyncObjectAdmin(admin.ModelAdmin):
    list_display = ('model_label', 'local_pk', 'sync_uuid', 'deleted', 'stamp')
    list_filter = ('model_label', 'deleted')
