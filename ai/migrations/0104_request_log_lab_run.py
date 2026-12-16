"""Журнал: ссылка на прогон «Пакетного поиска ошибок» + новый режим.

``AddField`` на ``ai_airequestlog`` нельзя выполнять штатно: SQLite (на нём
идёт тестовая сюита) при добавлении поля ПЕРЕСОЗДАЁТ таблицу и пытается
восстановить все индексы, включая postgres-специфичные ``gin_trgm_ops``
(миграция 0069) — падает ``near "gin_trgm_ops": syntax error``.

Поэтому БД-часть — ``RunSQL``/``RunPython`` (обычный ALTER TABLE + btree),
а django-состояние — ``AddField``/``AlterField`` внутри
``SeparateDatabaseAndState``. На Postgres ``ADD COLUMN IF NOT EXISTS``
идемпотентен; на SQLite отдельная ветка без ``IF NOT EXISTS``.
"""

from django.db import migrations, models


_LAB_INDEX = "ai_airequestlog_lab_run_id_d45734ee"
_LAB_LIKE_INDEX = "ai_airequestlog_lab_run_id_d45734ee_like"


def _add_column_and_indexes(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor == "postgresql":
        schema_editor.execute(
            "ALTER TABLE ai_airequestlog "
            "ADD COLUMN IF NOT EXISTS lab_run_id varchar(32) NOT NULL DEFAULT ''"
        )
        schema_editor.execute(
            f"CREATE INDEX IF NOT EXISTS {_LAB_INDEX} "
            "ON ai_airequestlog (lab_run_id)"
        )
        # Django для CharField(db_index=True) держит ещё varchar_pattern_ops —
        # повторяем вручную, чтобы схема совпадала со свежей миграцией.
        schema_editor.execute(
            f"CREATE INDEX IF NOT EXISTS {_LAB_LIKE_INDEX} "
            "ON ai_airequestlog (lab_run_id varchar_pattern_ops)"
        )
    else:
        # SQLite: обычный ADD COLUMN (без IF NOT EXISTS — не поддерживается).
        schema_editor.execute(
            "ALTER TABLE ai_airequestlog "
            "ADD COLUMN lab_run_id varchar(32) NOT NULL DEFAULT ''"
        )
        schema_editor.execute(
            f"CREATE INDEX IF NOT EXISTS {_LAB_INDEX} "
            "ON ai_airequestlog (lab_run_id)"
        )


class Migration(migrations.Migration):

    dependencies = [
        ("ai", "0103_remove_find_error_group_dataset_name_uniq"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name="airequestlog",
                    name="lab_run_id",
                    field=models.CharField(
                        blank=True, db_index=True, default="", max_length=32,
                        verbose_name="ID прогона поиска ошибок",
                    ),
                ),
                migrations.AlterField(
                    model_name="airequestlog",
                    name="mode",
                    field=models.CharField(
                        blank=True,
                        choices=[
                            ("chat", "Чат"),
                            ("solve", "Решить задачу"),
                            ("find_error", "Найти ошибку"),
                            ("arm", "ARM"),
                            ("batch_solve", "Пакетное решение"),
                            ("prompt_debug", "Отладка промтов"),
                            ("find_error_batch", "Пакетный поиск ошибок"),
                            ("testing", "Тестирование"),
                        ],
                        default="", max_length=16, verbose_name="Режим",
                    ),
                ),
            ],
            database_operations=[
                migrations.RunPython(
                    _add_column_and_indexes, migrations.RunPython.noop,
                ),
            ],
        ),
    ]
