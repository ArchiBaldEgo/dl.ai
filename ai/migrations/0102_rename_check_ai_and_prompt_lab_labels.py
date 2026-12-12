"""Переименование страниц в «Группах доступа».

«Проверка на ИИ» → «Проверка на ИИ-генерацию»;
«Лаборатория промптов» → «Пакетный поиск ошибок».
"""

from django.db import migrations

NEW_LABELS = {
    "page.check_ai": "Проверка на ИИ-генерацию",
    "page.prompt_lab": "Пакетный поиск ошибок",
}
OLD_LABELS = {
    "page.check_ai": "Проверка на ИИ",
    "page.prompt_lab": "Лаборатория промптов",
}


def forwards(apps, schema_editor):
    Permission = apps.get_model("ai", "AIAdminGroupPermission")
    for key, label in NEW_LABELS.items():
        Permission.objects.filter(key=key).update(label=label)


def backwards(apps, schema_editor):
    Permission = apps.get_model("ai", "AIAdminGroupPermission")
    for key, label in OLD_LABELS.items():
        Permission.objects.filter(key=key).update(label=label)


class Migration(migrations.Migration):
    dependencies = [
        ("ai", "0101_aimodeltestrun_current_model_key_and_more"),
    ]
    operations = [migrations.RunPython(forwards, backwards)]
