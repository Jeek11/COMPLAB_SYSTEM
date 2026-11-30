from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('scheduling', '0021_alter_sessionrequest_requester_type')]

    operations = [
        migrations.AddField(
            model_name='session',
            name='pcs_originally_requested',
            field=models.PositiveIntegerField(default=0, help_text='PCs requested before a partial grant; pcs_requested is the actual granted number.'),
        ),
        migrations.CreateModel(
            name='SessionPCAllocation',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('session', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='pc_allocations', to='scheduling.session')),
                ('pc', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='session_allocations', to='labs.pc')),
            ],
        ),
        migrations.AddConstraint(
            model_name='sessionpcallocation',
            constraint=models.UniqueConstraint(fields=('session', 'pc'), name='unique_session_pc_reservation'),
        ),
    ]
