from django.conf import settings
from django.db import models

class Lab(models.Model):
    name = models.CharField(max_length=100)
    location = models.CharField(max_length=200, blank=True)
    opening_time = models.TimeField(
        default='07:00',
        
    )
    closing_time = models.TimeField(
        default='21:00',

    )
    # Comma-separated day keys ('mon,tue,...', Monday→Sunday order) the lab
    # operates on — see labs/operating_schedule.py, the one place that
    # decides whether a lab is open. The model default is every day so a lab
    # that was never given a schedule (pre-existing rows, a lab replicated
    # from an older server, a lab created in code) keeps its old behaviour
    # and is never silently closed. The Add Laboratory form pre-selects
    # Monday–Friday for new labs (operating_schedule.DEFAULT_NEW_LAB_DAYS).
    operating_days = models.CharField(
        max_length=50,
        default='mon,tue,wed,thu,fri,sat,sun',
        blank=True,
        help_text='Days the laboratory is open, e.g. "mon,tue,wed,thu,fri".',
    )

    def __str__(self):
        return self.name

    @property
    def operating_day_keys(self):
        from labs.operating_schedule import parse_days
        return parse_days(self.operating_days)

    @property
    def operating_days_label(self):
        from labs.operating_schedule import operating_days_label
        return operating_days_label(self)

    @property
    def schedule_label(self):
        from labs.operating_schedule import schedule_label
        return schedule_label(self)

    def is_operating_day(self, day):
        from labs.operating_schedule import is_operating_day
        return is_operating_day(self, day)

    def is_open(self, when=None):
        from labs.operating_schedule import is_lab_open
        return is_lab_open(self, when)


class PCQuerySet(models.QuerySet):
    def active(self):
        """PCs in service: the only ones counted, reserved or logged into."""
        return self.filter(lifecycle='active')

    def not_active(self):
        return self.exclude(lifecycle='active')


