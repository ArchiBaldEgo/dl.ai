"""Константы, используемые throughout AI-приложение.

Определяет имя группы RBAC для разработчиков промптов, имя cookie для logout
из админки, часовую зону Москвы (для планировщика) и префикс ключей кэша.
"""

from zoneinfo import ZoneInfo

PROMPT_DEVELOPER_GROUP = "prompt_developer"
# Встроенные группы доступа (AIAccessGroup, сидируются миграцией 0060).
# «Разработчик промптов» — прежний уровень prompt_developer (всё, что он видел).
# «Разработчик» — «доступ ко всему, кроме …»: без «Промптов по умолчанию»,
# доки суперюзера, всех записей журнала, создания/закрытия тасков.
# Состав и права правятся суперюзером на /ai/admin/ai-groups/.
BUILTIN_GROUP_PROMPT_DEV = "Разработчик промптов"
BUILTIN_GROUP_DEVELOPER = "Разработчик"
# «Пользователи» — baseline новой аудитории (миграция 0078): ни одного права,
# входа в админку нет вовсе. Роли выдаются суперюзером поверх этой группы.
BUILTIN_GROUP_USERS = "Пользователи"
ADMIN_LOGOUT_COOKIE_NAME = "ai_admin_logged_out"
MOSCOW_TZ = ZoneInfo("Europe/Moscow")
AI_CACHE_KEY_PREFIX = "ai"
# Единственное дерево задач (курс) в dl.gsu.by: cid для пользовательских
# ссылок на задачи, когда конкретный курс записи неизвестен (см. dl_task_url
# и fallback в admin/arm.py). Если в DL появятся другие курсы — сюда их не
# складывать: константа ровно про «дефолтное дерево», а не список курсов.
DL_DEFAULT_COURSE_ID = 1450
CHECK_AI_ADMIN_PATH = "/ai/admin/check-ai/"
CHECK_AI_TITLE = "Проверка на ИИ-генерацию"
# Версия текстов онбординг-wizard (ai-wizard.js + ai/services/onboarding.py).
# Меняешь шаги/тексты тура — поднимай номер: все увидят этот тур заново один раз.
WIZARD_VERSION = 18
