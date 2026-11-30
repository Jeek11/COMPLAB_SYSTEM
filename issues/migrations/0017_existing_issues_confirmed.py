"""Existing issues were already official before the review step existed.

Mapping (status is NOT changed):
  open / assigned / in_progress / resolved  -> stay as they are (= Confirmed)
  confirmed_at   <- created_at   (confirmed_by stays empty: not recorded then)
  issue_kind     <- 'equipment' if linked to Inventory equipment or a PC,
                    otherwise 'general'
No issue becomes Pending or Rejected. Reversible: the backward step leaves
the data alone (the fields are dropped by the schema migration's reverse).
"""
from django.db import migrations
from django.db.models import F, Q


def mark_existing_confirmed(apps, schema_editor):
    Issue = apps.get_model('issues', 'Issue')
    Issue.objects.filter(confirmed_at__isnull=True).exclude(status__in=('pending', 'rejected')).update(
        confirmed_at=F('created_at'))
    Issue.objects.filter(asset__isnull=True, pc__isnull=True).update(issue_kind='general')
    Issue.objects.filter(Q(asset__isnull=False) | Q(pc__isnull=False)).update(issue_kind='equipment')


class Migration(migrations.Migration):

    dependencies = [
        ('issues', '0016_review_workflow'),
    ]

    operations = [
        migrations.RunPython(mark_existing_confirmed, migrations.RunPython.noop),
    ]
