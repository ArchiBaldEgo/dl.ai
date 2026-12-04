from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("ai", "0093_check_ai_duration")]

    operations = [
        migrations.AddField(
            model_name="aicheckbatch",
            name="api_id",
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
    ]
