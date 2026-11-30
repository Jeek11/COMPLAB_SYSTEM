from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('labs', '0019_inventoryitem_retirement_fields')]

    operations = [
        migrations.AddField(
            model_name='pc',
            name='manual_access_expires_at',
            field=models.DateTimeField(null=True, blank=True, db_index=True,
                                       help_text='Edge local override/guest access expiry. Null for normal reservation login.'),
        ),
    ]
