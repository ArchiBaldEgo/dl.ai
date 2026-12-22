"""Ключ доступа «Бэкапы БД» (``page.db_backups``).

Страница отдаёт полные дампы БД, поэтому ключ выдаём только встроенной
группе «Разработчик» (суперюзер и так имеет все ключи). Ключ ``page.*``
синхронизируется с навигацией автоматически (ai/admin/access_groups.py::
_dynamic_page_doc_permissions), миграция нужна, чтобы выдать страницу
существующей группе сразу после деплоя.
"""

from django.db import migrations

_KEY = "page.db_backups"
_LABEL = "Бэкапы БД"
_GROUPS = ("Разработчик",)


def grant(apps, schema_editor):
    Permission = apps.get_model("ai", "AIAdminGroupPermission")
    AccessGroup = apps.get_model("ai", "AIAccessGroup")
    perm, _ = Permission.objects.get_or_create(
        key=_KEY, defaults={"label": _LABEL, "section": "page"}
    )
    for name in _GROUPS:
        group = AccessGroup.objects.filter(name=name).first()
        if group is not None:
            group.permissions.add(perm)


def ungrant(apps, schema_editor):
    Permission = apps.get_model("ai", "AIAdminGroupPermission")
    AccessGroup = apps.get_model("ai", "AIAccessGroup")
    perm = Permission.objects.filter(key=_KEY).first()
    if perm is None:
        return
    for name in _GROUPS:
        group = AccessGroup.objects.filter(name=name).first()
        if group is not None:
            group.permissions.remove(perm)


class Migration(migrations.Migration):
    dependencies = [
        ("ai", "0115_aidbbackupdownload"),
    ]

    operations = [
        migrations.RunPython(grant, ungrant),
    ]
