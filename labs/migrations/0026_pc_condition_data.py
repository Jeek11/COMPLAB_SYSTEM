"""Phase 4 data: PC.status keeps only the automatic values.

Forward (approved mapping, docs/phase4_pc_condition_plan.md):
  status maintenance -> condition maintenance, status offline (the next ping
                        sets the real value), reason "Set before the PC
                        Condition update"
  status issue       -> condition issue, status offline
  online / offline / in_use rows are not touched.
  Open issues that name a PC -> blocks_pc_use = True (they already blocked
  that PC); resolved issues are not touched.
No row is deleted; no inventory or maintenance record is created.

Reverse: condition -> status again (maintenance / issue). The condition
fields and blocks_pc_use are then removed by reversing 0025 / issues 0015.
"""
from django.db import migrations
from django.utils import timezone

LEGACY_REASON = 'Set before the PC Condition update'


def forward(apps, schema_editor):
    PC = apps.get_model('labs', 'PC')
    Issue = apps.get_model('issues', 'Issue')
    now = timezone.now()
    for value in ('maintenance', 'issue'):
        PC.objects.filter(status=value).update(
            condition=value, status='offline', condition_reason=LEGACY_REASON, condition_set_at=now)
    Issue.objects.exclude(status='resolved').filter(pc__isnull=False).update(blocks_pc_use=True)


def backward(apps, schema_editor):
    PC = apps.get_model('labs', 'PC')
    for value in ('maintenance', 'issue'):
        PC.objects.filter(condition=value).update(
            status=value, condition='', condition_reason='', condition_set_at=None,
            condition_set_by=None, condition_issue=None, condition_maintenance=None)


class Migration(migrations.Migration):

    dependencies = [
        ('labs', '0025_pc_condition'),
        ('issues', '0015_issue_blocks_pc_use'),
    ]

    operations = [
        migrations.RunPython(forward, backward),
    ]