class PC(models.Model):
    # Lifecycle (labs.pc_lifecycle): staff decision, never set by monitoring.
    # Inactive = temporarily out of service (equipment stays linked);
    # Retired = permanently out of service (equipment was unlinked).
    # Both are hidden from PC Power Status counts and excluded from
    # allocation, check-in and walk-in capacity (labs.pc_state.usable).
    LIFECYCLE = [
        ('active', 'Active'),
        ('inactive', 'Inactive'),
        ('retired', 'Retired'),
    ]
    # AUTOMATIC status only: set by pings, the PC agent and sessions (Phase 4).
    # "Under maintenance" / "Has issue" are the manual PC Condition below.
    STATUS = [
        ('online', 'Available'),
        ('offline', 'Offline'),
        ('in_use', 'In Use'),
    ]
    CONDITION = [
        ('maintenance', 'Under maintenance'),
        ('issue', 'Has issue'),
    ]
    # What a filter / count / report shows for a PC: its condition if it has
    # one, otherwise its automatic status (labs.pc_state).
    DISPLAY_STATES = [
        ('online', 'Available'),
        ('in_use', 'In Use'),
        ('offline', 'Offline'),
        ('maintenance', 'Under Maintenance'),
        ('issue', 'Has Issue'),
    ]
    lab = models.ForeignKey(Lab, on_delete=models.CASCADE, related_name='pcs')
    pc_id = models.CharField(max_length=10)
    ip_address = models.GenericIPAddressField(
        null=True, blank=True,
        help_text='Used to actually check whether this PC is reachable on the network.'
    )
    status = models.CharField(max_length=11, choices=STATUS, default='offline')
    last_active = models.DateTimeField(null=True, blank=True)
    current_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='pcs_in_use',
        help_text="The student currently signed in on this PC, set when they unlock it with their Student ID and password. Cleared once the PC goes offline or is reassigned.",
    )
    current_session = models.ForeignKey(
        'scheduling.Session',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
        help_text="The reservation that most recently unlocked this PC. Used to auto re-lock the PC once that reservation's end_time passes, and cleared whenever the PC is locked again (by time running out or a manual lock).",
    )
    current_guest_name = models.CharField(
        max_length=150, blank=True, default='',
        help_text="Full name of the walk-in guest currently using this PC via Manual Unlock, when there is no registered account (current_user stays null for guests). Cleared whenever the PC is locked again.",
    )
    manual_access_expires_at = models.DateTimeField(
        null=True, blank=True, db_index=True,
        help_text='Edge local override/guest access expiry. Null for normal reservation login.',
    )
    current_login_via_override = models.BooleanField(
        default=False,
        help_text=(
            "True if the current session started via an Admin/In-Charge "
            "Override Check-In (see OverrideCheckInView) rather than a "
            "normal student unlock or a Manual Unlock guest walk-in. Set "
            "at grant time on every login/unlock path, then copied onto "
            "each PCActivityLog sample taken while this session is active "
            "so the PC Activity Log's Search/User filter can distinguish "
            "'Override' sessions after the fact."
        ),
    )
    # ---- Manual PC Condition (Phase 4): set by staff, never by a heartbeat,
    # ping or session. Cleared only by "Return to service".
    condition = models.CharField(max_length=12, choices=CONDITION, blank=True, default='')
    condition_reason = models.TextField(blank=True, default='')
    condition_set_at = models.DateTimeField(null=True, blank=True)
    condition_set_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    # Local links to the records the condition was set with (not replicated).
    condition_issue = models.ForeignKey(
        'issues.Issue', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    condition_maintenance = models.ForeignKey(
        'labs.MaintenanceLog', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    lifecycle = models.CharField(max_length=10, choices=LIFECYCLE, default='active', db_index=True)
    lifecycle_changed_at = models.DateTimeField(null=True, blank=True)
    lifecycle_changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    lifecycle_reason = models.CharField(max_length=255, blank=True, default='')

    objects = PCQuerySet.as_manager()

    def __str__(self):
        return self.pc_id

    @property
    def is_active_pc(self):
        return self.lifecycle == 'active'

    @property
    def lifecycle_badge(self):
        """'' for an active PC, else 'Inactive' / 'Retired' (shown next to its name)."""
        return '' if self.lifecycle == 'active' else self.get_lifecycle_display()

    @property
    def label(self):
        """The PC's name for records and exports: 'PC 01', or 'PC 01 (Retired)'."""
        badge = self.lifecycle_badge
        return f'{self.pc_id} ({badge})' if badge else self.pc_id

    @property
    def display_state(self):
        return self.condition or self.status

    @property
    def is_online(self):
        return self.status in ('online', 'in_use')


class PCActivityLog(models.Model):
    """A single 'what was on screen' sample reported by the lab_pc_agent
    while a PC is unlocked — the active window's title bar text, captured
    every few seconds (see agent_config.json 'activity_report_interval_seconds').

    For browsers this is normally 'Page Title - Browser Name', which used to
    be the closest thing to 'which website' this system tracked. The agent
    can now optionally also read the address bar's URL via Windows UI
    Automation (see lab_pc_agent's uiautomation dependency) for reliable
    site identification — some single-page apps (e.g. ChatGPT) never put
    their own name in the title, only the current conversation/document
    name, so title text alone can't tell them apart from "some other site".
    Still never reads page HTML, form contents, or keystrokes.
    """
    pc = models.ForeignKey(PC, on_delete=models.CASCADE, related_name='activity_logs')
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='pc_activity_logs',
        help_text="Whoever pc.current_user was at the moment this sample was taken.",
    )
    guest_name = models.CharField(
        max_length=150, blank=True, default='',
        help_text=(
            "Whoever pc.current_guest_name was at the moment this sample was "
            "taken, for a Manual Unlock walk-in guest — there is no registered "
            "account to attach via `student` for these, since Manual Unlock "
            "access is never tied to a verified login. Blank for normal "
            "logged-in/override sessions."
        ),
    )
    session = models.ForeignKey(
        'scheduling.Session',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
        help_text="Whichever reservation pc.current_session was at the moment this sample was taken.",
    )
    window_title = models.CharField(
        max_length=500, blank=True,
        help_text="The active/foreground window's title bar text at the moment of capture.",
    )
    via_override = models.BooleanField(
        default=False,
        help_text="Copied from pc.current_login_via_override at capture time — True if this sample belongs to a session that started via an Admin/In-Charge Override Check-In.",
    )
    page_url = models.CharField(
        max_length=500, blank=True, default='',
        help_text=(
            "The browser address bar's URL at the moment of capture, when the "
            "agent could read it (requires the UI Automation dependency on the "
            "PC — older/unsupported agents leave this blank and site detection "
            "falls back to guessing from window_title)."
        ),
    )
    captured_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-captured_at']
        indexes = [
            models.Index(fields=['pc', '-captured_at']),
            models.Index(fields=['student', '-captured_at']),
        ]

    def __str__(self):
        return f'{self.pc.pc_id} — {self.window_title[:40]}'


class InventoryItem(models.Model):
    """One equipment record. Tracked types (system unit, monitor, keyboard,
    mouse, UPS, printer, projector, network device; see labs.asset_types)
    are one physical asset each with its own asset tag; bulk items (cables,
    extension cords, ...) keep a quantity.

    Condition (physical) and lifecycle status are separate: an item can be
    Fair and In service, or Good and Missing. "Under maintenance" is a
    status, not a condition."""
    CONDITION = [
        ('good', 'Good'),
        ('fair', 'Fair'),
        ('damaged', 'Damaged'),
    ]
    STATUS = [
        ('in_service', 'In service'),
        ('has_issue', 'Has issue'),
        ('under_maintenance', 'Under maintenance'),
        ('missing', 'Missing'),
        ('for_disposal', 'For disposal'),
        ('retired', 'Retired'),
        ('disposed', 'Disposed'),
    ]
    # Out of use for good: not counted as active assets, never assignable.
    INACTIVE_STATUSES = ('retired', 'disposed')
    # Values used before the Phase 1 inventory update (a peer server on the
    # old version may still send them; see cloud_sync.replica).
    LEGACY_CONDITION = {'needs_check': 'fair', 'faulty': 'damaged'}
    LEGACY_STATUS = {'operational': 'in_service', 'under_repair': 'under_maintenance'}

    name = models.CharField(max_length=200)
    category = models.CharField(max_length=100)
    quantity = models.PositiveIntegerField()
    condition = models.CharField(max_length=20, choices=CONDITION)
    status = models.CharField(max_length=20, choices=STATUS, default='in_service')
    lab = models.ForeignKey(Lab, on_delete=models.CASCADE)
    last_checked = models.DateField(null=True, blank=True)
    # --- identification (Phase 1). Empty for existing rows until filled in.
    asset_type = models.CharField(
        max_length=20, blank=True, default='',
        choices=[('system_unit', 'System unit'), ('monitor', 'Monitor'), ('keyboard', 'Keyboard'),
                 ('mouse', 'Mouse'), ('ups', 'UPS'), ('printer', 'Printer'), ('projector', 'Projector'),
                 ('network_device', 'Network device'), ('other', 'Other / bulk item')],
        help_text='Tracked types are one asset each (own asset tag, quantity 1); "Other / bulk" keeps a quantity.',
    )
    asset_tag = models.CharField(
        max_length=50, unique=True, null=True, blank=True,
        help_text='Property / asset tag. Unique; required for tracked equipment added from now on.',
    )
    brand = models.CharField(max_length=100, blank=True, default='')
    model_name = models.CharField('model', max_length=100, blank=True, default='')
    serial_number = models.CharField(max_length=100, blank=True, default='')
    date_received = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True, default='')
    # --- assignment (Phase 1): linked to the PC by its id, never by name.
    assigned_pc = models.ForeignKey(
        'PC', null=True, blank=True, on_delete=models.SET_NULL, related_name='assets',
        help_text='Workstation this equipment belongs to (must be in the same laboratory).',
    )
    custodian = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='custodian_of_assets', help_text='Person responsible (usually the Lab In-Charge).',
    )
    # Set for items that were "Needs Check" before the Phase 1 update (now
    # Fair): they still need a physical inspection. Cleared by an inspection.
    needs_inspection = models.BooleanField(default=False)
    # Retired Equipment -> "Remove Selected": hides a retired record that
    # already has a recorded replacement from that list only. The record,
    # its retirement details, maintenance, replacement links and workstation
    # history stay; exports and PC restriction rules ignore this flag.
    retired_list_hidden = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)
    # Traceability for retirement specifically (not just "last updated") —
    # set automatically by inventory_status_update() the moment status
    # flips to 'retired', cleared if it's ever un-retired. Lets a Retired
    # item's detail page/audit trail show who pulled it and why, instead of
    # a bare status pill with no history behind it.
    retired_at = models.DateTimeField(null=True, blank=True)
    retired_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='retired_inventory_items'
    )
    retirement_reason = models.CharField(max_length=255, blank=True, default='')

    def __str__(self):
        return f'{self.name} ({self.asset_tag})' if self.asset_tag else self.name

    @property
    def is_tracked(self):
        from labs.asset_types import is_tracked
        return is_tracked(self.asset_type)

    @property
    def is_active(self):
        return self.status not in self.INACTIVE_STATUSES

    @property
    def is_serviceable(self):
        """In service and usable (Good or Fair)."""
        return self.status == 'in_service' and self.condition in ('good', 'fair')

    @property
    def type_label(self):
        """Equipment type, or the typed category when no type is set."""
        return self.get_asset_type_display() if self.asset_type else self.category


