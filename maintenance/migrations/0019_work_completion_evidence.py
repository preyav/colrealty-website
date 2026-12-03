from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('maintenance', '0018_owner_performed_work')]
    operations = [migrations.AddField(
        model_name='workorder', name='completion_evidence_url',
        field=models.URLField(blank=True, max_length=2000),
    )]
