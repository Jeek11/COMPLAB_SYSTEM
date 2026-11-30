from django.db import models
from django.conf import settings

# Issue lifecycle. An Instructor's report starts "pending" (Pending
# confirmation) and only becomes an official issue once Admin / that lab's
# In-Charge confirms it ("open"); "rejected" never becomes official.
# ACTIVE_STATUSES is the ONE definition of "an official issue that is still
# open": every PC restriction, equipment status, indicator and count uses it
# (never `exclude(status='resolved')`, which would let pending/rejected reports
# leak in). See issues.test_issue_review.ActiveStatusesGuardTests.
ACTIVE_STATUSES = ('open', 'assigned', 'in_progress')
REVIEW_STATUSES = ('pending', 'rejected')        # not official issues


class IssueQuerySet(models.QuerySet):
    def active(self):
        """Official issues still open (Open / Assigned / In Progress)."""
        return self.filter(status__in=ACTIVE_STATUSES)

    def official(self):
        """Confirmed issues, open or resolved (no pending / rejected reports)."""
        return self.exclude(status__in=REVIEW_STATUSES)

    def pending(self):
        return self.filter(status='pending')


class Issue(models.Model):
    ACTIVE_STATUSES = ACTIVE_STATUSES
    REVIEW_STATUSES = REVIEW_STATUSES
    KIND = [
        ('equipment', 'Equipment'),          # a PC / its equipment (registered or typed in)
        ('general', 'General'),              # not equipment-related
    ]
    PC_USABLE_HINT = [('yes', 'Yes, still usable'), ('no', 'No, not usable')]
    TYPE = [
        ('hardware', 'Hardware Fault'),
        ('network', 'Network Drop'),
        ('software', 'Software Crash'),
        ('power', 'Power Issue'),
        ('peripheral', 'Peripheral/Accessory'),
        ('facility', 'Facility/Environment'),
        ('other', 'Other'),
    ]
    PRIORITY = [
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
    ]
    STATUS = [
        ('pending', 'Pending confirmation'),
        ('open', 'Open'),
        ('assigned', 'Assigned'),
        ('in_progress', 'In Progress'),
        ('resolved', 'Resolved'),
        ('rejected', 'Rejected'),
    ]
    pc = models.ForeignKey('labs.PC', on_delete=models.SET_NULL, null=True, blank=True)
    lab = models.ForeignKey('labs.Lab', on_delete=models.CASCADE)
    reported_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    assigned_technician = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='issues_assigned',
        help_text='Staff member (admin or lab in-charge) assigned to fix this issue.'
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    issue_type = models.CharField(max_length=20, choices=TYPE, default='other')
    priority = models.CharField(max_length=10, choices=PRIORITY, default='medium')
    status = models.CharField(max_length=15, choices=STATUS, default='open')
    hidden_by_reporter = models.BooleanField(
        default=False,
        help_text="Set when the reporter (an Instructor) deletes the report from their own 'My issue reports' list. The record itself is kept so Admin/Lab In-Charge still have it until they delete it.",
    )
    notes = models.TextField(blank=True)
    resolution_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    # Staff "Archive" (resolved issues only): hidden from the default Manage
    # issues list, still counted everywhere else. Cleared if it is reopened.
    archived_at = models.DateTimeField(null=True, blank=True)
    archived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='issues_archived',
    )

    # Optional link to the inventory asset the report is about (Phase 2:
    # missing-asset discrepancy reports; Phase 3: any equipment report).
    asset = models.ForeignKey(
        'labs.InventoryItem', on_delete=models.SET_NULL, null=True, blank=True, related_name='linked_issues',
    )
    # Phase 4: only an open issue that blocks use takes its PC out of use
    # (allocation, check-in, walk-in, Override, Manual Unlock). For an
    # Instructor's report the reviewer decides it on Confirm (default No).
    blocks_pc_use = models.BooleanField(
        default=False, help_text='Nobody can use the PC while this issue is open.',
    )

    # ---- Report review (Pending confirmation -> Open / Rejected) ----
    issue_kind = models.CharField(max_length=12, choices=KIND, default='equipment')
    # Equipment the reporter could not find in Inventory ("Not in the list"):
    # typed in, never added to Inventory by the report itself.
    reported_equipment_name = models.CharField(max_length=120, blank=True, default='')
    reported_equipment_category = models.CharField(max_length=20, blank=True, default='')
    # The reporter's non-binding answer to "Is the PC still usable?".
    pc_usable_hint = models.CharField(max_length=3, choices=PC_USABLE_HINT, blank=True, default='')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='issues_confirmed',
    )
    rejected_at = models.DateTimeField(null=True, blank=True)
    rejected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='issues_rejected',
    )
    rejection_reason = models.TextField(blank=True, default='')

    objects = IssueQuerySet.as_manager()

    @property
    def is_active(self):
        return self.status in ACTIVE_STATUSES

    @property
    def is_pending(self):
        return self.status == 'pending'

    @property
    def is_official(self):
        return self.status not in REVIEW_STATUSES

    @property
    def reported_equipment_category_label(self):
        """The typed-in category as people read it (Inventory's equipment types)."""
        if not self.reported_equipment_category:
            return ''
        from labs.models import InventoryItem
        return dict(InventoryItem._meta.get_field('asset_type').choices).get(
            self.reported_equipment_category, self.reported_equipment_category)

    @property
    def is_unregistered_equipment(self):
        """Typed-in equipment that is not (yet) linked to an Inventory item."""
        return self.issue_kind == 'equipment' and not self.asset_id and bool(self.reported_equipment_name)

    def save(self, *args, **kwargs):
        # Reopened by any path (Update issue, Assign, sync ...): no longer archived.
        if self.archived_at is not None and self.status != 'resolved':
            self.archived_at = None
            self.archived_by = None
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = set(update_fields) | {'archived_at', 'archived_by'}
        super().save(*args, **kwargs)

    def __str__(self):
        return self.title