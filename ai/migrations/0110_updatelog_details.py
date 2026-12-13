"""UpdateLog.details — описание PR/тело коммита для модалки «Обновлений».

Обычный AddField здесь нельзя: на SQLite добавление поля с default
пересоздаёт таблицу, а у UpdateLog в Meta.indexes есть postgres-only
GinIndex (gin_trgm_ops) — пересоздание падает с «near "gin_trgm_ops":
syntax error» (тестовая SQLite-сюита). Добавляем колонку прямым SQL
(одинаково работает на Postgres и SQLite), а состояние модели обновляем
через state_operations.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('ai', '0109_authoralias_user'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        "ALTER TABLE ai_update_log "
                        "ADD COLUMN details text NOT NULL DEFAULT ''"
                    ),
                    reverse_sql="ALTER TABLE ai_update_log DROP COLUMN details",
                ),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='updatelog',
                    name='details',
                    field=models.TextField(
                        blank=True,
                        default='',
                        help_text=(
                            'Описание PR из GitHub (или тело коммита); '
                            'показывается при открытии записи на странице '
                            '«Обновления».'
                        ),
                        verbose_name='Подробное описание',
                    ),
                ),
            ],
        ),
    ]
