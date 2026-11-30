from django.urls import path
from . import views
from . import reports
from . import retired_list
from . import maintenance_log_actions
from . import retired_equipment_export
from . import pc_history_export

urlpatterns = [
    path('pc-login/', views.ReservationPCLoginView.as_view(), name='pc_login'),
    path('api/pc-agent-login/', views.pc_agent_login_api, name='pc_agent_login_api'),
    path('api/pc-agent-heartbeat/', views.pc_agent_heartbeat_api, name='pc_agent_heartbeat_api'),
    path('api/pc-agent-events/', views.pc_agent_events_api, name='pc_agent_events_api'),
    path('api/pc-agent-info/', views.pc_agent_info_api, name='pc_agent_info_api'),
    path('api/pc-agent-activity/', views.pc_agent_activity_api, name='pc_agent_activity_api'),
    # These two views already existed in views.py but were never routed here —
    # every call the agent made to them (notify_end_session_sync /
    # submit_logout_in_background, both in lab_pc_agent/agent.py) was
    # silently 404ing. Net effect: pc.current_user/current_session were
    # never cleared when a session ended normally, so a PC kept showing
    # the PREVIOUS student as "current user" indefinitely — which then
    # caused pc_agent_activity_api to mis-attribute any later activity
    # (e.g. during a manual/remote unlock with no new login) to that
    # stale, no-longer-accurate student instead of skipping it.
    path('api/pc-agent-end-session/', views.pc_agent_end_session_api, name='pc_agent_end_session_api'),
    path('api/pc-agent-logout/', views.pc_agent_logout_api, name='pc_agent_logout_api'),
    # Called from lab_pc_agent/manual_unlock.html (the offline emergency
    # tool) once it can reach the server, to record a guest unlock that may
    # have happened while the server was down. See manual_unlock_log_api
    # for details.
    path('api/manual-unlock-log/', views.manual_unlock_log_api, name='manual_unlock_log_api'),
    path('', views.AdminDashboardView.as_view(), name='admin_dashboard'),
    path('pc-status/', views.PCStatusView.as_view(), name='pc_status'),
    path('pc-status/api/', views.pc_status_api, name='pc_status_api'),
    path('pc-status/refresh/', views.refresh_pc_status_view, name='pc_status_refresh'),
    path('pc-status/<int:pk>/force-release/', views.pc_force_release, name='pc_force_release'),
    path('pc-status/<int:pk>/equipment/', views.pc_linked_equipment, name='pc_linked_equipment'),
    path('pc-status/<int:pk>/shutdown/', views.pc_shutdown, name='pc_shutdown'),
    path('pc-status/<int:pk>/restart/', views.pc_restart, name='pc_restart'),
    path('pc-status/<int:pk>/lock/', views.pc_lock, name='pc_lock'),
    path('pc-status/bulk-power/', views.pc_bulk_power_action, name='pc_bulk_power_action'),
    path('pc-status/export/', reports.export_pc_status_report, name='pc_status_export'),
    path('pc-status/override-checkin/', views.OverrideCheckInView.as_view(), name='override_checkin'),
    path('pc-status/manual-unlock/', views.ManualUnlockView.as_view(), name='manual_unlock'),
    path('pc-activity/', views.PCActivityLogView.as_view(), name='pc_activity_log'),
    path('pc-activity/export/', views.export_pc_activity_log, name='export_pc_activity_log'),
    path('pc-activity/history/export/', pc_history_export.export_pc_session_history, name='export_pc_session_history'),
    path('pc-activity/delete/', views.delete_pc_activity_log, name='delete_pc_activity_log'),
    path('inventory/retired/export/', retired_equipment_export.export_retired_equipment, name='inventory_retired_export'),
    path('inventory/retired/', views.RetiredEquipmentView.as_view(), name='inventory_retired'),
    path('inventory/retired/remove/', retired_list.remove_retired_from_list, name='inventory_retired_remove'),
    path('inventory/', views.InventoryView.as_view(), name='inventory'),
    path('inventory/add/', views.InventoryCreateView.as_view(), name='inventory_create'),
    path('inventory/<int:pk>/edit/', views.InventoryUpdateView.as_view(), name='inventory_update'),
    path('inventory/<int:pk>/delete/', views.InventoryDeleteView.as_view(), name='inventory_delete'),
    path('inventory/bulk-delete/', views.inventory_bulk_delete, name='inventory_bulk_delete'),
    path('inventory/export/', views.inventory_export, name='inventory_export'),
    path('inventory/checklist/', views.InspectionChecklistView.as_view(), name='inventory_checklist'),
    path('inventory/<int:pk>/inspect/', views.AssetInspectionView.as_view(), name='inventory_inspect'),
    path('inventory/<int:pk>/transfer/', views.AssetTransferView.as_view(), name='inventory_transfer'),
    path('analytics/', views.AnalyticsView.as_view(), name='analytics'),
    path('analytics/export/', reports.export_analytics_overview, name='analytics_export'),
    path('alerts/', views.AlertsView.as_view(), name='alerts'),
    path('equipment/', views.EquipmentView.as_view(), name='lab_equipment'),

    path('manage/', views.LabListView.as_view(), name='lab_list'),
    path('manage/add/', views.LabCreateView.as_view(), name='lab_create'),
    path('manage/<int:pk>/edit/', views.LabUpdateView.as_view(), name='lab_update'),
    path('manage/<int:pk>/delete/', views.LabDeleteView.as_view(), name='lab_delete'),

    path('manage/pc/add/', views.PCCreateView.as_view(), name='pc_create'),
    path('manage/pc/import/', views.PCImportView.as_view(), name='pc_import'),
    path('manage/pc/import/template/', views.pc_import_template, name='pc_import_template'),
    path('manage/pc/<int:pk>/edit/', views.PCEditView.as_view(), name='pc_edit'),
    path('manage/pc/<int:pk>/delete/', views.pc_lifecycle_action, {'action': 'delete'}, name='pc_delete'),
    path('pc-status/<int:pk>/lifecycle/<str:action>/', views.pc_lifecycle_action, name='pc_lifecycle'),
    path('pc-status/bulk-lifecycle/', views.pc_bulk_lifecycle, name='pc_bulk_lifecycle'),

    path('inventory/<int:pk>/', views.InventoryDetailView.as_view(), name='inventory_detail'),
    path('inventory/status/', views.InventoryStatusListView.as_view(), name='inventory_status_list'),
    path('inventory/<int:pk>/status/', views.inventory_status_update, name='inventory_status_update'),
    path('inventory/<int:pk>/retire/', views.inventory_retire, name='inventory_retire'),
    path('inventory/replacement-candidates/', views.inventory_replacement_candidates, name='inventory_replacement_candidates'),

    path('maintenance/', views.MaintenanceLogListView.as_view(), name='maintenance_logs'),
    path('maintenance/export/', maintenance_log_actions.maintenance_logs_export, name='maintenance_logs_export'),
    path('maintenance/<int:pk>/delete/', maintenance_log_actions.maintenance_log_delete, name='maintenance_log_delete'),
    path('maintenance/bulk-delete/', maintenance_log_actions.maintenance_logs_bulk_delete, name='maintenance_logs_bulk_delete'),
    path('maintenance/bulk-remove/', maintenance_log_actions.maintenance_logs_bulk_remove, name='maintenance_logs_bulk_remove'),
    path('maintenance/schedule/', views.MaintenanceScheduleCreateView.as_view(), name='maintenance_schedule'),
    path('maintenance/<int:pk>/complete/', views.maintenance_complete, name='maintenance_complete'),
    path('maintenance/<int:pk>/start/', views.maintenance_start, name='maintenance_start'),

    path('repair-history/', views.RepairHistoryView.as_view(), name='repair_history'),

    path('equipment-issues/', views.equipment_issues_redirect, name='equipment_issues'),
    path('equipment-issues/report/', views.equipment_issue_report, name='equipment_issue_report'),
    path('equipment-issues/<int:pk>/', views.EquipmentIssueDetailView.as_view(), name='equipment_issue_detail'),
    path('equipment-issues/<int:pk>/resolve/', views.equipment_issue_resolve, name='equipment_issue_resolve'),

    # reporting & analytics
    path('reports/lab-utilization/', reports.LabUtilizationReportView.as_view(), name='report_lab_utilization'),
    path('reports/lab-utilization/export/', reports.export_lab_utilization, name='report_lab_utilization_export'),
    path('reports/equipment-status/', reports.EquipmentStatusReportView.as_view(), name='report_equipment_status'),
    path('reports/equipment-status/export/', reports.export_equipment_status, name='report_equipment_status_export'),
    path('reports/instructor-usage/', reports.InstructorUsageReportView.as_view(), name='report_instructor_usage'),
    path('reports/instructor-usage/export/', reports.export_instructor_usage, name='report_instructor_usage_export'),
    path('reports/attendance/', reports.AttendanceReportView.as_view(), name='report_attendance'),
    path('reports/attendance/export/', reports.export_attendance, name='report_attendance_export'),
    path('reports/maintenance/', reports.MaintenanceReportView.as_view(), name='report_maintenance'),
    path('reports/maintenance/export/', reports.export_maintenance, name='report_maintenance_export'),
]