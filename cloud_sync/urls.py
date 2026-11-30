from django.urls import path

from . import views

urlpatterns = [
    path('ping/', views.ping, name='cloud_sync_ping'),
    path('sync/pull/', views.pull, name='cloud_sync_pull'),
    path('sync/exchange/', views.exchange, name='cloud_sync_exchange'),
    path('sync/pcs/', views.push_pcs, name='cloud_sync_pcs'),
    path('sync/', views.push, name='cloud_sync_push'),
]
