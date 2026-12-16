from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('ai', '0108_seed_find_error_codes'),
    ]

    operations = [
        migrations.AddField(
            model_name='authoralias',
            name='user',
            field=models.ForeignKey(
                blank=True,
                help_text='Кто это на доске «Таски»: GitHub-ник связывается с исполнителем таска.',
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='git_author_aliases',
                to=settings.AUTH_USER_MODEL,
                verbose_name='Пользователь dl.ai',
            ),
        ),
    ]
