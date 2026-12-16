from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('api', '0021_exception_handover_shift')]

    operations = [
        migrations.AddField(
            model_name='iceaoutboundevent',
            name='patient_key',
            field=models.CharField(blank=True, db_index=True, max_length=70, null=True),
        ),
        migrations.AddField(
            model_name='iceabridgerequest',
            name='patient_key',
            field=models.CharField(blank=True, db_index=True, max_length=70, null=True),
        ),
        migrations.AddField(
            model_name='iceapipelinesnapshot',
            name='patient_key',
            field=models.CharField(blank=True, db_index=True, max_length=70, null=True),
        ),
    ]
