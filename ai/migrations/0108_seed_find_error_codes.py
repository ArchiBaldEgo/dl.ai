"""Перенести существующий каталог кодов ошибок в БД.

До этой миграции каталог жил только в ``services/find_error_catalog.py``.
Теперь ``FindErrorCode`` — полноценная таблица: сюда заводятся все коды,
которые уже были в статическом словаре, а новые коды добавляются импортом.
"""

from django.db import migrations

ERROR_CODES = {
    1: "неверное условие цикла: обрабатывается не n элементов",
    2: "массив объявлен с модификатором __in",
    3: "переменная не инициализирована перед использованием",
    4: "неверный размер в __bits (например, 1 бит вместо 8)",
    5: "в while нет изменения условия (i++) — бесконечный цикл",
    6: "цепочка else if вместо независимой проверки каждого элемента",
    7: "для выходной переменной использован += вместо =",
    8: "массиву присвоены начальные значения при объявлении",
    9: "неверный размер массива (не n байт)",
    10: "используется весь массив вместо отдельного элемента b[i]",
    11: "неверный оператор сравнения в if",
    12: "неверная реализация break",
    13: "выходная переменная обнулена — ответ всегда 0",
    14: "лишний if/else",
    15: "символьная константа вместо числовой",
    16: "имена переменных не совпадают с условием",
    17: "отсутствует модификатор __bits",
    18: "unsigned использован там, где нужен int",
    20: "переменные объявлены внутри main, а не глобально",
    21: "неверная формула/реализация результата",
    22: "в задаче отсутствует массив",
}


def seed_codes(apps, schema_editor):
    FindErrorCode = apps.get_model("ai", "FindErrorCode")
    for code, label in ERROR_CODES.items():
        FindErrorCode.objects.update_or_create(
            code=code, defaults={"label": label},
        )


def unseed_codes(apps, schema_editor):
    FindErrorCode = apps.get_model("ai", "FindErrorCode")
    FindErrorCode.objects.filter(code__in=ERROR_CODES).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("ai", "0107_alter_finderrorcode_options_promptlabresult_sent_at"),
    ]

    operations = [
        migrations.RunPython(seed_codes, unseed_codes),
    ]
