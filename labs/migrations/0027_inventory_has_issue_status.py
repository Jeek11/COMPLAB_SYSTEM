"""Inventory can show Has issue for a PC Condition affected item.

The existing PC issue and equipment physical condition remain separate.
No inventory rows are rewritten by this migration.
"""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('labs', '0026_pc_condition_data')]

    operations = [
        migrations.AlterField(
            model_name='inventoryitem',
            name='status',
            field=models.CharField(
                max_length=20, default='in_service', choices=[
                    ('in_service', 'In service'), ('has_issue', 'Has issue'),
                    ('under_maintenance', 'Under maintenance'), ('missing', 'Missing'),
                    ('for_disposal', 'For disposal'), ('retired', 'Retired'),
                    ('disposed', 'Disposed'),
                ],
            ),
        ),
    ]