class AssetInspection(models.Model):
    """One physical inspection of one asset: was it found where it should be,
    and in what condition. History is kept (never edited or deleted from the
    app). Not located -> the asset becomes Missing with a linked discrepancy
    report (issues.Issue). An agent being offline never creates one of these:
    only a person who looked records an inspection."""
    asset = models.ForeignKey(InventoryItem, on_delete=models.CASCADE, related_name='inspections')
    inspected_on = models.DateField()
    inspector = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='asset_inspections',
    )
    located = models.BooleanField(help_text='Physically found at its recorded location.')
    observed_condition = models.CharField(max_length=20, choices=InventoryItem.CONDITION, blank=True, default='')
    findings = models.TextField(blank=True, default='', help_text='Findings / discrepancies.')
    # what the inspection changed on the asset (for history)
    previous_status = models.CharField(max_length=20, blank=True, default='')
    resulting_status = models.CharField(max_length=20, blank=True, default='')
    previous_condition = models.CharField(max_length=20, blank=True, default='')
    discrepancy_issue = models.ForeignKey(
        'issues.Issue', null=True, blank=True, on_delete=models.SET_NULL, related_name='inspections',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-inspected_on', '-created_at']

    def __str__(self):
        return f'{self.asset} inspected {self.inspected_on}'


class AssetMovement(models.Model):
    """Assignment history: a transfer (lab / workstation change) or one half
    of a replacement. A replacement writes two rows: the old asset
    ('replaced', related_asset = the new one) and the new asset
    ('replacement', related_asset = the old one). Neither asset's identity
    is ever changed; each keeps its own history."""
    KIND = [
        ('transfer', 'Transfer'),
        ('replaced', 'Replaced (taken out)'),
        ('replacement', 'Replacement (put in)'),
    ]
    asset = models.ForeignKey(InventoryItem, on_delete=models.CASCADE, related_name='movements')
    kind = models.CharField(max_length=12, choices=KIND)
    moved_on = models.DateField()
    from_lab = models.ForeignKey(Lab, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    from_pc = models.ForeignKey(PC, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    to_lab = models.ForeignKey(Lab, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    to_pc = models.ForeignKey(PC, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    related_asset = models.ForeignKey(
        InventoryItem, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    reason = models.TextField()
    # the asset's state after this step (a replaced asset's resulting status/condition)
    resulting_status = models.CharField(max_length=20, blank=True, default='')
    resulting_condition = models.CharField(max_length=20, blank=True, default='')
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='asset_movements',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-moved_on', '-created_at']

    def __str__(self):
        return f'{self.get_kind_display()}: {self.asset} ({self.moved_on})'

    @property
    def resulting_status_label(self):
        return dict(InventoryItem.STATUS).get(self.resulting_status, self.resulting_status)


class MaintenanceLog(models.Model):
    """Maintenance of one asset. Scheduled (planned date) -> Started (the
    asset goes Under maintenance) -> Completed with an OUTCOME. Completing
    never assumes the item is serviceable: only "Fixed" (with the condition
    after repair) puts it back In service. completion_notes = work performed."""
    OUTCOME = [
        ('fixed', 'Fixed'),
        ('not_fixed', 'Not fixed'),
        ('replaced', 'Replaced'),
        ('for_disposal', 'For disposal'),
    ]
    # Empty only for a record about a whole workstation (PC Condition with no equipment linked: the
    # maintenance is then recorded against the PC itself).
    equipment = models.ForeignKey(InventoryItem, on_delete=models.CASCADE, related_name='maintenance_logs',
                                  null=True, blank=True)
    pc = models.ForeignKey(
        PC, null=True, blank=True, on_delete=models.SET_NULL, related_name='maintenance_logs',
        help_text='The workstation this maintenance concerns (PC Condition).',
    )
    maintenance_date = models.DateField()
    # --- Phase 3: the problem, the related report, start / outcome
    issue = models.ForeignKey(
        'issues.Issue', null=True, blank=True, on_delete=models.SET_NULL, related_name='maintenance_logs',
        help_text='The report this maintenance answers, if any.',
    )
    problem = models.TextField(blank=True, default='')
    started_on = models.DateField(null=True, blank=True)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    outcome = models.CharField(max_length=15, choices=OUTCOME, blank=True, default='')
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    assigned_technician = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='maintenance_tasks'
    )
    notes = models.TextField(blank=True)
    completed = models.BooleanField(default=False)
    completion_notes = models.TextField(blank=True)
    # Hide from the admin Maintenance Logs list without erasing repair history.
    maintenance_list_hidden = models.BooleanField(default=False, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-maintenance_date']

    def __str__(self):
        return f'{self.subject_name} — {self.maintenance_date}'

    def _has(self, name):
        # set by id, or an (unsaved) object attached, as in email previews
        return bool(getattr(self, f'{name}_id')) or name in self._state.fields_cache

    @property
    def subject_name(self):
        if self._has('equipment') and self.equipment is not None:
            return self.equipment.name
        if self._has('pc') and self.pc is not None:
            return f'{self.pc.pc_id} (no equipment linked)'
        return 'Maintenance'

    @property
    def lab(self):
        if self._has('equipment') and self.equipment is not None:
            return self.equipment.lab
        return self.pc.lab if self._has('pc') and self.pc is not None else None

    @property
    def state(self):
        """scheduled / in_progress / completed"""
        if self.completed:
            return 'completed'
        return 'in_progress' if self.started_on else 'scheduled'

    @property
    def state_label(self):
        return {'scheduled': 'Scheduled', 'in_progress': 'In progress', 'completed': 'Completed'}[self.state]


class EquipmentIssue(models.Model):
    STATUS = [
        ('open', 'Open'),
        ('resolved', 'Resolved'),
    ]
    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name='equipment_issues_reported'
    )
    equipment = models.ForeignKey(InventoryItem, on_delete=models.CASCADE, related_name='issues')
    description = models.TextField()
    date_reported = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, choices=STATUS, default='open')
    resolution_notes = models.TextField(blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-date_reported']

    def __str__(self):
        return f'{self.equipment.name} — {self.get_status_display()}'


class ReportLog(models.Model):
    """One row per PDF/Excel report a user has generated from the Reporting
    & Analytics page. Purely a history/audit trail — the export itself is
    still built on the fly from live data, this just remembers that it
    happened (and with which filters) so 'Recent Generated Reports' has
    something real to show, and the same file can be re-downloaded with
    the original filters intact.
    """
    REPORT_TYPES = [
        ('lab_utilization', 'Lab Utilization Report'),
        ('equipment_status', 'Equipment Status Report'),
        ('instructor_usage', 'Instructor Usage Report'),
        ('attendance', 'Attendance Report'),
        ('maintenance', 'Maintenance Report'),
    ]
    FORMAT_CHOICES = [('pdf', 'PDF'), ('excel', 'Excel')]

    report_type = models.CharField(max_length=30, choices=REPORT_TYPES)
    format = models.CharField(max_length=10, choices=FORMAT_CHOICES, default='pdf')
    generated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='generated_reports'
    )
    # Which lab this report was scoped to at the time it was generated.
    # Null means "all labs" (an admin generating an unfiltered report).
    lab = models.ForeignKey(Lab, null=True, blank=True, on_delete=models.SET_NULL)
    # The raw querystring used (date_from/date_to/lab/instructor/etc.) so the
    # download link can reproduce the exact same filtered report.
    params = models.CharField(max_length=255, blank=True, default='')
    generated_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-generated_at']

    def __str__(self):
        return f'{self.get_report_type_display()} ({self.format}) — {self.generated_at:%Y-%m-%d %H:%M}'

    @property
    def export_url_name(self):
        return f'report_{self.report_type}_export'

    @property
    def filename(self):
        ext = 'xlsx' if self.format == 'excel' else 'pdf'
        return f'{self.report_type}_report.{ext}'