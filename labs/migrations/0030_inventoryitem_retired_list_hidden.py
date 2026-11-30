from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('labs', '0029_lab_operating_days'),
    ]

    operations = [
        migrations.AddField(
            model_name='inventoryitem',
            name='retired_list_hidden',
            field=models.BooleanField(db_index=True, default=False),
        ),
    ]
