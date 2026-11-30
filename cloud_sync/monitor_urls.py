from django.urls import path

from . import monitor_views

urlpatterns = [
    path('', monitor_views.monitor, name='lab_monitor'),
]
