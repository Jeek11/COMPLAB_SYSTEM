from django.db import migrations, models


ALL_DAYS = 'mon,tue,wed,thu,fri,sat,sun'


def backfill_existing_labs(apps, schema_editor):
    """Every laboratory that already exists keeps its current behaviour —
    open all seven days — until an Admin changes it on Manage Labs. The
    AddField default already writes this value; this step only guarantees
    no existing row is left blank (i.e. silently closed)."""
    Lab = apps.get_model('labs', 'Lab')
    Lab.objects.filter(operating_days='').update(operating_days=ALL_DAYS)


class Migration(migrations.Migration):

    dependencies = [
        ('labs', '0028_maintenance_list_hidden'),
    ]

    operations = [
        migrations.AddField(
            model_name='lab',
            name='operating_days',
            field=models.CharField(
                blank=True, default=ALL_DAYS, max_length=50,
                help_text='Days the laboratory is open, e.g. "mon,tue,wed,thu,fri".',
            ),
        ),
        migrations.RunPython(backfill_existing_labs, migrations.RunPython.noop),
    ]
