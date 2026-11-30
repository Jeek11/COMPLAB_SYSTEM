from django.urls import path
from . import views

urlpatterns = [
    path('', views.IssuesView.as_view(), name='issues'),
    path('add/', views.IssueCreateView.as_view(), name='issue_create'),
    path('mine/', views.MyIssuesView.as_view(), name='my_issues'),
    path('mine/delete/', views.my_issues_bulk_delete, name='my_issues_bulk_delete'),
    path('mine/<int:pk>/', views.MyIssueDetailView.as_view(), name='my_issue_detail'),
    path('mine/<int:pk>/delete/', views.my_issue_delete, name='my_issue_delete'),
    # assigned instructor only (staff URLs below stay Admin / In-Charge only)
    path('mine/<int:pk>/update/', views.MyIssueUpdateView.as_view(), name='my_issue_update'),
    path('mine/<int:pk>/resolve/', views.my_issue_resolve, name='my_issue_resolve'),
    path('equipment/', views.EquipmentView.as_view(), name='equipment'),
    path('<int:pk>/', views.IssueDetailView.as_view(), name='issue_detail'),
    path('<int:pk>/edit/', views.IssueUpdateView.as_view(), name='issue_update'),
    path('<int:pk>/assign/', views.issue_assign, name='issue_assign'),
    path('<int:pk>/resolve/', views.issue_resolve, name='issue_resolve'),
    path('<int:pk>/confirm/', views.issue_confirm, name='issue_confirm'),
    path('<int:pk>/reject/', views.issue_reject, name='issue_reject'),
    path('<int:pk>/block/', views.issue_block_toggle, name='issue_block_toggle'),
    # Archive / Restore (Admin + In-Charge in scope), permanent Delete (Admin only)
    path('<int:pk>/archive/', views.issue_archive, name='issue_archive'),
    path('<int:pk>/restore/', views.issue_restore, name='issue_restore'),
    path('<int:pk>/delete/', views.issue_delete, name='issue_delete'),
    path('archive/', views.issues_bulk_archive, name='issues_bulk_archive'),
    path('delete/', views.issues_bulk_delete, name='issues_bulk_delete'),
    # Excel / PDF of the current list
    path('export/', views.issues_export, name='issues_export'),
    path('mine/export/', views.my_issues_export, name='my_issues_export'),
]
