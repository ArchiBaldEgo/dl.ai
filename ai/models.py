from django.conf import settings
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.db import models
from django.db.models.functions import Upper
from django.utils import timezone

from ai.core.check_ai_results import is_suspicious_result
from ai.core.i18n import get_localized_name, get_localized_text

"""Модели данных AI-приложения.

Содержит модели для:
- Промптов (SharedPrompt, Prompt) с поддержкой мультиязычности и плейсхолдеров.
- Тем и языков программирования (Topic, ProgrammingLanguage).
- Задач dl.gsu.by (Task) для batch-solve ARM.
- Журнала запросов к AI-моделям (AIRequestLog).
- Проверки доступности моделей (AIModelHealthRun, AIModelAvailability).
- Результатов тестирования моделей (AIModelTestRun, AIModelTestResult).
- Глобальных настроек приложения (AIAppSettings).
- Связи пользователей с внешними аккаунтами dl.gsu.by (ExternalDLAccount).
"""


def replace_placeholders(base, language="", topic="", message="", code=""):
    """Подстановка плейсхолдеров в текст промпта.

    Заменяет {language}/{язык} на имя языка программирования,
    {topic}/{тема} на название темы, {message} на сообщение пользователя,
    {code} на код для анализа. Используется и для Prompt, и для SharedPrompt.
    """
    # Всегда заменяем плейсхолдеры, даже пустыми значениями — иначе в тексте
    # промпта остаются буквальные {topic}/{language}, которые сбивают модель.
    base = base.replace("{language}", language or "")
    base = base.replace("{язык}", language or "")
    base = base.replace("{topic}", topic or "")
    base = base.replace("{тема}", topic or "")
    if "{message}" in base:
        base = base.replace("{message}", message or "")
    if "{code}" in base:
        base = base.replace("{code}", code or "")
    return base


class AICheckBatch(models.Model):
    NAME_MAX_LENGTH = 120

    class Kind(models.TextChoices):
        BATCH = "batch", "Пакетная"
        SINGLE = "single", "Одиночная"

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    checker_name = models.CharField(max_length=320)
    skipped_count = models.PositiveIntegerField(default=0)
    name = models.CharField(max_length=NAME_MAX_LENGTH, blank=True, default="")
    submission_id = models.UUIDField(null=True, blank=True)
    api_id = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    kind = models.CharField(max_length=6, choices=Kind.choices, default=Kind.BATCH)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["created_by", "submission_id"], name="ai_check_batch_submit_once"),
        ]

    @property
    def display_name(self):
        prefix = "Проверка" if self.kind == self.Kind.SINGLE else "Пакет"
        return self.name or f"{prefix} №{self.pk}"


class AICheckBatchFile(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "В очереди"
        RUNNING = "running", "Проверяется"
        DONE = "done", "Проверен"
        ERROR = "error", "Ошибка"

    batch = models.ForeignKey(AICheckBatch, on_delete=models.CASCADE, related_name="files")
    relative_path = models.CharField(max_length=1024)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.QUEUED)
    source_text = models.TextField(blank=True)
    result = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)
    checked_at = models.DateTimeField(null=True, blank=True, db_index=True)
    duration_seconds = models.FloatField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["status", "id"], name="ai_check_file_queue_idx")]

    @property
    def filename(self):
        return self.relative_path.rsplit("/", 1)[-1]

    @property
    def is_suspicious(self):
        return self.status == self.Status.DONE and is_suspicious_result(self.result)


class ExternalDLAccount(models.Model):
    """Link between Django User and external DL (dl.gsu.by) account."""
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='external_dl_account',
        verbose_name="Пользователь",
    )
    external_user_id = models.CharField(
        max_length=255,
        unique=True,
        db_index=True,
        help_text="ID пользователя из API dl.gsu.by",
        verbose_name="ID пользователя dl.gsu.by",
    )
    external_login = models.CharField(
        max_length=255,
        help_text="Последний известный логин dl.gsu.by",
        verbose_name="Логин dl.gsu.by",
    )
    external_first_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Имя из dl.gsu.by",
        verbose_name="Имя",
    )
    external_last_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Фамилия из dl.gsu.by",
        verbose_name="Фамилия",
    )
    # Учебные данные студента из post/get-user-info (docs/dl-rest-api.json): top-level
    # email + вложенный блок education. Обновляются при каждом входе
    # пользователя; массовый бэкфилл невозможен — endpoint требует sessionId
    # самого пользователя.
    dl_email = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Email из dl.gsu.by (get-user-info)",
        verbose_name="Email dl.gsu.by",
    )
    education_form = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Форма обучения (education.form)",
        verbose_name="Форма обучения",
    )
    education_school_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="ID школы (education.schoolId)",
        verbose_name="Школа: ID",
    )
    education_school_kind = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Тип школы (education.schoolKind)",
        verbose_name="Школа: тип",
    )
    education_school_no = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Номер школы (education.schoolNo)",
        verbose_name="Школа: номер",
    )
    education_group_mask_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Группа (education.groupMaskId)",
        verbose_name="Группа (groupMaskId)",
    )
    education_form_letter = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Класс/буква (education.formLetter)",
        verbose_name="Класс (буква)",
    )
    # Названия учебного заведения и группы присылает сам DL
    # (docs/dl-rest-api.json, EducationInfo.schoolName/formName/groupName) —
    # с версии 1.4.2 REST API отдаёт их вместе с ID. Раньше названий в API
    # не было, поэтому их вели вручную в справочнике DLEducationName.
    education_school_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Название учебного заведения (education.schoolName)",
        verbose_name="Школа/вуз: название",
    )
    education_form_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Название класса/курса (education.formName)",
        verbose_name="Класс/курс: название",
    )
    education_group_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Название группы (education.groupName)",
        verbose_name="Группа: название",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создан")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлён")

    class Meta:
        verbose_name = "Внешняя учётная запись DL"
        verbose_name_plural = "Внешние учётные записи DL"
        indexes = [
            # date_hierarchy / фильтры «по дате» в админке.
            models.Index(fields=["created_at"], name="ai_ext_dl_created_idx"),
            models.Index(fields=["updated_at"], name="ai_ext_dl_updated_idx"),
            # Поиск по id/логину/ФИО (icontains) — expression-индексы на UPPER:
            # предикат UPPER(col::text) LIKE UPPER(%p%) обычный индекс не
            # обслуживает. В БД создаёт миграция 0079 (только Postgres).
            GinIndex(
                OpClass(Upper("external_user_id"), "gin_trgm_ops"),
                name="ai_ext_dl_extid_trgm_idx",
            ),
            GinIndex(
                OpClass(Upper("external_login"), "gin_trgm_ops"),
                name="ai_ext_dl_login_trgm_idx",
            ),
            GinIndex(
                OpClass(Upper("external_first_name"), "gin_trgm_ops"),
                name="ai_ext_dl_fname_trgm_idx",
            ),
            GinIndex(
                OpClass(Upper("external_last_name"), "gin_trgm_ops"),
                name="ai_ext_dl_lname_trgm_idx",
            ),
        ]

    def __str__(self):
        return f"{self.user.username} (DL: {self.external_login})"


class GuestAccessAccount(models.Model):
    """Гостевая учётка dl.ai без входа на dl.gsu.by.

    НЕ ПУТАТЬ с ``ai/admin/guest_mode.py`` — там режим «Посмотреть как…»
    для админки. Здесь: браузер без DLSID получает локального
    Django-пользователя ``guest_<hex>`` и долгоживущий токен в cookie
    ``ai_guest_token``; в БД хранится только sha256 токена.

    Учётка создаётся один раз на браузер, не имеет пароля и прав
    staff/superuser. Блокировка — ``blocked_at`` + ``user.is_active=False``;
    middleware не пересоздаёт учётку, пока клиент присылает тот же токен.
    """
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="guest_access_account",
        verbose_name="Пользователь",
    )
    token_hash = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        verbose_name="SHA-256 токена браузера",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создан")
    last_seen_at = models.DateTimeField(null=True, blank=True, verbose_name="Последняя активность")
    blocked_at = models.DateTimeField(null=True, blank=True, verbose_name="Заблокирован")
    last_ip = models.GenericIPAddressField(null=True, blank=True, verbose_name="IP")

    class Meta:
        verbose_name = "Гостевая учётка"
        verbose_name_plural = "Гостевые учётки"
        indexes = [models.Index(fields=["last_seen_at"], name="ai_guest_last_seen_idx")]

    @property
    def is_blocked(self) -> bool:
        return self.blocked_at is not None

    def __str__(self):
        return f"{self.user.username} (гость)"


class ProgrammingLanguage(models.Model):
    """Язык программирования, используемый в темах и задачах.

    Связан с Topic (один ко многим) и используется для подстановки плейсхолдера
    {language} в тексты промптов.
    """
    language_name = models.CharField(max_length=255, verbose_name="Название")

    class Meta:
        verbose_name = "Язык программирования"
        verbose_name_plural = "Языки программирования"

    def __str__(self):
        return self.language_name


class Topic(models.Model):
    """Тема (раздел) в рамках языка программирования.

    Мультиязычные названия (ru/en/fr); ``topic_name_ru`` — базовый вариант и
    fallback цепочки локализации (get_localized_name). Используется для
    подстановки плейсхолдера {topic} в промпты и для группировки задач в
    ARM-отчётах.
    """
    topic_name_ru = models.CharField(max_length=255, blank=True, default="", verbose_name="Название (RU)")
    topic_name_en = models.CharField(max_length=255, blank=True, default="", verbose_name="Название (EN)")
    topic_name_fr = models.CharField(max_length=255, blank=True, default="", verbose_name="Название (FR)")
    programming_language = models.ForeignKey(
        ProgrammingLanguage, on_delete=models.CASCADE, null=True,
        verbose_name="Язык программирования",
    )  # Добавляем связь с языком программирования

    class Meta:
        verbose_name = "Тема"
        verbose_name_plural = "Темы"

    def __str__(self):
        return get_localized_name(self, "", "topic_name")


class Task(models.Model):
    """Локальная ссылка на задачу dl.gsu.by для batch-solve ARM.

    Оператор вводит DL ``node_id`` (уникальный идентификатор узла задачи на
    dl.gsu.by); название и условие тянутся из внешнего API через
    ``fetch_task_info`` (action ``refresh_from_dl`` в админке). Тему и язык
    программирования оператор назначает локально — они нужны для подстановки в
    solve-промпт и для группировки отчёта по темам. ``file_extension`` задаётся
    вручную (например ``.pas``/``.cpp``/``.py``), т.к. из локального
    ``ProgrammingLanguage`` (отображаемое имя) его не вывести, а он требуется для
    ``fetch_task_solution``.
    """

    node_id = models.PositiveIntegerField(
        unique=True, db_index=True, verbose_name="ID узла DL",
        help_text="Идентификатор узла задачи на dl.gsu.by (nodeId).",
    )
    task_id = models.PositiveIntegerField(
        null=True, blank=True, db_index=True, verbose_name="ID задачи DL",
        help_text="Заполняется из get-task-info (поле taskId).",
    )
    name = models.CharField(max_length=512, blank=True, default="", verbose_name="Название")
    statement = models.TextField(blank=True, default="", verbose_name="Условие")
    topic = models.ForeignKey(
        Topic, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="tasks", verbose_name="Тема",
    )
    programming_language = models.ForeignKey(
        ProgrammingLanguage, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="tasks", verbose_name="Язык программирования",
    )
    file_extension = models.CharField(
        max_length=16, blank=True, default="", verbose_name="Расширение файла",
        help_text="Например .pas, .cpp, .py — используется для get-solution.",
    )
    active = models.BooleanField(default=True, db_index=True, verbose_name="Активна")
    # Путь задачи в дереве задач DL (get-task-info → path; либо дерево
    # курса, закэшированное на форме /arm/solve/), напр.
    # «Программирование [Ассемблер i8086, C-MPA]\Одномерные массивы\Сумма цифр числа».
    # Нужен для честной подписи темы в отчёте пакетного решения: когда
    # локальная тема не определена, подписью служит папка DL, а не имя задачи.
    tree_path = models.CharField(
        max_length=512, blank=True, default="", verbose_name="Путь в дереве задач DL",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создан")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлён")

    class Meta:
        db_table = "ai_task"
        verbose_name = "Задача (DL)"
        verbose_name_plural = "Задачи (DL)"
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=["created_at"], name="ai_task_created_idx"),
            # Поиск по названию/условию задачи (icontains) — триграммы, 0079.
            GinIndex(
                OpClass(Upper("name"), "gin_trgm_ops"),
                name="ai_task_name_trgm_idx",
            ),
            GinIndex(
                OpClass(Upper("statement"), "gin_trgm_ops"),
                name="ai_task_statement_trgm_idx",
            ),
        ]

    def __str__(self):
        return self.name or f"DL #{self.node_id}"


SHARED_PROMPT_MODE_CHOICES = (
    ("", "—"),
    ("chat", "Chat"),
    ("solve", "Solve"),
    ("find_error", "Find error"),
)


# Общий (shared) промпт - не привязан к конкретному языку программирования или теме.
# Текст может содержать placeholder {language}/{язык}, который заменяется на имя языка,
# и {topic}/{тема}, который заменяется на название темы при использовании.
class SharedPrompt(models.Model):
    """Общий (shared) промпт — не привязан к конкретному языку программирования или теме.

    Текст может содержать плейсхолдеры {language}/{язык} и {topic}/{тема},
    которые заменяются на имя языка и название темы при использовании.
    Если указан mode (chat/solve/find_error), промпт используется как
    системный шаблон по умолчанию для соответствующего режима.
    """
    prompt_name_ru = models.CharField(max_length=255, blank=True, default="", verbose_name="Название (RU)")
    prompt_name_en = models.CharField(max_length=255, blank=True, default="", verbose_name="Название (EN)")
    prompt_name_fr = models.CharField(max_length=255, blank=True, default="", verbose_name="Название (FR)")
    prompt_text_ru = models.TextField(
        blank=True,
        default="",
        help_text="Доступные плейсхолдеры: {language}/{язык} - язык программирования, {topic}/{тема} - тема.",
        verbose_name="Текст (RU)",
    )
    prompt_text_en = models.TextField(blank=True, default="", verbose_name="Текст (EN)")
    prompt_text_fr = models.TextField(blank=True, default="", verbose_name="Текст (FR)")
    # Языки, для которых этот общий промпт доступен (blank = для всех)
    programming_languages = models.ManyToManyField(
        ProgrammingLanguage, blank=True, related_name="shared_prompts",
        verbose_name="Языки программирования",
    )
    # Системный режим: если указан, промпт используется как default-шаблон для режима.
    mode = models.CharField(
        max_length=16,
        blank=True,
        choices=SHARED_PROMPT_MODE_CHOICES,
        null=True,
        verbose_name="Системный режим",
        help_text="Если указан, промпт используется как системный шаблон для соответствующего режима.",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создан")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлён")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="owned_shared_prompts",
        verbose_name="Владелец",
    )
    editors = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="editable_shared_prompts",
        verbose_name="Редакторы",
    )

    def __str__(self):
        from ai.core.i18n import get_shared_prompt_prefix
        prefix = get_shared_prompt_prefix('')
        name = get_localized_name(self, '', 'prompt_name')
        return f"{prefix} {name}"

    def get_effective_text(self, ui_language="", programming_language_name="", topic_name="", message="", code=""):
        base = get_localized_text(self, ui_language, "prompt_text") or self.prompt_text_ru
        return replace_placeholders(base, programming_language_name, topic_name, message, code)

    class Meta:
        db_table = 'ai_sharedprompt'
        verbose_name = 'Общий промпт'
        verbose_name_plural = 'Общие промпты'
        constraints = [
            models.UniqueConstraint(
                fields=["mode"],
                condition=models.Q(mode__isnull=False) & ~models.Q(mode=""),
                name="unique_sharedprompt_mode_when_set",
            ),
        ]

class Prompt(models.Model):
    """Промпт, привязанный к конкретной теме.

    Может ссылаться на SharedPrompt (shared_prompt) — в этом случае итоговый текст
    берётся из общего промпта с подстановкой языка и темы. Если задан
    prompt_text_override, он переопределяет текст общего промпта.
    Поддерживает мультиязычные названия и тексты (ru/en/fr).

    mode — режим чата, в котором промпт предлагается пользователю
    (solve = «Реши задачу», find_error = «В чём ошибка»).
    """
    MODE_SOLVE = "solve"
    MODE_FIND_ERROR = "find_error"
    PROMPT_MODE_CHOICES = (
        (MODE_SOLVE, "Реши задачу"),
        (MODE_FIND_ERROR, "В чём ошибка"),
    )
    mode = models.CharField(
        max_length=16,
        choices=PROMPT_MODE_CHOICES,
        default=MODE_SOLVE,
        db_index=True,
        verbose_name="Режим",
        help_text="В каком режиме страницы предлагается этот промпт.",
    )
    topic = models.ForeignKey(
        Topic, on_delete=models.CASCADE, null=True, blank=True,
        verbose_name="Тема",
    )
    # Собственный язык промпта. Раньше язык выводился только из темы, из-за
    # чего у «общих» промптов (без темы, напр. «ASM i86 - общий») язык нельзя
    # было задать: селект в форме был виртуальным и не сохранялся. Теперь
    # промпт может быть привязан к языку целиком (тема пустая) — как
    # ArmPromptBinding («пустая тема — привязка на весь язык»). Если заданы и
    # тема, и язык — форма следит, чтобы тема принадлежала языку.
    programming_language = models.ForeignKey(
        ProgrammingLanguage, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="prompts",
        verbose_name="Язык программирования",
        help_text="Без темы — промпт действует на весь язык.",
    )
    prompt_text_ru = models.TextField(blank=True, default="", verbose_name="Текст (RU)")
    prompt_text_en = models.TextField(blank=True, default="", verbose_name="Текст (EN)")
    prompt_text_fr = models.TextField(blank=True, default="", verbose_name="Текст (FR)")
    prompt_name_ru = models.CharField(max_length=255, blank=True, default="", verbose_name="Название (RU)")
    prompt_name_en = models.CharField(max_length=255, blank=True, default="", verbose_name="Название (EN)")
    prompt_name_fr = models.CharField(max_length=255, blank=True, default="", verbose_name="Название (FR)")
    # Ссылка на общий промпт (если есть - текст берётся из него с подстановкой языка и темы)
    shared_prompt = models.ForeignKey(
        SharedPrompt, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="language_prompts",
        verbose_name="Общий промпт",
    )
    # Переопределение текста для конкретного языка (если null - используется shared_prompt.prompt_text)
    prompt_text_override = models.TextField(null=True, blank=True, verbose_name="Переопределение текста")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="owned_prompts",
        verbose_name="Владелец",
    )
    editors = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="editable_prompts",
        verbose_name="Редакторы",
    )

    def get_effective_text(self, ui_language: str = "", programming_language_name: str = "", topic_name: str = "", message: str = "", code: str = ""):
        """Возвращает итоговый текст промпта с учётом UI-языка, языка программирования и темы."""
        if self.prompt_text_override:
            base = self.prompt_text_override
        elif self.shared_prompt:
            base = self.shared_prompt.get_effective_text(ui_language, programming_language_name, topic_name, message, code)
        else:
            base = get_localized_text(self, ui_language, "prompt_text") or self.prompt_text_ru
        return replace_placeholders(base, programming_language_name, topic_name, message, code)

    def __str__(self):
        # Возвращаем локализованное имя промпта вместо полного текста
        name = get_localized_name(self, "", "prompt_name")
        return name if name else f"Prompt #{self.id}"

    class Meta:
        db_table = 'ai_prompt'
        verbose_name = "Промпт"
        verbose_name_plural = "Промпты"
        indexes = [
            # Поиск по названию/тексту промпта в админке (icontains) —
            # триграммы, создаются на Postgres миграцией 0079.
            GinIndex(
                OpClass(Upper("prompt_name_ru"), "gin_trgm_ops"),
                name="ai_prompt_name_trgm_idx",
            ),
            GinIndex(
                OpClass(Upper("prompt_text_ru"), "gin_trgm_ops"),
                name="ai_prompt_text_trgm_idx",
            ),
        ]


class ArmPromptBinding(models.Model):
    """Привязка «промпт по умолчанию» для ARM: (язык, тема, вид ARM) → промпт.

    Суперюзерский инструмент «Промпты по умолчанию»: на /arm/solve/ и
    /arm/find-error/ после выбора темы промпт подтягивается автоматически,
    чтобы пользователю не приходилось выбирать один и тот же промпт каждый
    раз. Промпт редактируется по обычным правилам (владелец/редактор/
    суперюзер) — привязка тянет актуальный текст по FK, ничего не копируем.

    ``topic`` может быть NULL — привязка «на весь язык» (ЯП = формат: язык
    эквивалентен своему расширению, промпт по умолчанию на весь Python
    покрывает все .py-задачи). Нужно там, где у языка нет тем (Python, C++),
    и как fallback, когда точная привязка (язык+тема) не задана.
    """
    MODE_SOLVE = "solve"
    MODE_FIND_ERROR = "find_error"
    ARM_MODE_CHOICES = [
        (MODE_SOLVE, "Пакетное решение"),
        (MODE_FIND_ERROR, "Поиск ошибки"),
    ]

    programming_language = models.ForeignKey(
        ProgrammingLanguage, on_delete=models.CASCADE,
        related_name="arm_prompt_bindings",
        verbose_name="Язык программирования",
    )
    topic = models.ForeignKey(
        Topic, on_delete=models.CASCADE, null=True, blank=True,
        related_name="arm_prompt_bindings",
        verbose_name="Тема",
    )
    mode = models.CharField(max_length=16, choices=ARM_MODE_CHOICES, verbose_name="Вид ARM")
    prompt = models.ForeignKey(
        Prompt, on_delete=models.CASCADE,
        related_name="arm_bindings",
        verbose_name="Промпт",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создана")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлена")

    class Meta:
        db_table = "ai_arm_prompt_binding"
        verbose_name = "Привязка промпта ARM"
        verbose_name_plural = "Привязки промптов ARM"
        constraints = [
            models.UniqueConstraint(
                fields=["programming_language", "topic", "mode"],
                name="unique_arm_prompt_binding",
            ),
            # Привязка «на весь язык»: одна на (язык, вид). Частичный индекс —
            # обычный UNIQUE не ловит дубликаты NULL-темы в Postgres.
            models.UniqueConstraint(
                fields=["programming_language", "mode"],
                condition=models.Q(topic__isnull=True),
                name="unique_arm_prompt_binding_language",
            ),
        ]

    @classmethod
    def resolve(cls, *, programming_language_id, topic_id, mode):
        """Привязка для прогона: точная (язык+тема) → иначе «на весь язык».

        Возвращает ArmPromptBinding (select_related("prompt")) или None —
        нет ни одной → прогон без промпта.
        """
        base = cls.objects.filter(
            mode=mode, programming_language_id=programming_language_id,
        ).select_related("prompt")
        if topic_id:
            exact = base.filter(topic_id=topic_id).first()
            if exact:
                return exact
        return base.filter(topic__isnull=True).first()

    def __str__(self):
        topic = self.topic if self.topic is not None else "(весь язык)"
        return f"{self.get_mode_display()}: {self.programming_language} / {topic} → {self.prompt}"


class FindErrorImportBatch(models.Model):
    """Один импорт базы ошибочных программ: ZIP-архив или выборка из DL API.

    Хранит происхождение и итоги импорта, чтобы страница лаборатории могла
    показать предпросмотр («задач/программ/с метками/с эталоном») и чтобы
    кейсы можно было удалить/переимпортировать пачкой. Сам архив не хранится:
    после безопасной распаковки и импорта временный каталог удаляется.
    """

    SOURCE_ARCHIVE = "archive"
    SOURCE_DL_API = "dl_api"
    SOURCE_MANUAL = "manual"
    SOURCE_CHOICES = (
        (SOURCE_ARCHIVE, "ZIP-архив"),
        (SOURCE_DL_API, "DL API"),
        (SOURCE_MANUAL, "Вручную"),
    )

    STATUS_IMPORTING = "importing"
    STATUS_READY = "ready"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = (
        (STATUS_IMPORTING, "Импортируется"),
        (STATUS_READY, "Готов"),
        (STATUS_FAILED, "Ошибка"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="find_error_import_batches", verbose_name="Кто импортировал",
    )
    source_kind = models.CharField(
        max_length=16, choices=SOURCE_CHOICES, default=SOURCE_ARCHIVE,
        db_index=True, verbose_name="Источник",
    )
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_IMPORTING,
        db_index=True, verbose_name="Статус",
    )
    dataset_key = models.CharField(
        max_length=128, blank=True, default="", db_index=True,
        verbose_name="Ключ датасета",
    )
    original_filename = models.CharField(
        max_length=255, blank=True, default="", verbose_name="Имя архива",
    )
    file_size = models.PositiveBigIntegerField(default=0, verbose_name="Размер архива, байт")
    file_hash = models.CharField(max_length=64, blank=True, default="", verbose_name="SHA-256 архива")
    params = models.JSONField(default=dict, blank=True, verbose_name="Параметры импорта")
    counts = models.JSONField(default=dict, blank=True, verbose_name="Итоги импорта")
    error_message = models.TextField(blank=True, default="", verbose_name="Ошибка")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создан")
    finished_at = models.DateTimeField(null=True, blank=True, verbose_name="Завершён")

    class Meta:
        db_table = "ai_find_error_import_batch"
        verbose_name = "Импорт базы ошибочных программ"
        verbose_name_plural = "Импорты базы ошибочных программ"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.get_source_kind_display()} #{self.pk} ({self.status})"


class FindErrorCaseGroup(models.Model):
    """Группа ошибочных программ: одна задача/папка датасета «В чём ошибка».

    Условие задачи хранится на группе, а не на каждой программе: в датасете
    все программы одной папки относятся к одной задаче DL. ``dl_node_id`` /
    ``dl_course_id`` позволяют обновлять условие из DL (``fetch_task_info``);
    ``info.txt`` — офлайн-фолбэк. Группа не связана с ``Task`` жёстко, чтобы
    контент-владельцы могли пополнять базу без заведения DL-задач.
    """

    dataset = models.CharField(
        max_length=128, default="odnomerny_massiv", db_index=True,
        verbose_name="Датасет",
    )
    name = models.CharField(max_length=255, verbose_name="Название группы")
    source_ref = models.CharField(
        max_length=512, unique=True, verbose_name="Ссылка в датасете",
        help_text="Например: odnomerny_massiv/1. Отчисление",
    )
    source_kind = models.CharField(
        max_length=16, default=FindErrorImportBatch.SOURCE_MANUAL,
        choices=FindErrorImportBatch.SOURCE_CHOICES, db_index=True,
        verbose_name="Источник",
    )
    import_batch = models.ForeignKey(
        FindErrorImportBatch, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="groups", verbose_name="Импорт",
    )
    file_extension = models.CharField(
        max_length=16, default=".mpc", verbose_name="Расширение файла",
        help_text="Например .mpc — используется при отправке исправленного кода в DL.",
    )
    dl_task_id = models.PositiveBigIntegerField(
        null=True, blank=True, db_index=True, verbose_name="ID задачи DL (taskId)",
        help_text="Заполняется из get-task-info; нужен для fetch-task-solution.",
    )
    reference_code = models.TextField(
        blank=True, default="", verbose_name="Правильная программа",
        help_text="Эталонная реализация для сравнения (не является разметкой ошибок).",
    )
    reference_source = models.CharField(
        max_length=32, blank=True, default="",
        choices=(
            ("", "—"),
            ("dl_task", "Образцовое решение DL"),
            ("dl_solution", "Правильная посылка DL"),
            ("task_solution_cache", "Кэш решённых задач (dl.ai)"),
            ("archive", "Из архива"),
            ("manual", "Вручную"),
        ),
        verbose_name="Источник правильной программы",
    )
    reference_meta = models.JSONField(default=dict, blank=True, verbose_name="Метаданные эталона")
    reference_hash = models.CharField(
        max_length=64, blank=True, default="", db_index=True,
        verbose_name="Хэш эталона",
    )
    reference_updated_at = models.DateTimeField(
        null=True, blank=True, verbose_name="Эталон обновлён",
    )
    programming_language = models.ForeignKey(
        ProgrammingLanguage, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="find_error_case_groups", verbose_name="Язык программирования",
    )
    topic_name = models.CharField(
        max_length=255, blank=True, default="", verbose_name="Тема (подпись)",
    )
    dl_node_id = models.PositiveBigIntegerField(
        null=True, blank=True, db_index=True, verbose_name="ID узла DL",
    )
    dl_course_id = models.PositiveBigIntegerField(
        null=True, blank=True, verbose_name="ID курса DL",
    )
    statement = models.TextField(blank=True, default="", verbose_name="Условие задачи")
    statement_source = models.CharField(
        max_length=16, blank=True, default="",
        choices=(
            ("dl", "DL"),
            ("task", "Локальная задача"),
            ("info_txt", "info.txt"),
            ("manual", "Вручную"),
        ),
        verbose_name="Источник условия",
    )
    statement_updated_at = models.DateTimeField(
        null=True, blank=True, verbose_name="Условие обновлено",
    )
    notes = models.TextField(blank=True, default="", verbose_name="Примечания")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создана")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлена")

    class Meta:
        db_table = "ai_find_error_case_group"
        verbose_name = "Группа ошибочных программ"
        verbose_name_plural = "Группы ошибочных программ"
        ordering = ("dataset", "name")
        # Уникальность группы — по source_ref (dataset/<node>): имена задач
        # в разных папках курса могут совпадать («Меньше» и т. п.), поэтому
        # UNIQUE(dataset, name) ломал импорт дерева из DL.
        indexes = [
            models.Index(fields=["programming_language", "topic_name"], name="ai_fe_group_lang_topic_idx"),
        ]

    def __str__(self):
        return self.name or f"Группа #{self.pk}"


class FindErrorCase(models.Model):
    """Одна ошибочная программа с размеченными ошибками (метки — FK-строки)."""

    STATUS_DRAFT = "draft"
    STATUS_READY = "ready"
    STATUS_VERIFIED = "verified"
    STATUS_DISABLED = "disabled"
    STATUS_CHOICES = (
        (STATUS_DRAFT, "Черновик"),
        (STATUS_READY, "Готова"),
        (STATUS_VERIFIED, "Проверена"),
        (STATUS_DISABLED, "Отключена"),
    )

    group = models.ForeignKey(
        FindErrorCaseGroup, on_delete=models.CASCADE, related_name="cases",
        verbose_name="Группа",
    )
    name = models.CharField(max_length=255, verbose_name="Название программы")
    source_ref = models.CharField(
        max_length=512, unique=True, verbose_name="Ссылка в датасете",
        help_text="Например: odnomerny_massiv/1. Отчисление/1",
    )
    code = models.TextField(verbose_name="Код программы")
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_READY,
        db_index=True, verbose_name="Статус",
    )
    # «known» — метки известны (в т.ч. законный пустой набор); «unknown» —
    # метки не загружены (API/архив без error_N.txt). Второй случай нельзя
    # считать «ошибок нет»: detection-метрики для него не считаются.
    labels_status = models.CharField(
        max_length=16, default="known", db_index=True,
        choices=(("known", "Известны"), ("unknown", "Не размечены")),
        verbose_name="Разметка",
    )
    # Baseline исходной программы в DL: один раз на кейс. Если исходник
    # проходит тесты, это «не поведенческая» программа — repair-pass по ней
    # не считается, чтобы не штрафовать промпт за шумные метки.
    baseline_status = models.CharField(
        max_length=16, default="unknown", db_index=True,
        choices=(
            ("unknown", "Не проверялась"),
            ("passed", "Прошла DL"),
            ("failed", "Не прошла DL"),
            ("error", "Ошибка проверки"),
        ),
        verbose_name="Baseline",
    )
    baseline_reason = models.CharField(
        max_length=32, blank=True, default="", verbose_name="Причина baseline",
    )
    baseline_comment = models.TextField(blank=True, default="", verbose_name="Комментарий baseline")
    baseline_queue_id = models.PositiveIntegerField(
        null=True, blank=True, verbose_name="Baseline queueId",
    )
    baseline_checked_at = models.DateTimeField(
        null=True, blank=True, verbose_name="Baseline проверен",
    )
    is_behavioral = models.BooleanField(
        null=True, blank=True, verbose_name="Поведенческая ошибка",
    )
    source_hash = models.CharField(
        max_length=64, blank=True, default="", db_index=True,
        verbose_name="Хэш исходников",
        help_text="Считается импортом из кода и меток; ручная правка его не меняет.",
    )
    notes = models.TextField(blank=True, default="", verbose_name="Примечания")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="find_error_cases", verbose_name="Создал",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создана")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлена")

    class Meta:
        db_table = "ai_find_error_case"
        verbose_name = "Ошибочная программа"
        verbose_name_plural = "Ошибочные программы"
        ordering = ("group", "name")
        indexes = [
            models.Index(fields=["group", "status"], name="ai_fe_case_group_status_idx"),
            models.Index(fields=["status"], name="ai_fe_case_status_idx"),
        ]

    def __str__(self):
        return f"{self.group.name} / {self.name}" if self.group_id else self.name


class FindErrorCode(models.Model):
    """Код ошибки — полноценный каталог в БД.

    Существующие коды заводятся сид-миграцией; новые номера добавляются
    импортом ``error_N.txt`` (описание берётся из файла). Код участвует в
    разметке, метриках и служебной инструкции ``КОДЫ:``.
    """

    code = models.PositiveSmallIntegerField(unique=True, verbose_name="Код")
    label = models.CharField(max_length=512, verbose_name="Описание")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Добавлен")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлён")

    class Meta:
        db_table = "ai_find_error_code"
        verbose_name = "Ошибочный код"
        verbose_name_plural = "Ошибочные коды"
        ordering = ("code",)

    def __str__(self):
        return f"error_{self.code}: {self.label}"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        from django.core.cache import cache

        from .services.find_error_catalog import CATALOG_CACHE_KEY

        cache.delete(CATALOG_CACHE_KEY)

    def delete(self, *args, **kwargs):
        result = super().delete(*args, **kwargs)
        from django.core.cache import cache

        from .services.find_error_catalog import CATALOG_CACHE_KEY

        cache.delete(CATALOG_CACHE_KEY)
        return result


class FindErrorCaseLabel(models.Model):
    """Метка ошибки кейса: код из каталога + пояснение из error_N.txt."""

    case = models.ForeignKey(
        FindErrorCase, on_delete=models.CASCADE, related_name="labels",
        verbose_name="Программа",
    )
    code = models.PositiveSmallIntegerField(verbose_name="Код ошибки")
    text = models.TextField(blank=True, default="", verbose_name="Текст ошибки")

    class Meta:
        db_table = "ai_find_error_case_label"
        verbose_name = "Метка ошибки"
        verbose_name_plural = "Метки ошибок"
        ordering = ("code",)
        constraints = [
            models.UniqueConstraint(
                fields=("case", "code"), name="ai_find_error_label_case_code_uniq",
            ),
        ]

    def __str__(self):
        return f"error_{self.code}"


class PromptLabRun(models.Model):
    """Прогон лаборатории промптов: промпт × модели × набор кейсов.

    Отдельная от ``AIModelTestRun`` сущность: «Отладка промтов» правит промпт
    по провалам DL, а лаборатория измеряет промпт на базе ошибочных программ.
    Обрабатывается последовательно (задача → программа → модель); ступени
    ``detect → fix → DL`` включаются полем ``pipeline``. Смешивать статистику
    с ARM нельзя.
    """

    STATUS_RUNNING = "running"
    STATUS_PAUSED = "paused"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = (
        (STATUS_RUNNING, "Выполняется"),
        (STATUS_PAUSED, "Пауза"),
        (STATUS_COMPLETED, "Завершён"),
        (STATUS_FAILED, "Ошибка"),
        (STATUS_CANCELLED, "Прерван"),
    )

    run_id = models.CharField(max_length=32, unique=True, db_index=True, verbose_name="ID прогона")
    run_name = models.CharField(
        max_length=255, blank=True, default="", verbose_name="Название прогона",
    )
    language_name = models.CharField(
        max_length=255, blank=True, default="", verbose_name="Язык (снимок)",
    )
    topic_name = models.CharField(
        max_length=255, blank=True, default="", verbose_name="Тема (снимок)",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="prompt_lab_runs", verbose_name="Запустил",
    )
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_RUNNING,
        db_index=True, verbose_name="Статус",
    )
    prompt = models.ForeignKey(
        Prompt, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="lab_runs", verbose_name="Промпт",
    )
    prompt_id_snapshot = models.PositiveBigIntegerField(
        null=True, blank=True, verbose_name="ID промпта (снимок)",
    )
    prompt_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Имя промпта (снимок)")
    prompt_text = models.TextField(blank=True, default="", verbose_name="Текст промпта (снимок)")
    base_prompt_text = models.TextField(blank=True, default="", verbose_name="Общий промпт режима (снимок)")
    model_keys = models.JSONField(default=list, verbose_name="Модели (ключи)")
    model_titles = models.JSONField(default=list, verbose_name="Модели (подписи)")
    case_ids = models.JSONField(default=list, verbose_name="Кейсы (id)")
    case_count = models.PositiveIntegerField(default=0, verbose_name="Кейсов")
    ui_language = models.CharField(max_length=8, default="ru", verbose_name="Язык интерфейса")
    include_eval_suffix = models.BooleanField(default=True, verbose_name="Добавлять строку КОДЫ")
    # --- Пакетный конвейер detect → fix → DL ---
    PIPELINE_DETECT = "detect"
    PIPELINE_DETECT_REPAIR = "detect_repair"
    PIPELINE_DETECT_REPAIR_TEST = "detect_repair_test"
    PIPELINE_CHOICES = (
        (PIPELINE_DETECT, "Только выявление ошибок"),
        (PIPELINE_DETECT_REPAIR, "Выявление + исправление"),
        (PIPELINE_DETECT_REPAIR_TEST, "Выявление + исправление + DL-тест"),
    )
    pipeline = models.CharField(
        max_length=24, choices=PIPELINE_CHOICES, default=PIPELINE_DETECT,
        db_index=True, verbose_name="Режим прогона",
    )
    FIXER_SAME = "same_model"
    FIXER_FIXED = "fixed_model"
    FIXER_ORACLE = "oracle"
    FIXER_MODE_CHOICES = (
        (FIXER_SAME, "Та же модель, что и детектор"),
        (FIXER_FIXED, "Отдельная модель"),
        (FIXER_ORACLE, "Oracle: эталонные метки"),
    )
    fixer_mode = models.CharField(
        max_length=16, choices=FIXER_MODE_CHOICES, default=FIXER_SAME,
        verbose_name="Режим фиксера",
    )
    fixer_model_key = models.CharField(max_length=128, blank=True, default="", verbose_name="Модель фиксера")
    fixer_model_title = models.CharField(max_length=255, blank=True, default="", verbose_name="Модель фиксера (подпись)")
    fixer_prompt_text = models.TextField(blank=True, default="", verbose_name="Промпт фиксера (снимок)")
    max_repair_attempts = models.PositiveSmallIntegerField(default=1, verbose_name="Попыток исправления")
    REFERENCE_AUTO = "auto"
    REFERENCE_REQUIRE = "require"
    REFERENCE_IGNORE = "ignore"
    REFERENCE_MODE_CHOICES = (
        (REFERENCE_AUTO, "Если есть — использовать"),
        (REFERENCE_REQUIRE, "Только с правильной программой"),
        (REFERENCE_IGNORE, "Не использовать"),
    )
    reference_mode = models.CharField(
        max_length=16, choices=REFERENCE_MODE_CHOICES, default=REFERENCE_AUTO,
        verbose_name="Правильная программа",
    )
    EXECUTOR_INLINE = "inline"
    EXECUTOR_WORKER = "worker"
    EXECUTOR_CHOICES = (
        (EXECUTOR_INLINE, "В процессе web"),
        (EXECUTOR_WORKER, "Worker-контейнер"),
    )
    executor = models.CharField(
        max_length=16, choices=EXECUTOR_CHOICES, default=EXECUTOR_INLINE,
        db_index=True, verbose_name="Исполнитель",
    )
    heartbeat_at = models.DateTimeField(
        null=True, blank=True, verbose_name="Heartbeat worker",
    )
    source_kind = models.CharField(
        max_length=16, choices=FindErrorImportBatch.SOURCE_CHOICES,
        default=FindErrorImportBatch.SOURCE_MANUAL, verbose_name="Источник кейсов",
    )
    import_batch = models.ForeignKey(
        FindErrorImportBatch, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="lab_runs", verbose_name="Импорт",
    )
    dl_session_fingerprint = models.CharField(
        max_length=64, blank=True, default="", verbose_name="Отпечаток DLSID",
    )
    dl_error = models.TextField(blank=True, default="", verbose_name="Ошибка DL-этапа")
    queue_total = models.PositiveIntegerField(default=0, verbose_name="Всего шагов")
    queue_done = models.PositiveIntegerField(default=0, verbose_name="Выполнено шагов")
    current_case_ref = models.CharField(max_length=512, blank=True, default="", verbose_name="Текущий кейс")
    current_model_key = models.CharField(max_length=128, blank=True, default="", verbose_name="Текущая модель")
    started_at = models.DateTimeField(auto_now_add=True, verbose_name="Начат")
    finished_at = models.DateTimeField(null=True, blank=True, verbose_name="Завершён")
    error_message = models.TextField(blank=True, default="", verbose_name="Ошибка")
    report = models.JSONField(default=dict, blank=True, verbose_name="Отчёт")
    run_params = models.JSONField(default=dict, blank=True, verbose_name="Параметры запуска")

    class Meta:
        db_table = "ai_prompt_lab_run"
        verbose_name = "Прогон лаборатории промптов"
        verbose_name_plural = "Прогоны лаборатории промптов"
        ordering = ("-started_at",)
        indexes = [
            models.Index(fields=["status", "started_at"], name="ai_lab_run_status_started_idx"),
        ]

    def __str__(self):
        return f"{self.run_id} ({self.get_status_display()})"


class PromptLabResult(models.Model):
    """Результат пары «модель × кейс» в прогоне лаборатории."""

    STATUS_OK = "ok"
    STATUS_ERROR = "error"
    STATUS_CHOICES = ((STATUS_OK, "OK"), (STATUS_ERROR, "Ошибка"))

    run = models.ForeignKey(
        PromptLabRun, on_delete=models.CASCADE, related_name="results",
        verbose_name="Прогон",
    )
    case = models.ForeignKey(
        FindErrorCase, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="lab_results", verbose_name="Кейс",
    )
    case_ref = models.CharField(max_length=512, blank=True, default="", verbose_name="Ссылка кейса (снимок)")
    case_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Имя кейса (снимок)")
    group_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Группа (снимок)")
    model_key = models.CharField(max_length=128, verbose_name="Модель")
    model_title = models.CharField(max_length=255, blank=True, default="", verbose_name="Модель (подпись)")
    sent_at = models.DateTimeField(
        default=timezone.now, verbose_name="Отправлено",
        help_text="Когда запрос к модели был отправлен; без секунд в таблице.",
    )
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_OK, verbose_name="Статус",
    )
    error_message = models.TextField(blank=True, default="", verbose_name="Ошибка")
    message = models.TextField(blank=True, default="", verbose_name="Отправленное сообщение")
    raw_response = models.TextField(blank=True, default="", verbose_name="Ответ модели")
    parsed_codes = models.JSONField(default=list, blank=True, verbose_name="Найденные коды")
    expected_codes = models.JSONField(default=list, blank=True, verbose_name="Ожидаемые коды")
    matched_codes = models.JSONField(default=list, blank=True, verbose_name="Совпавшие коды")
    missed_codes = models.JSONField(default=list, blank=True, verbose_name="Пропущенные коды")
    extra_codes = models.JSONField(default=list, blank=True, verbose_name="Лишние коды")
    exact_match = models.BooleanField(default=False, verbose_name="Точное совпадение")
    precision = models.FloatField(null=True, blank=True, verbose_name="Precision")
    recall = models.FloatField(null=True, blank=True, verbose_name="Recall")
    f1 = models.FloatField(null=True, blank=True, verbose_name="F1")
    duration_seconds = models.FloatField(default=0.0, verbose_name="Длительность, с")
    tokens = models.PositiveIntegerField(default=0, verbose_name="Токены")
    tokens_prompt = models.PositiveIntegerField(default=0, verbose_name="Токены промпта")
    # --- Пакетный конвейер ---
    labels_status = models.CharField(
        max_length=16, default="known",
        choices=(("known", "Известны"), ("unknown", "Не размечены")),
        verbose_name="Разметка (снимок)",
    )
    METRICS_SCORED = "scored"
    METRICS_UNSCORED = "unscored"
    METRICS_INVALID = "invalid"
    METRICS_STATUS_CHOICES = (
        (METRICS_SCORED, "Оценено"),
        (METRICS_UNSCORED, "Нет разметки"),
        (METRICS_INVALID, "Не ошибочная программа"),
    )
    metrics_status = models.CharField(
        max_length=16, default=METRICS_SCORED,
        choices=METRICS_STATUS_CHOICES,
        verbose_name="Статус метрик",
    )
    format_ok = models.BooleanField(default=False, verbose_name="Строка КОДЫ найдена")
    unknown_codes = models.JSONField(default=list, blank=True, verbose_name="Коды вне каталога")
    reference_used = models.BooleanField(default=False, verbose_name="Подана правильная программа")
    reference_source = models.CharField(
        max_length=32, blank=True, default="", verbose_name="Источник правильной программы",
    )
    fixer_model_key = models.CharField(max_length=128, blank=True, default="", verbose_name="Модель фиксера")
    fixer_model_title = models.CharField(max_length=255, blank=True, default="", verbose_name="Модель фиксера (подпись)")
    FIX_STATUS_SKIPPED = "skipped"
    FIX_STATUS_OK = "ok"
    FIX_STATUS_ERROR = "error"
    FIX_STATUS_NO_ERRORS = "no_errors"
    FIX_STATUS_NO_OP = "no_op"
    FIX_STATUS_CHOICES = (
        (FIX_STATUS_SKIPPED, "Не запускался"),
        (FIX_STATUS_OK, "Исправлен"),
        (FIX_STATUS_ERROR, "Ошибка фиксера"),
        (FIX_STATUS_NO_ERRORS, "Детектор не нашёл ошибок"),
        (FIX_STATUS_NO_OP, "Код не изменился"),
    )
    fix_status = models.CharField(
        max_length=16, choices=FIX_STATUS_CHOICES, default=FIX_STATUS_SKIPPED,
        db_index=True, verbose_name="Статус исправления",
    )
    fix_error = models.TextField(blank=True, default="", verbose_name="Ошибка фиксера")
    fixed_code = models.TextField(blank=True, default="", verbose_name="Исправленный код")
    fix_attempts = models.PositiveSmallIntegerField(default=0, verbose_name="Попыток исправления")
    fix_duration_seconds = models.FloatField(default=0.0, verbose_name="Длительность фиксера, с")
    fix_tokens = models.PositiveIntegerField(default=0, verbose_name="Токены фиксера")
    baseline_status = models.CharField(
        max_length=16, default="unknown",
        choices=(
            ("unknown", "Не проверялась"),
            ("passed", "Прошла DL"),
            ("failed", "Не прошла DL"),
            ("error", "Ошибка проверки"),
        ),
        verbose_name="Baseline (снимок)",
    )
    DL_STATUS_NOT_RUN = "not_run"
    DL_STATUS_SKIPPED = "skipped"
    DL_STATUS_PASSED = "passed"
    DL_STATUS_FAILED = "failed"
    DL_STATUS_ERROR = "error"
    DL_STATUS_TIMEOUT = "timeout"
    DL_STATUS_UNAUTHORIZED = "unauthorized"
    DL_STATUS_CHOICES = (
        (DL_STATUS_NOT_RUN, "Не запускался"),
        (DL_STATUS_SKIPPED, "Пропущен"),
        (DL_STATUS_PASSED, "Прошёл"),
        (DL_STATUS_FAILED, "Не прошёл"),
        (DL_STATUS_ERROR, "Ошибка"),
        (DL_STATUS_TIMEOUT, "Таймаут"),
        (DL_STATUS_UNAUTHORIZED, "Нет сессии DL"),
    )
    dl_status = models.CharField(
        max_length=16, choices=DL_STATUS_CHOICES, default=DL_STATUS_NOT_RUN,
        db_index=True, verbose_name="DL-тест",
    )
    dl_comment = models.TextField(blank=True, default="", verbose_name="Комментарий DL")
    dl_failure_reason = models.CharField(max_length=32, blank=True, default="", verbose_name="Причина провала DL")
    dl_queue_id = models.PositiveIntegerField(null=True, blank=True, verbose_name="DL queueId")
    dl_tests = models.JSONField(default=list, blank=True, verbose_name="Проваленные тесты")
    dl_attempts = models.PositiveSmallIntegerField(default=0, verbose_name="Попыток DL")
    oracle = models.BooleanField(default=False, verbose_name="Oracle-режим")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создан")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлён")

    class Meta:
        db_table = "ai_prompt_lab_result"
        verbose_name = "Результат лаборатории промптов"
        verbose_name_plural = "Результаты лаборатории промптов"
        ordering = ("case_ref", "model_key")
        constraints = [
            models.UniqueConstraint(
                fields=("run", "model_key", "case"), name="ai_lab_result_run_model_case_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["run", "model_key"], name="ai_lab_result_run_model_idx"),
            models.Index(fields=["run", "case"], name="ai_lab_result_run_case_idx"),
        ]

    def __str__(self):
        return f"{self.model_key} × {self.case_name or self.case_ref}"


class TaskSolution(models.Model):
    """Кэш решённых задач «Реши задачу» (узел DL + язык → проверенный код).

    Записи создаются только когда пользователь сам отправил сгенерированный
    код на тестирование со страницы «Реши задачу» (HTTP send-solution; ARM и
    прочие прогоны кэш не пишут). После успешного тестирования (verdict =
    passed) код отдаётся из кэша всем, кто повторно запросит ту же задачу на
    том же языке, — без вызова модели. ``queue_id`` — активный poll DL
    (send-solution → get-solution-result); после финального вердикта
    сбрасывается. ``model_key`` — модель, сгенерировавшая код (из
    AIRequestLog последней успешной генерации для узла).
    """

    VERDICT_PENDING = "pending"
    VERDICT_PASSED = "passed"
    VERDICT_FAILED = "failed"

    VERDICT_CHOICES = (
        (VERDICT_PENDING, "Тестируется"),
        (VERDICT_PASSED, "Тестирование пройдено"),
        (VERDICT_FAILED, "Тестирование не пройдено"),
    )

    task_node_id = models.PositiveIntegerField(db_index=True, verbose_name="ID задачи DL")
    # Курс, в контексте которого задача тестировалась (из send-solution).
    # Нужен для пользовательской ссылки на задачу: /task.jsp?nid=…&cid=…
    # (admin-вьювер fullTaskviewer не используется — просмотр от имени админа).
    course_id = models.IntegerField(null=True, blank=True, verbose_name="ID курса DL")
    # Путь задачи в дереве задач DL (get-task-info → path при известном
    # курсе), напр. «Программирование\Циклы\Сумма». Заполняется best-effort
    # при отправке решения на тестирование; старые записи получают путь при
    # повторном решении той же задачи.
    tree_path = models.CharField(
        max_length=512, blank=True, default="", verbose_name="Путь в дереве задач DL",
    )
    programming_language_id = models.IntegerField(null=True, blank=True, verbose_name="ID языка программирования")
    file_extension = models.CharField(max_length=16, blank=True, default="", verbose_name="Расширение файла")
    code = models.TextField(verbose_name="Код решения")
    verdict = models.CharField(max_length=16, choices=VERDICT_CHOICES, default=VERDICT_PENDING, verbose_name="Вердикт")
    dl_comment = models.TextField(blank=True, default="", verbose_name="Комментарий DL")
    model_key = models.CharField(max_length=128, blank=True, default="", verbose_name="Ключ модели")
    model_title = models.CharField(max_length=255, blank=True, default="", verbose_name="Название модели")
    # Контекст последней генерации решения (как в AIRequestLog — id + имя).
    topic_id = models.IntegerField(null=True, blank=True, verbose_name="ID темы")
    topic_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Тема")
    prompt_id = models.IntegerField(null=True, blank=True, verbose_name="ID промпта")
    prompt_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Промпт")
    queue_id = models.PositiveIntegerField(null=True, blank=True, db_index=True, verbose_name="Queue ID DL")
    test_log = models.ForeignKey(
        "AIRequestLog", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="task_solutions", verbose_name="Запись журнала тестирования",
    )
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name="Отправлен на тестирование")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="task_solutions", verbose_name="Пользователь",
    )
    external_user_id = models.CharField(max_length=255, blank=True, default="", verbose_name="ID пользователя dl.gsu.by")
    times_used = models.PositiveIntegerField(default=0, verbose_name="Сколько раз выдавался из кэша")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создан")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлён")

    class Meta:
        db_table = "ai_task_solution"
        verbose_name = "Решённая задача (кэш кода)"
        verbose_name_plural = "Решённые задачи (кэш кода)"
        ordering = ("-updated_at",)
        indexes = [
            models.Index(fields=["updated_at"], name="ai_task_solution_updated_idx"),
            # Поиск по id/модели/теме/промпту (icontains) — триграммы, 0079.
            GinIndex(
                OpClass(Upper("external_user_id"), "gin_trgm_ops"),
                name="ai_tsol_extid_trgm_idx",
            ),
            GinIndex(
                OpClass(Upper("model_key"), "gin_trgm_ops"),
                name="ai_tsol_model_trgm_idx",
            ),
            GinIndex(
                OpClass(Upper("topic_name"), "gin_trgm_ops"),
                name="ai_tsol_topic_trgm_idx",
            ),
            GinIndex(
                OpClass(Upper("prompt_name"), "gin_trgm_ops"),
                name="ai_tsol_prompt_trgm_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["task_node_id", "programming_language_id"],
                name="unique_task_solution_node_lang",
            ),
        ]

    def __str__(self):
        lang = self.programming_language_id or "-"
        return f"Задача {self.task_node_id} ({lang}): {self.verdict}"


class TaskLanguageStatus(models.Model):
    """Флаг решённости задачи курса DL для конкретного языка (дерево ARM).

    Заполняется отдельным прогоном по DL ``POST /restapi/get-solutions``
    (см. ``ai/services/task_language_status.py``): агрегируются все посылки,
    доступные DLSID-сессии (админ DL видит всех пользователей курса).
    Дерево читает ТОЛЬКО эти флаги — запросов к DL при отрисовке/смене языка нет.

    Статусы:
      * 0 — посылок не было (или флаг ещё ни разу не заполнялся) — серый;
      * 1 — есть хотя бы одно решение с ``isCorrect=true`` — зелёный;
      * 2 — посылки были, но верных нет — красный.
    """

    STATUS_NOT_ATTEMPTED = 0
    STATUS_SOLVED = 1
    STATUS_ATTEMPTED = 2

    STATUS_CHOICES = (
        (STATUS_NOT_ATTEMPTED, "Не решалась"),
        (STATUS_SOLVED, "Решена"),
        (STATUS_ATTEMPTED, "Были попытки, не решена"),
    )

    course_id = models.IntegerField(db_index=True, verbose_name="ID курса DL")
    node_id = models.PositiveIntegerField(db_index=True, verbose_name="ID задачи DL")
    programming_language_id = models.IntegerField(
        db_index=True, verbose_name="ID языка программирования",
    )
    # Расширение на момент прогона: /get-solutions фильтрует именно по нему.
    file_extension = models.CharField(
        max_length=16, blank=True, default="", verbose_name="Расширение файла",
    )
    status = models.PositiveSmallIntegerField(
        choices=STATUS_CHOICES, default=STATUS_NOT_ATTEMPTED, verbose_name="Статус",
    )
    solutions_total = models.PositiveIntegerField(default=0, verbose_name="Всего посылок")
    solutions_correct = models.PositiveIntegerField(default=0, verbose_name="Верных посылок")
    refreshed_at = models.DateTimeField(
        null=True, blank=True, verbose_name="Обновлён по DL",
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлён")

    class Meta:
        db_table = "ai_task_language_status"
        verbose_name = "Статус задачи по языку"
        verbose_name_plural = "Статусы задач по языкам"
        ordering = ("course_id", "programming_language_id", "node_id")
        constraints = [
            models.UniqueConstraint(
                fields=["course_id", "node_id", "programming_language_id"],
                name="unique_task_lang_status_course_node_lang",
            ),
        ]
        indexes = [
            models.Index(
                fields=["course_id", "programming_language_id"],
                name="ai_task_lang_status_lookup_idx",
            ),
        ]

    def __str__(self):
        return (
            f"Курс {self.course_id}, задача {self.node_id}, "
            f"язык {self.programming_language_id}: {self.get_status_display()}"
        )


class AIAppSettings(models.Model):
    """Глобальная настройка приложения AI (singleton-модель).

    Хранит флаг включения/выключения AI-функциональности.
    Модель имеет фиксированный pk=1 — только одна строка в таблице.
    """
    is_enabled = models.BooleanField(default=True, verbose_name="Включено")
    # Гостевой вход: посетитель без cookie DLSID автоматически получает
    # локальную гостевую учётку (GuestAccessAccount) вместо редиректа на
    # dl.gsu.by. Выключено по умолчанию — открывается вручную из админки.
    guest_access_enabled = models.BooleanField(
        default=False,
        verbose_name="Гостевой вход без dl.gsu.by",
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлён")
    class Meta:
        verbose_name = "Настройки ИИ-приложения"
        verbose_name_plural = "Настройки ИИ-приложения"

    # Кэш «одиночных» настроек: get_solo() зовётся на каждый рендер страницы и
    # на подключение WebSocket. 30 с — достаточно,
    # чтобы снять повторные SELECT'ы, и мало, чтобы рассинхрон с админкой был
    # заметен; save()/delete() сбрасывают ключ немедленно.
    CACHE_KEY = "ai:app_settings:solo"
    CACHE_TTL = 30
    # Ссылка на change-форму синглтона в навигации админки (ai/admin/site.py).
    NAV_URL_CACHE_KEY = "ai:app_settings:nav_url"

    def save(self, *args, **kwargs):
        # Keep a single row for global app state.
        self.pk = 1
        super().save(*args, **kwargs)
        self._invalidate_cache()

    def delete(self, *args, **kwargs):
        result = super().delete(*args, **kwargs)
        self._invalidate_cache()
        return result

    @classmethod
    def _invalidate_cache(cls):
        from django.core.cache import cache
        cache.delete_many([cls.CACHE_KEY, cls.NAV_URL_CACHE_KEY])

    @classmethod
    def get_solo(cls):
        import copy

        from .services.cache_epochs import cached_call

        obj = cached_call(cls.CACHE_KEY, lambda: cls.objects.get_or_create(pk=1)[0], cls.CACHE_TTL)
        # Копия: вызывающий код мутирует атрибуты перед save(), и закэшированный
        # объект не должен меняться.
        return copy.copy(obj)

    def __str__(self):
        return "AI app settings"


class AIModelHealthRun(models.Model):
    """Один прогон проверки доступности всех AI-моделей за конкретную дату.

    Запускается планировщиком в ai/services/model_health.py (ежедневно в 04:00 МСК).
    Содержит сводный статус и временные метки начала/окончания.
    """
    STATUS_RUNNING = "running"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"

    STATUS_CHOICES = (
        (STATUS_RUNNING, "Running"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_FAILED, "Failed"),
    )

    window_date = models.DateField(unique=True, verbose_name="Окно проверки")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_RUNNING, verbose_name="Статус")
    started_at = models.DateTimeField(default=timezone.now, verbose_name="Начат")
    finished_at = models.DateTimeField(null=True, blank=True, verbose_name="Завершён")
    error_message = models.TextField(blank=True, default="", verbose_name="Текст ошибки")

    class Meta:
        verbose_name = "Прогон проверки моделей"
        verbose_name_plural = "Прогоны проверки моделей"
        ordering = ("-window_date",)

    def __str__(self):
        return f"{self.window_date} ({self.status})"


class AIModelAvailability(models.Model):
    """Запись о доступности конкретной AI-модели за определённую дату.

    Создаётся в рамках AIModelHealthRun. Хранит флаг доступности, время отклика,
    HTTP-код последней проверки и сообщение об ошибке (если есть).
    Одна запись на (model_key, window_date).
    """
    model_key = models.CharField(max_length=128, db_index=True, verbose_name="Ключ модели")
    model_title = models.CharField(max_length=255, verbose_name="Модель")
    is_available = models.BooleanField(default=False, verbose_name="Доступна")
    window_date = models.DateField(db_index=True, verbose_name="Окно проверки")
    checked_at = models.DateTimeField(auto_now=True, verbose_name="Проверена")
    response_time_ms = models.PositiveIntegerField(null=True, blank=True, verbose_name="Время ответа, мс")
    last_http_code = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name="Код ответа")
    last_message = models.TextField(blank=True, default="", verbose_name="Сообщение")

    class Meta:
        verbose_name = "Доступность модели"
        verbose_name_plural = "Доступность моделей"
        ordering = ("model_title",)
        constraints = [
            models.UniqueConstraint(
                fields=("model_key", "window_date"),
                name="ai_model_availability_key_window_uniq",
            )
        ]

    def __str__(self):
        return f"{self.model_key}: {'up' if self.is_available else 'down'}"


class AIRequestLog(models.Model):
    """Журнал запросов к AI-моделям через WebSocket или ARM.

    Фиксирует кто, когда, в каком режиме (chat/solve/find_error/arm),
    к какой модели обращался, сколько токенов потрачено, какой получен ответ
    и контекст запроса (язык программирования, тема, промпт, DL-задача).
    Используется для отчётов и отладки.
    """
    STATUS_SUCCESS = "success"
    STATUS_ERROR = "error"

    STATUS_CHOICES = (
        (STATUS_SUCCESS, "Success"),
        (STATUS_ERROR, "Error"),
    )

    SOURCE_WEBSOCKET = "websocket"
    SOURCE_ARM = "arm"
    SOURCE_HTTP = "http"

    SOURCE_CHOICES = (
        (SOURCE_WEBSOCKET, "WebSocket"),
        (SOURCE_ARM, "ARM"),
        (SOURCE_HTTP, "HTTP"),
    )

    MODE_CHAT = "chat"
    MODE_SOLVE = "solve"
    MODE_FIND_ERROR = "find_error"
    MODE_ARM = "arm"
    MODE_BATCH_SOLVE = "batch_solve"
    MODE_PROMPT_DEBUG = "prompt_debug"
    MODE_FIND_ERROR_BATCH = "find_error_batch"
    MODE_TESTING = "testing"

    MODE_CHOICES = (
        (MODE_CHAT, "Чат"),
        (MODE_SOLVE, "Решить задачу"),
        (MODE_FIND_ERROR, "Найти ошибку"),
        (MODE_ARM, "ARM"),
        (MODE_BATCH_SOLVE, "Пакетное решение"),
        (MODE_PROMPT_DEBUG, "Отладка промтов"),
        (MODE_FIND_ERROR_BATCH, "Пакетный поиск ошибок"),
        (MODE_TESTING, "Тестирование"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="ai_request_logs",
        verbose_name="Пользователь",
    )
    external_user_id = models.CharField(max_length=255, blank=True, db_index=True, verbose_name="ID пользователя dl.gsu.by")
    username = models.CharField(max_length=255, blank=True, verbose_name="Логин")
    user_full_name = models.CharField(max_length=500, blank=True, verbose_name="ФИО")
    client_id = models.CharField(max_length=255, blank=True, verbose_name="ID клиента")
    source = models.CharField(max_length=32, choices=SOURCE_CHOICES, default=SOURCE_WEBSOCKET, verbose_name="Источник")
    mode = models.CharField(max_length=16, choices=MODE_CHOICES, blank=True, default="", verbose_name="Режим")
    sent_at = models.DateTimeField(verbose_name="Отправлен")
    received_at = models.DateTimeField(null=True, blank=True, verbose_name="Получен")
    duration_seconds = models.FloatField(null=True, blank=True, verbose_name="Время ответа, с")
    model_names = models.JSONField(default=list, blank=True, verbose_name="Модели")
    message = models.TextField(blank=True, verbose_name="Запрос")
    response_text = models.TextField(blank=True, verbose_name="Ответ модели")
    tokens = models.PositiveIntegerField(null=True, blank=True, verbose_name="Токенов")
    # Токены ПРОМПТА (вход). «tokens» — completion (ответ модели). Итог =
    # tokens + tokens_prompt (см. ai/services/token_usage.py). Null = провайдер
    # не отдал счётчик (тогда честно 0, а не выдуманное число).
    tokens_prompt = models.PositiveIntegerField(null=True, blank=True, verbose_name="Токенов (промпт)")
    # ID batch-прогона для записей пакетного решения (индексированная замена
    # парсинга «Batch solve run <id>» из текста сообщения).
    batch_run_id = models.CharField(max_length=64, blank=True, default="", db_index=True, verbose_name="ID пакетного прогона")
    # ID прогона «Пакетного поиска ошибок» (PromptLabRun.run_id). Отдельная
    # колонка, а не batch_run_id: журнал по ней отличает строку прогона от
    # AIModelTestRun и подтягивает статистику из PromptLabResult.
    lab_run_id = models.CharField(max_length=32, blank=True, default="", db_index=True, verbose_name="ID прогона поиска ошибок")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_ERROR, verbose_name="Статус")
    error_message = models.TextField(blank=True, verbose_name="Текст ошибки")

    # Context selected by the user (programming task pages and ARM)
    programming_language_id = models.IntegerField(null=True, blank=True, verbose_name="ID языка")
    programming_language_name = models.CharField(max_length=255, blank=True, verbose_name="Язык программирования")
    topic_id = models.IntegerField(null=True, blank=True, verbose_name="ID темы")
    topic_name = models.CharField(max_length=255, blank=True, verbose_name="Тема")
    prompt_id = models.IntegerField(null=True, blank=True, verbose_name="ID промпта")
    prompt_name = models.CharField(max_length=255, blank=True, verbose_name="Промпт")

    # DL task context (for solve / find-error modes with a DL task)
    task_node_id = models.PositiveIntegerField(null=True, blank=True, db_index=True, verbose_name="ID задачи DL")
    task_name = models.CharField(max_length=512, blank=True, default="", verbose_name="Задача")

    class Meta:
        db_table = "ai_airequestlog"
        verbose_name = "Журнал запросов к ИИ"
        verbose_name_plural = "Журнал запросов к ИИ"
        ordering = ("-sent_at",)
        indexes = [
            # Журнал растёт быстро, а читается всегда «по времени» (Meta.ordering
            # = -sent_at) и с фильтрами. Без индексов каждая загрузка журнала/
            # дневного отчёта/контроля токенов делала сортировку по всей
            # таблице. Составные индексы покрывают типовые фильтры
            # (режим / источник / статус) + срез по дате.
            models.Index(fields=["sent_at"], name="ai_request_log_sent_idx"),
            models.Index(fields=["mode", "sent_at"], name="ai_request_log_mode_sent_idx"),
            models.Index(fields=["source", "sent_at"], name="ai_request_log_source_sent_idx"),
            models.Index(fields=["status", "sent_at"], name="ai_request_log_status_sent_idx"),
            # Поиск по фамилии/логину/id — expression-индексы на UPPER(col)
            # с триграммами: Django генерирует для icontains предикат
            # UPPER(col::text) LIKE UPPER(%p%), и обычный индекс по колонке
            # его НЕ обслуживает. Postgres-специфичные (gin_trgm_ops) —
            # в БД создаёт миграция 0069 (на SQLite индексы не создаются).
            GinIndex(
                OpClass(Upper("user_full_name"), "gin_trgm_ops"),
                name="ai_log_uname_trgm_idx",
            ),
            GinIndex(
                OpClass(Upper("username"), "gin_trgm_ops"),
                name="ai_log_login_trgm_idx",
            ),
            GinIndex(
                OpClass(Upper("external_user_id"), "gin_trgm_ops"),
                name="ai_log_extid_trgm_idx",
            ),
            # Журнал запросов: срез по пользователю/статусу с порядком по sent_at
            # (ai/admin/request_logs.py). Без составного индекса — скан всей
            # истории пользователя.
            models.Index(
                fields=["user", "status", "sent_at"],
                name="ai_log_user_status_sent_idx",
            ),
            # Фильтр журнала по модели (`model_names__contains=[model]`,
            # jsonb @> …): без GIN это seq-scan по всей таблице.
            GinIndex(
                OpClass("model_names", name="jsonb_path_ops"),
                name="ai_log_model_names_gin_idx",
            ),
        ]

    def __str__(self):
        return f"{self.sent_at} — {self.user_full_name or self.username or self.external_user_id}"


class AIPinnedBatchRun(models.Model):
    """Закреплённый завершённый пакетный прогон (персонально для пользователя).

    Хранит пару (пользователь, запись журнала batch-solve) — ссылку на
    завершённый прогон «Пакетного решения» (source=arm), закреплённую кнопкой
    в журнале запросов или на «Настройке ИИ-приложения». Список закреплённых
    показывается на странице «Закреплённые пакетные решения» (пункт навигации
    под «Настройкой ИИ-приложения»); результаты прогона — та же ленивая
    развёртка (batch-snapshot), что в журнале.
    """
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="pinned_batch_runs",
        verbose_name="Кто закрепил",
    )
    log = models.ForeignKey(
        AIRequestLog,
        on_delete=models.CASCADE,
        related_name="pinned_by",
        verbose_name="Запись журнала (прогон)",
    )
    created_at = models.DateTimeField(default=timezone.now, verbose_name="Закреплён")

    class Meta:
        verbose_name = "Закреплённый пакетный прогон"
        verbose_name_plural = "Закреплённые пакетные прогоны"
        ordering = ("-created_at", "-id")
        constraints = [
            models.UniqueConstraint(
                fields=("user", "log"),
                name="ai_pinned_batch_run_user_log_uniq",
            )
        ]

    def __str__(self):
        return f"{self.user_id} → log {self.log_id}"


class DevTaskDirection(models.Model):
    code = models.SlugField(max_length=50, unique=True, verbose_name="Код")
    label = models.CharField(max_length=100, verbose_name="Название")
    is_active = models.BooleanField(default=True, verbose_name="Активно")
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["label"]

    def __str__(self):
        return self.label

class AIDevTask(models.Model):
    """Таск на доске задач для разработчиков (страница /ai/admin/tasks/).

    Два типа (kind): FRONT «Фронт работы» и WISH «Хотелки» — у каждого СВОЯ
    сквозная нумерация (priority_no) с №1, уникальная внутри вида
    (констрейнт по (kind, priority_no)); МЕНЬШЕ = ВАЖНЕЕ; выдаётся сервером
    при создании (max+1 внутри вида), менять порядок можно
    перетаскиванием строк (superuser/action.task_reorder → /tasks/reorder/
    перенумеровывает 1..N в пределах вида). Создаётся (название, описание,
    срок — ТЕКСТОМ: «До 2 недель» — никаких расчётных дат) тем, у кого есть
    action.task_create; закрыть — увод с доски (closed_at/closed_by,
    priority_no сбрасывается): таск ОСТАЁТСЯ в БД и попадает в архив
    (вкладка «Закрытые»), откуда суперюзер/action.task_close может
    вернуть его на доску (reopen). Разработчик забирает таск («Взять»):
    taken_by/taken_at пишутся атомарно
    (условный UPDATE, «первый успел»), у взятого таска в таблице — ФИО +
    группа + дата взятия, повторно взять нельзя. ModelAdmin не
    регистрируется — доска целиком кастомная страница (ai/admin/tasks.py).
    """

    class Kind(models.TextChoices):
        FRONT = "front", "Фронт работы"
        WISH = "wish", "Хотелки"

    title = models.CharField(max_length=200, verbose_name="Название")
    description = models.TextField(
        blank=True, default="", verbose_name="Описание"
    )
    estimate = models.CharField(
        max_length=100, blank=True, default="", verbose_name="Срок",
        help_text="Текстом: «До 2 недель», «До 4 дней»",
    )
    direction = models.CharField(
        "Направление работы",
        max_length=50,
        blank=True,
        default="",
        db_index=True,
    )
    kind = models.CharField(
        max_length=10, choices=Kind.choices, default=Kind.FRONT,
        verbose_name="Тип",
    )
    # Номер присваивается всем видам (max+1 внутри вида, миграция 0064);
    # NULL остаётся легаси-запасом. Уникальность — по (kind, priority_no),
    # частичный UniqueConstraint из Meta.constraints.
    priority_no = models.PositiveIntegerField(
        null=True, blank=True, verbose_name="Номер приоритета",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="created_dev_tasks",
        verbose_name="Кто создал",
    )
    taken_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="claimed_dev_tasks",
        verbose_name="Кто взял",
    )
    taken_at = models.DateTimeField(null=True, blank=True, verbose_name="Взят")
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="closed_dev_tasks",
        verbose_name="Кто закрыл",
    )
    closed_at = models.DateTimeField(null=True, blank=True, verbose_name="Закрыт")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создан")

    class Meta:
        verbose_name = "Таск (доска задач)"
        verbose_name_plural = "Таски (доска задач)"
        ordering = ("kind", "priority_no", "-created_at", "-id")
        indexes = [
            # Доска «Таски» сортирует по Meta.ordering и фильтрует по kind.
            models.Index(
                fields=["kind", "priority_no", "created_at", "id"],
                name="ai_dev_task_order_idx",
            ),
        ]
        constraints = [
            # «Цифры повторяться не могут» — уникальный номер ВНУТРИ вида
            # (фронт и хотелки нумеруются независимо, оба с №1).
            models.UniqueConstraint(
                fields=["kind", "priority_no"],
                condition=models.Q(priority_no__isnull=False),
                name="ai_dev_task_priority_no_uniq",
            ),
        ]

    def __str__(self):
        if self.priority_no is not None:
            number = f"№{self.priority_no}"
        else:
            number = f"{self.kind} без номера"
        suffix = f" (взял {self.taken_by_id})" if self.taken_by_id else ""
        return f"[{number}] {self.title}{suffix}"


class AIDevTaskDeveloperGrant(models.Model):
    """Маркер: членство в группе «Разработчик» выдано СИСТЕМОЙ при поручении.

    Суперюзер может поручить таск любому активному пользователю; чтобы
    исполнитель увидел доску, он автоматически зачисляется в группу
    «Разработчик». Эта строка запоминает, что членство выдано автоматически,
    а не вручную через «Группы доступа» — только такие членства снимаются,
    когда у человека не осталось активных тасков
    (``ai/services/task_developers.py`` — единственный владелец правила).
    Нет строки = членство ручное либо его нет: автоматика не вмешивается.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="ai_task_developer_grant",
        verbose_name="Пользователь",
    )
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="+",
        verbose_name="Кто поручил",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Выдано")

    class Meta:
        verbose_name = "Авто-роль «Разработчик» (таски)"
        verbose_name_plural = "Авто-роли «Разработчик» (таски)"

    def __str__(self):
        return f"авто-роль Разработчик: user {self.user_id}"


class AIAdminGroupPermission(models.Model):
    """Один ключ доступа, выдающийся группам «Групп доступа» (AIAccessGroup).

    Ключи сидируются миграцией (см. ai/core/constants.py). Разделы секций — для
    группировки чекбоксов на странице «Группы доступа»: page — вкладки
    админки, docs — главы документации, action — действия на страницах.
    """

    SECTION_PAGE = "page"
    SECTION_DOCS = "docs"
    SECTION_ACTION = "action"

    key = models.SlugField(max_length=50, unique=True, verbose_name="Ключ")
    label = models.CharField(max_length=200, verbose_name="Название")
    section = models.CharField(
        max_length=20, default=SECTION_PAGE,
        choices=[
            (SECTION_PAGE, "Страницы"),
            (SECTION_DOCS, "Документация"),
            (SECTION_ACTION, "Действия"),
        ],
        verbose_name="Раздел",
    )

    class Meta:
        verbose_name = "Право доступа (группы)"
        verbose_name_plural = "Права доступа (группы)"
        ordering = ("section", "key")

    def __str__(self):
        return self.key


class AIAccessGroup(models.Model):
    """Группа доступа: членам выдаются права ключами (AIAdminGroupPermission).

    Заменяет жёсткие проверки is_prompt_developer_user/Django-Group
    prompt_developer: все can_access_* резолвят ключи из групп юзера
    (ai/admin/permissions.py::user_access_keys); состав и права каждой
    группы редактируются суперюзером на странице «Группы доступа»
    (/ai/admin/ai-groups/, ai/admin/access_groups.py). Встроенные группы
    («Разработчик промптов», «Разработчик») сидируются миграцией; их нельзя
    удалить и переименовать, но права правятся на той же странице.
    """

    name = models.CharField(max_length=100, unique=True, verbose_name="Название")
    description = models.TextField(blank=True, default="", verbose_name="Описание")
    is_builtin = models.BooleanField(default=False, verbose_name="Встроенная")
    permissions = models.ManyToManyField(
        AIAdminGroupPermission, blank=True, related_name="access_groups",
        verbose_name="Права",
    )
    users = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name="ai_access_groups",
        verbose_name="Участники",
    )

    class Meta:
        verbose_name = "Группа доступа"
        verbose_name_plural = "Группы доступа"
        ordering = ("name",)

    def __str__(self):
        return self.name


class AICourseTreeCache(models.Model):
    """Сохранённое дерево курса dl.gsu.by (последняя успешная загрузка).

    get-node-tree у DL требует АКТИВНЫЙ курс в DL-сессии (courseID>0): у
    пользователя, который не «зашёл» в курс на dl.gsu.by, DL отвечает 403
    «Доступ запрещён» — и до вката бессрочного кэша дерево не грузилось НИ у
    кого. Redis-копия (dl_tree_stale) переживает TTL, но не переживает
    очистку Redis; эта таблица — последняя линия обороны: при успехе
    (load-tree) сюда пишется копия дерева, при отказе DL она отдаётся всем,
    поэтому «Пакетное решение» работает у всех после одной успешной загрузки.
    """

    course_id = models.PositiveIntegerField(
        unique=True, verbose_name="Курс DL (courseId)"
    )
    tree = models.JSONField(default=list, verbose_name="Дерево (JSON)")
    task_count = models.PositiveIntegerField(default=0, verbose_name="Задач в дереве")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлено")

    class Meta:
        verbose_name = "Кэш дерева курса DL"
        verbose_name_plural = "Кэши деревьев курсов DL"

    def __str__(self):
        return f"course {self.course_id} · {self.task_count} задач"


class AIModelTestRun(models.Model):
    """A persisted ARM multi-model run.

    The in-memory job dict in ``ai/runners/arm_runner.py`` is still used for live
    progress, but this model is the source of truth for completed runs and
    powers the per-model / per-topic summary tables. ``run_type`` distinguishes
    the single-prompt find-error runner (``single``) from the batch-over-tasks
    solver (``batch``); the latter keeps one run for many (task, model) pairs and
    stores the per-task topic/language snapshot on each ``AIModelTestResult``.
    ``run_params`` — снимок параметров формы на момент запуска (batch: node_ids,
    model_keys, file_extension, prompt_id, dl_test, ui_language, course_id;
    single: model_keys, interface_language, programming_language, topic, prompt,
    task_text, code_text) — для восстановления состояния формы при возврате
    на страницу прогона (``?run_id=``). ``paused`` — кооперативная пауза
    batch-прогона (вступает на границе пар); осиротевший paused-прогон
    (нет живого job) помечается «Процесс потерян», как и running.
    """

    STATUS_RUNNING = "running"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"
    STATUS_PAUSED = "paused"

    STATUS_CHOICES = (
        (STATUS_RUNNING, "Running"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_FAILED, "Failed"),
        (STATUS_CANCELLED, "Cancelled"),
        (STATUS_PAUSED, "Paused"),
    )

    RUN_TYPE_SINGLE = "single"
    RUN_TYPE_BATCH = "batch"
    RUN_TYPE_PROMPT_DEBUG = "prompt_debug"

    RUN_TYPE_CHOICES = (
        (RUN_TYPE_SINGLE, "Single (find-error)"),
        (RUN_TYPE_BATCH, "Batch (solve)"),
        (RUN_TYPE_PROMPT_DEBUG, "Prompt debug"),
    )

    run_id = models.CharField(max_length=64, unique=True, db_index=True, verbose_name="ID прогона")
    run_type = models.CharField(
        max_length=16, choices=RUN_TYPE_CHOICES, default=RUN_TYPE_SINGLE, db_index=True,
        verbose_name="Тип прогона",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="ai_model_test_runs",
        verbose_name="Пользователь",
    )
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_RUNNING, verbose_name="Статус")
    started_at = models.DateTimeField(default=timezone.now, verbose_name="Начат")
    finished_at = models.DateTimeField(null=True, blank=True, verbose_name="Завершён")
    message = models.TextField(blank=True, default="", verbose_name="Сообщение")
    error_message = models.TextField(blank=True, default="", verbose_name="Текст ошибки")
    report = models.JSONField(default=dict, blank=True, verbose_name="Отчёт")
    total_models = models.PositiveSmallIntegerField(default=0, verbose_name="Всего моделей")
    # Context selected by the user (mirrors AIRequestLog context fields).
    programming_language_id = models.IntegerField(null=True, blank=True, verbose_name="ID языка")
    programming_language_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Язык программирования")
    topic_id = models.IntegerField(null=True, blank=True, verbose_name="ID темы")
    topic_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Тема")
    prompt_id = models.IntegerField(null=True, blank=True, verbose_name="ID промпта")
    prompt_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Промпт")
    # ID курса DL, по которому загружалось дерево задач для batch-прогона.
    # Сохраняется для отображения в Журнале запросов (режим «Пакетное решение»,
    # поле «id дерева») и для проброса в send-solution как courseId.
    course_id = models.IntegerField(null=True, blank=True, verbose_name="ID курса DL")
    # Снимок параметров формы на момент запуска — для восстановления состояния
    # формы при возврате на страницу прогона (?run_id=). См. докстринг модели.
    run_params = models.JSONField(default=dict, blank=True, verbose_name="Параметры запуска (форма)")
    # Ручное название прогона, задаваемое при запуске на /arm/solve/. Хранится
    # на самом прогоне — журнал и таблица «Последние пакетные решения» читают
    # его без дополнительных связок.
    run_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Название прогона")
    # --- Исполнитель и live-прогресс для worker-контейнера ---
    EXECUTOR_INLINE = "inline"
    EXECUTOR_WORKER = "worker"
    EXECUTOR_CHOICES = (
        (EXECUTOR_INLINE, "В процессе web"),
        (EXECUTOR_WORKER, "Worker-контейнер"),
    )
    executor = models.CharField(
        max_length=16, choices=EXECUTOR_CHOICES, default=EXECUTOR_INLINE,
        db_index=True, verbose_name="Исполнитель",
    )
    heartbeat_at = models.DateTimeField(
        null=True, blank=True, verbose_name="Heartbeat worker",
    )
    progress_done = models.PositiveIntegerField(default=0, verbose_name="Выполнено пар")
    progress_total = models.PositiveIntegerField(default=0, verbose_name="Всего пар")
    current_task_name = models.CharField(
        max_length=512, blank=True, default="", verbose_name="Текущая задача",
    )
    current_model_key = models.CharField(
        max_length=128, blank=True, default="", verbose_name="Текущая модель",
    )

    class Meta:
        db_table = "ai_ai_model_test_run"
        verbose_name = "Прогон тестирования модели"
        verbose_name_plural = "Прогоны тестирования модели"
        ordering = ("-started_at",)
        indexes = [
            # Список прогонов всегда сортируется по -started_at; фильтр по
            # статусу («идущие/завершённые») — частый.
            models.Index(fields=["started_at"], name="ai_model_test_run_started_idx"),
            models.Index(fields=["status", "started_at"], name="ai_model_test_run_status_idx"),
            # Выборки «только batch-прогоны» (run_type) с сортировкой по дате.
            models.Index(fields=["run_type", "started_at"], name="ai_model_test_run_type_idx"),
        ]

    def __str__(self):
        return f"{self.run_id} ({self.status})"


class AIModelTestResult(models.Model):
    """Per-model result row within an `AIModelTestRun`.

    `status` is "ok"/"error" (matches the in-memory result_item shape); this is
    what the ARM summary table aggregates (percent solved, average response
    time) across runs. For batch-solve runs (`run.run_type == "batch"`) `task`
    links the row to a `Task`, `verdict` is the grading result
    ("solved"/"failed"/"skipped"), and the `*_snapshot` fields freeze the task's
    topic/programming-language at run time (the operator may reassign them
    later). `verdict` is NULL for legacy single find-error rows.
    """

    STATUS_OK = "ok"
    STATUS_ERROR = "error"

    STATUS_CHOICES = (
        (STATUS_OK, "OK"),
        (STATUS_ERROR, "Error"),
    )

    VERDICT_SOLVED = "solved"
    VERDICT_FAILED = "failed"
    VERDICT_SKIPPED = "skipped"

    VERDICT_CHOICES = (
        (VERDICT_SOLVED, "Решено"),
        (VERDICT_FAILED, "Не решено"),
        (VERDICT_SKIPPED, "Пропущено"),
    )

    # Ортогональная ось «почему пара не решена» (orthogonal to ``verdict``:
    # verdict отвечает «прошёл ли DL», failure_reason — «почему нет»).
    # solved ⇒ пустая строка; skipped ⇒ "skipped"; нераспознанный провал DL ⇒
    # "undefined" (честно: причина не опознана, а не «успех»).
    FR_MODEL_ERROR = "model_error"
    FR_NO_CODE = "no_code"
    FR_COMPILE_ERROR = "compile_error"
    FR_RUNTIME_ERROR = "runtime_error"
    FR_WRONG_ANSWER = "wrong_answer"
    FR_UNDEFINED = "undefined"
    FR_SKIPPED = "skipped"
    # DL отклонил отправку решения: сессия DLSID истекла/невалидна (HTTP 401).
    # Отдельная причина, а не «не распознана»: лечится обновлением DLSID.
    FR_DL_UNAUTHORIZED = "dl_unauthorized"

    FAILURE_REASON_CHOICES = (
        (FR_MODEL_ERROR, "Сбой ответа модели"),
        (FR_NO_CODE, "Не выкушен код"),
        (FR_COMPILE_ERROR, "Ошибка компиляции"),
        (FR_RUNTIME_ERROR, "Ошибка исполнения программы"),
        (FR_WRONG_ANSWER, "Неправильный ответ"),
        (FR_UNDEFINED, "Причина не распознана"),
        (FR_SKIPPED, "Пропущено"),
        (FR_DL_UNAUTHORIZED, "Ошибка DL: не авторизован"),
    )

    FAILURE_REASON_LABELS = dict(FAILURE_REASON_CHOICES)

    run = models.ForeignKey(
        AIModelTestRun,
        on_delete=models.CASCADE,
        related_name="results",
        verbose_name="Прогон",
    )
    task = models.ForeignKey(
        Task,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="test_results",
        verbose_name="Задача",
    )
    model_key = models.CharField(max_length=128, db_index=True, verbose_name="Ключ модели")
    model_title = models.CharField(max_length=255, verbose_name="Модель")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_OK, verbose_name="Статус")
    verdict = models.CharField(
        max_length=8, choices=VERDICT_CHOICES, null=True, blank=True, db_index=True,
        verbose_name="Вердикт",
    )
    # Причина провала (см. FAILURE_REASON_CHOICES). Пустая строка = solved.
    failure_reason = models.CharField(
        max_length=16, choices=FAILURE_REASON_CHOICES, null=True, blank=True,
        db_index=True, default="", verbose_name="Причина сбоя",
    )
    duration_seconds = models.FloatField(null=True, blank=True, verbose_name="Время ответа, с")
    tokens = models.PositiveIntegerField(null=True, blank=True, verbose_name="Токенов")
    # Токены промпта (вход) — «tokens» остаётся completion.
    tokens_prompt = models.PositiveIntegerField(null=True, blank=True, verbose_name="Токенов (промпт)")
    short_response = models.TextField(blank=True, default="", verbose_name="Краткий ответ")
    raw_response = models.TextField(blank=True, default="", verbose_name="Полный ответ")
    # Извлечённый чистый код модели (содержимое файла программы) для batch-solve.
    code = models.TextField(blank=True, default="", verbose_name="Код программы")
    # Итог DL-тестирования: полный comment из get-solution-result.
    dl_comment = models.TextField(blank=True, default="", verbose_name="DL: итог тестов")
    # Ошибка отправки/опроса DL (send-solution / get-solution-result).
    dl_error = models.TextField(blank=True, default="", verbose_name="DL: ошибка")
    # DL queue id из send-solution (0 — отправка не удалась).
    dl_queue_id = models.IntegerField(null=True, blank=True, verbose_name="DL: queueId")
    # Имя файла решения, отправленного в DL (контракт fileName): по умолчанию
    # подписанное — <модель>_<task_id>.<ext> («Gemma4_12345.mcp»), где task_id —
    # ID задачи DL из get-task-info (fallback — node_id узла дерева).
    # null=True и БЕЗ default — на SQLite это обычный ALTER TABLE ADD COLUMN:
    # пересоздание таблицы (default/не-null) падало бы на postgres-only
    # GinIndex модели (gin_trgm_ops) — см. миграцию 0071.
    dl_file_name = models.CharField(max_length=200, null=True, blank=True, verbose_name="DL: имя файла")
    # Входные данные и эталонный ответ проваленного теста (JSON-строка:
    # {"input": ..., "expected_output": ...}). Заполняется только для НЕ
    # решённых пар, которым DL разрешил выдачу теста (canGetData).
    dl_test_data = models.TextField(null=True, blank=True, verbose_name="DL: данные теста")
    # Машина (Дельта), на которой DL проверял решение: id и имя из
    # get-solution-result (deltaId/deltaName). Пусто — машина не назначена
    # или проверка не дошла до DL.
    delta_id = models.IntegerField(null=True, blank=True, verbose_name="DL: машина (id)")
    delta_name = models.CharField(max_length=255, blank=True, default="", verbose_name="DL: машина")
    # Снимок расширения файла задачи (для имени файла скачивания).
    file_extension_snapshot = models.CharField(max_length=16, blank=True, default="", verbose_name="Расширение (снимок)")
    # Snapshot of the task's topic / programming language at run time (batch runs).
    topic_id_snapshot = models.IntegerField(null=True, blank=True, verbose_name="ID темы (снимок)")
    topic_name_snapshot = models.CharField(max_length=255, blank=True, default="", verbose_name="Тема (снимок)")
    prog_lang_snapshot = models.CharField(max_length=255, blank=True, default="", verbose_name="Язык программирования (снимок)")
    # Снимок фактически использованного промпта пары (при старте «по
    # привязке» у задачи свой промпт; легаси-строки и прогоны без привязок —
    # NULL/пусто, отображается «—»).
    prompt_id = models.IntegerField(null=True, blank=True, verbose_name="ID промпта (снимок)")
    prompt_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Промпт (снимок)")
    # Ответ модели оборван потолком генерации провайдера (Ollama num_predict /
    # SambaNova max_tokens — стрим остановлен ровно на лимите;
    # is_output_truncated). Ретрай с припиской «сразу код» уже сделан во время
    # прогона; пара помечается чинно, потому что часть ответа реально потеряна.
    truncated = models.BooleanField(default=False, verbose_name="Ответ обрезан")
    # Отладка промтов (`run.run_type == "prompt_debug"`): попытки пары,
    # дополнения промпта, факт коммита и результат проверочного прохода.
    # Контракт — ai/services/prompt_debug.py::empty_payload.
    # Nullable и БЕЗ Python-default: на SQLite AddField с default пересоздаёт
    # таблицу, а у модели есть postgres-only GinIndex (gin_trgm_ops) —
    # пересоздание падает на "gin_trgm_ops" (та же причина, что у updated_at).
    # Читатели всегда берут ``... or {}``.
    prompt_debug = models.JSONField(
        null=True, blank=True, verbose_name="Отладка промпта",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создан")
    # Время последнего обновления строки. Повтор пары перезаписывает её через
    # update_or_create → updated_at меняется, created_at остаётся прежним.
    # По updated_at результаты сортируются «свежие сверху» (см.
    # arm_runner._sort_results_fresh_first).
    #
    # Пишется ЯВНО (не auto_now): на SQLite добавление auto_now-поля
    # пересоздаёт таблицу, а у этой модели в Meta.indexes есть
    # postgres-only GinIndex (gin_trgm_ops) — пересоздание падало бы с
    # «near "gin_trgm_ops": syntax error». Пишет писатель строки
    # (arm_runner._write_pair_row).
    updated_at = models.DateTimeField(null=True, blank=True, verbose_name="Обновлён")

    class Meta:
        db_table = "ai_ai_model_test_result"
        verbose_name = "Результат тестирования модели"
        verbose_name_plural = "Результаты тестирования модели"
        ordering = ("model_title",)
        indexes = [
            # Сортировка результатов по названию модели (Meta.ordering) и
            # выборка «результаты одного прогона» — обе без индекса
            # сортировали весь результат прогона на каждой загрузке.
            models.Index(fields=["model_title"], name="ai_model_test_result_title_idx"),
            models.Index(fields=["run", "model_title"], name="ai_mtr_run_title_idx"),
            # Лёгкий снапшот прогона: run + ORDER BY -updated_at, -pk (индекс
            # читается в обратном порядке) — поллинг /arm/solve/ каждые 2 с.
            models.Index(fields=["run", "updated_at", "id"], name="ai_mtr_run_updated_idx"),
            # Счётчики пар по прогону (solved/failed/skipped) — COUNT по
            # (run, verdict).
            models.Index(fields=["run", "verdict"], name="ai_mtr_run_verdict_idx"),
            # Поиск пар по названию модели (icontains) — expression-индекс
            # на UPPER(model_title) с триграммами (см. AIRequestLog: предикат
            # UPPER(col::text) LIKE UPPER(%p%) не обслуживается обычным
            # индексом по колонке). Создаёт миграция 0069 (только Postgres).
            GinIndex(
                OpClass(Upper("model_title"), "gin_trgm_ops"),
                name="ai_mtr_model_title_trgm_idx",
            ),
        ]
        constraints = [
            # One row per (run, model, task) for batch runs.
            models.UniqueConstraint(
                fields=("run", "model_key", "task"),
                name="ai_model_test_result_run_model_task_uniq",
            ),
            # Legacy single find-error rows have task IS NULL — keep them unique
            # per (run, model_key). Postgres treats NULLs as distinct, so this
            # partial constraint only applies to the legacy shape.
            models.UniqueConstraint(
                fields=("run", "model_key"),
                condition=models.Q(task__isnull=True),
                name="ai_model_test_result_run_model_uniq",
            ),
        ]

    def __str__(self):
        return f"{self.run.run_id} / {self.model_title} — {self.status}"


class AIModelStats(models.Model):
    """Накопленная статистика (model_key, язык, тема) по прогонам /arm/solve/.

    Обновляется только по завершении пакетного прогона, запущенного с
    включённым чекбоксом «заносить результаты в БД» (доступен суперюзерам).
    Semantics совпадают с ``arm_runner._per_bucket``: в ``total_count``
    идут только решённые/проваленные пары, длительности — только не-skipped.

    Скоупы (2026-10): строка (модель, язык, тема) — пары этой темы; строка
    (модель, язык, NULL) — языковая строка («выбран только язык»); пара
    инкрементирует ОБЕ строки (без темы — только языковую). Строки с
    (NULL, NULL) — легаси-глобальный скоуп по model_key, новые приращения
    в него не пишутся, UI его не читает (оператор чистит reset_model_stats).
    """

    model_key = models.CharField(max_length=128, db_index=True, verbose_name="Ключ модели")
    model_title = models.CharField(max_length=255, blank=True, default="", verbose_name="Название модели")
    solved_count = models.PositiveIntegerField(default=0, verbose_name="Решено задач")
    total_count = models.PositiveIntegerField(default=0, verbose_name="Всего задач (решено+провалено)")
    duration_count = models.PositiveIntegerField(default=0, verbose_name="Измерений времени")
    duration_sum = models.FloatField(default=0.0, verbose_name="Сумма времени, сек")
    programming_language = models.ForeignKey(
        ProgrammingLanguage, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="model_stats", verbose_name="Язык программирования",
    )
    topic = models.ForeignKey(
        Topic, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="model_stats", verbose_name="Тема",
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлено")

    class Meta:
        db_table = "ai_ai_model_stats"
        verbose_name = "Статистика модели"
        verbose_name_plural = "Статистика моделей"
        ordering = ("-solved_count",)
        indexes = [
            # Скоуп-ключ чтения (model_key, язык, тема). Уникальность НЕ
            # навязана бд-констрейнтом: prod-PG 14 не умеет NULLS NOT DISTINCT
            # (нужен PG15+), а «двойная строка язык-скоупа» невозможна в
            # одиночном воркере финализации — честный upsert в model_stats.
            models.Index(
                fields=["model_key", "programming_language", "topic"],
                name="ai_model_stats_scope_idx",
            ),
            # Список статистики сортируется по -solved_count (Meta.ordering).
            models.Index(
                fields=["solved_count"],
                name="ai_model_stats_solved_idx",
            ),
        ]

    def __str__(self):
        return self.model_key


class AuthorNickCanonical(models.Model):
    """Канонический ник автора git-коммита: ник → официальное написание.

    Git хранит «%an» ровно так, как его задал коммиттер. Один человек может
    закоммитить и «KuzyaTMD», и «kuzyatmd» (сменил git user.name), и тогда
    справочник AuthorAlias перестаёт совпадать: алиас заведён на «KuzyaTMD»,
    а строка пришла с «kuzyatmd» и на странице виден сырой ник.

    Поэтому: если ник есть в ``canonical`` — используем его; если нет, но
    существует ровно один ник, совпадающий без учёта регистра (включая
    ``canonical``) — берём его. Иначе ник остаётся как есть (два разных
    человека не схлопнутся случайно). Правило применяется ДВАЖДЫ:
    при записи в UpdateLog и при рендере страницы «Обновления» — старые
    строки правятся ретроактивно, без переимпорта.
    """
    nick = models.CharField(max_length=255, unique=True, verbose_name="Ник в git")

    class Meta:
        db_table = "ai_author_nick_canonical"
        verbose_name = "Канонический ник автора"
        verbose_name_plural = "Канонические ники авторов"
        ordering = ("nick",)

    def __str__(self):
        return self.nick


class AuthorAlias(models.Model):
    """Справочник авторов git-коммитов: ник → ФИО + группа.

    В UpdateLog.author хранится сырой ник из git (%an); ФИО/группа подставляются
    ПРИ РЕНДЕРЕ страницы «Обновления» (правка справочника ретроактивно чинит
    все прошлые строки). Ведётся вручную через /ai/admin/.

    ``user`` — явная связь GitHub-ника с человеком на доске «Таски»: по ней
    авто-мерж проверяет, что PR открыл исполнитель того же таска.
    """
    nick = models.CharField(max_length=255, unique=True, verbose_name="Ник в git")
    full_name = models.CharField(max_length=255, verbose_name="ФИО")
    group = models.CharField(max_length=255, blank=True, default="", verbose_name="Группа")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="git_author_aliases",
        verbose_name="Пользователь dl.ai",
        help_text="Кто это на доске «Таски»: GitHub-ник связывается с исполнителем таска.",
    )

    class Meta:
        db_table = "ai_author_alias"
        verbose_name = "Автор коммитов (справочник)"
        verbose_name_plural = "Авторы коммитов (справочник)"
        ordering = ("full_name",)

    def __str__(self):
        return f"{self.nick} — {self.display_label}"

    @property
    def display_label(self):
        return f"{self.full_name} ({self.group})" if self.group else self.full_name

    @classmethod
    def display_map(cls):
        """{nick: display_label} — один запрос, единственный источник для рендера."""
        return {alias.nick: alias.display_label for alias in cls.objects.all()}


_CANONICAL_RULES_CACHE = {"at": 0.0, "data": None}


def canonical_author_map():
    """{lower(nick): canonical_nick} — как писать ник одного человека.

    Источники каноничности (по возрастанию приоритета):
    * ники из AuthorAlias (справочник уже говорит, как зовут человека);
    * ники из UpdateLog (сырые, могут быть в другом регистре);
    * явная таблица AuthorNickCanonical (ручное закрепление написания).

    Если вариантов в одном регистре-независимом ключе несколько и явного
    канона нет — берём вариант из AuthorAlias, иначе первый по алфавиту
    (детерминированно, без случайностей).

    Кэш в памяти процесса на 60 с: вызов идёт на странице «Обновления»
    и в sync_update_log; сигналы при сохранении сбрасывают кэш целиком.
    """
    import time
    now = time.monotonic()
    cached = _CANONICAL_RULES_CACHE
    if cached["data"] is not None and now - cached["at"] < 60:
        return cached["data"]

    variants = {}
    for nick in UpdateLog.objects.values_list("author", flat=True).distinct():
        variants.setdefault(nick.lower(), set()).add(nick)
    alias_nicks = set(AuthorAlias.objects.values_list("nick", flat=True))
    for nick in alias_nicks:
        variants.setdefault(nick.lower(), set()).add(nick)

    result = {}
    for key, nicks in variants.items():
        preferred = sorted(n for n in nicks if n in alias_nicks)
        result[key] = preferred[0] if preferred else sorted(nicks)[0]

    for explicit in AuthorNickCanonical.objects.values_list("nick", flat=True):
        result[explicit.lower()] = explicit

    _CANONICAL_RULES_CACHE["at"] = now
    _CANONICAL_RULES_CACHE["data"] = result
    return result


def canonical_author(nick):
    """Официальное написание ника (см. canonical_author_map)."""
    if not nick:
        return nick
    return canonical_author_map().get(nick.lower(), nick)


def invalidate_canonical_author_cache():
    """Сброс in-process кэша канонических ников (сигналы/команды)."""
    _CANONICAL_RULES_CACHE["data"] = None
    _CANONICAL_RULES_CACHE["at"] = 0.0


class DLEducationName(models.Model):
    """Справочник DL «id → человекочитаемое название» (вуз/школа, группа/класс).

    REST get-user-info отдаёт только коды: schoolId (строка), schoolKind,
    schoolNo и groupMaskId — настоящих названий вузов/школ и групп там нет.
    Ведётся вручную суперюзером (по образцу AuthorAlias); отображение
    (дневной отчёт журнала) резолвится при рендере — правка записи
    ретроактивно чинит прошлые строки. Читатель — единственный:
    ai/services/education_directory.py.
    """
    KIND_SCHOOL = "school"
    KIND_GROUP = "group"
    KIND_CHOICES = (
        (KIND_SCHOOL, "Школа/вуз (schoolId)"),
        (KIND_GROUP, "Группа/класс (groupMaskId)"),
    )
    kind = models.CharField(
        max_length=10, choices=KIND_CHOICES, verbose_name="Тип записи",
    )
    key = models.CharField(max_length=100, verbose_name="ID в DL")
    title = models.CharField(max_length=255, verbose_name="Название")
    # Вуз/школа, к которой относится группа/класс: key соответствующей
    # school-строки этого же справочника (groupMaskId — строка без структуры,
    # DL не сообщает заведение группы). Заполняется ТОЛЬКО у kind="group";
    # читатель — education_directory (groups_school), фолбэк в дневном отчёте
    # показывает школу студента от привязки его группы.
    school = models.CharField(
        max_length=100, blank=True, default="",
        verbose_name="Вуз/школа (key из schoolId)",
    )

    class Meta:
        db_table = "ai_dl_education_name"
        verbose_name = "Учебное название DL (id → название)"
        verbose_name_plural = "Учебные названия DL (вуз/школа, группа)"
        ordering = ("kind", "title")
        constraints = [
            models.UniqueConstraint(
                fields=("kind", "key"),
                name="ai_dl_education_name_kind_key_uniq",
            ),
        ]

    def __str__(self):
        return f"{self.title} [{self.key}]"



# Здесь журнал
class UpdateLog(models.Model):
    """Журнал обновлений проекта.

    Записи добавляются перед git add/git push. Каждая запись — описание
    изменений на русском языке, дата и автор коммита.
    """
    commit_date = models.DateField(verbose_name="Дата")
    description = models.TextField(verbose_name="Содержание обновления")
    details = models.TextField(
        blank=True,
        default="",
        verbose_name="Подробное описание",
        help_text=(
            "Описание PR из GitHub (или тело коммита); показывается при "
            "открытии записи на странице «Обновления»."
        ),
    )
    author = models.CharField(max_length=255, verbose_name="Автор")
    commit_hash = models.CharField(max_length=40, blank=True, default="", verbose_name="Хэш коммита")
    # Скрытые строки — коммиты, отклонённые при интерактивной синхронизации
    # (sync_update_log --interactive). Не видны на «Обновлениях», видны только
    # в UpdateLogAdmin — там выбираются публикацией/скрытием.
    hidden = models.BooleanField(default=False, verbose_name="Скрыто")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создан")

    class Meta:
        db_table = "ai_update_log"
        verbose_name = "Обновление"
        verbose_name_plural = "Обновления"
        ordering = ("-commit_date", "-created_at", "-id")
        indexes = [
            # Список «Обновлений» всегда отсортирован по Meta.ordering и
            # фильтруется по hidden — один составной индекс вместо сортировки
            # всей таблицы на каждой загрузке.
            models.Index(
                fields=["hidden", "commit_date", "created_at", "id"],
                name="ai_update_log_order_idx",
            ),
            # Поиск по описанию/автору (icontains) — триграммы, см. 0079.
            GinIndex(
                OpClass(Upper("description"), "gin_trgm_ops"),
                name="ai_update_desc_trgm_idx",
            ),
            GinIndex(
                OpClass(Upper("author"), "gin_trgm_ops"),
                name="ai_update_author_trgm_idx",
            ),
        ]

    def __str__(self):
        return f"{self.commit_date} — {self.author} — {self.description[:80]}"


class AIWizardSeen(models.Model):
    """Отметка «пользователь уже видел онбординг-wizard этой версии».

    Одна строка на (пользователь, scope): тур для страницы «chat»/«solve»/
    «find_error» или админки («admin», «admin_arm_solve», «admin_model_status»).
    Показывать заново, когда нет строки или version меньше WIZARD_VERSION
    (ai/core/constants.py) — так изменённые тексты тура показываются всем ещё раз.
    Решение «показывать ли» принимает ai/services/onboarding.py.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="wizard_seen",
        verbose_name="Пользователь",
    )
    scope = models.CharField(max_length=32, verbose_name="Страница (scope тура)")
    version = models.PositiveIntegerField(
        default=1, verbose_name="Версия текстов подсказок",
    )
    created_at = models.DateTimeField(default=timezone.now, verbose_name="Когда пройдено")

    class Meta:
        db_table = "ai_wizard_seen"
        verbose_name = "Пройденный онбординг"
        verbose_name_plural = "Пройденные онбординги"
        ordering = ("user_id", "scope")
        constraints = [
            models.UniqueConstraint(
                fields=("user", "scope"),
                name="ai_wizard_seen_user_scope_uniq",
            ),
        ]

    def __str__(self):
        return f"{self.user_id} / {self.scope} v{self.version}"


class AIUserModel(models.Model):
    """Личная AI-модель пользователя (провайдер + модель + свои ключи).

    Пользователь сам приносит провайдера и модель (OpenAI-совместимый
    endpoint). По умолчанию модель доступна ТОЛЬКО владельцу: чужие
    пользователи её не видят (селектор моделей), не могут вызвать (проверка
    доступа в ai/services/user_models.py) и не могут отредактировать.
    Владелец может открыть доступ адресно (``shared_with``) сразу, а для
    доступа ВСЕМ (``is_public``) сначала создаёт заявку
    (``public_requested``): публикацию подтверждает суперпользователь
    (``public_reviewed_by``/``public_reviewed_at``). Только на
    пользовательских страницах, не в ARM.

    Безопасность:
    - ``base_url`` — только https, без приватных/локальных адресов (SSRF-защита
      проверяется в ai/services/user_models.py::validate_base_url);
    - ``api_key`` хранится шифром (Fernet, ключ — ``AI_USER_MODEL_SECRET_KEY``
      в .env); в открытом виде не выводится никогда;
    - URL-путь и host валидируются, редиректы не следуются.

    Поля model_key НЕ попадают в глобальный реестр моделей
    (ai/model_clients/registry.py) — поэтому такие модели не участвуют в
    ARM-прогонах и общей статистике. В health-check и «Состоянии моделей» они
    участвуют отдельно (ключ ``User_<pk>``, см. ai/services/model_health.py).
    """

    PROVIDER_OPENAI = "openai"
    PROVIDER_ANTHROPIC = "anthropic"
    PROVIDER_OLLAMA = "ollama"
    PROVIDER_GROQ = "groq"
    PROVIDER_OPENROUTER = "openrouter"
    PROVIDER_SAMBANOVA = "sambanova"
    PROVIDER_CUSTOM = "custom"

    PROVIDER_CHOICES = (
        (PROVIDER_OPENAI, "OpenAI"),
        (PROVIDER_ANTHROPIC, "Anthropic"),
        (PROVIDER_OLLAMA, "Ollama"),
        (PROVIDER_GROQ, "Groq"),
        (PROVIDER_OPENROUTER, "OpenRouter"),
        (PROVIDER_SAMBANOVA, "SambaNova"),
        (PROVIDER_CUSTOM, "Другой (OpenAI-совместимый)"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="ai_user_models",
        verbose_name="Владелец",
    )
    title = models.CharField(max_length=255, verbose_name="Название модели")
    provider = models.CharField(
        max_length=32, choices=PROVIDER_CHOICES, default=PROVIDER_OPENAI,
        verbose_name="Провайдер",
    )
    model_id = models.CharField(max_length=255, verbose_name="ID модели у провайдера")
    base_url = models.CharField(
        max_length=500, blank=True, default="",
        verbose_name="Базовый URL (для совместимых провайдеров)",
    )
    # Шифротекст ключа (Fernet). Пусто = без ключа (локальный endpoint).
    api_key_encrypted = models.TextField(blank=True, default="", verbose_name="Ключ (зашифрован)")
    max_tokens = models.PositiveIntegerField(default=8000, verbose_name="Потолок ответа")
    supports_vision = models.BooleanField(default=False, verbose_name="Умеет картинки")
    supports_think = models.BooleanField(default=False, verbose_name="Умеет think")
    is_active = models.BooleanField(default=True, verbose_name="Активна")
    is_public = models.BooleanField(
        default=False,
        verbose_name="Доступна всем",
        help_text="Видна и доступна всем пользователям на страницах чата, "
                  "«Реши задачу» и «В чём ошибка?» (в ARM не попадает). "
                  "Включается только после одобрения суперпользователем.",
    )
    # Заявка владельца «открыть всем». Пока она не одобрена, is_public
    # остаётся False: pending-модель не видна никому, кроме владельца,
    # получателей адресного доступа и суперюзера в таблице «Все модели».
    public_requested = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name="Запрошен доступ для всех",
    )
    public_reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name="Кто рассмотрел заявку",
    )
    public_reviewed_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Когда рассмотрена заявка",
    )
    shared_with = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="ai_shared_user_models",
        verbose_name="Пользователи с доступом",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Добавлена")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Изменена")

    class Meta:
        db_table = "ai_ai_user_model"
        verbose_name = "Личная AI-модель"
        verbose_name_plural = "Личные AI-модели"
        ordering = ("title",)
        indexes = [
            # Селектор моделей на каждой странице: «свои активные» и
            # «публичные активные» — две выборки по этим предикатам.
            models.Index(fields=["user", "is_active"], name="ai_user_model_owner_idx"),
            models.Index(fields=["is_public", "is_active"], name="ai_user_model_public_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.title} ({self.model_id}) — {self.user_id}"


class AIDLApiRequest(models.Model):
    """Запрос пользователя на создание API к DL (dl.gsu.by).

    Страница «Запросы по DL API»: две вкладки — «актуальные» (STATUS_PENDING,
    API ещё не создан) и «неактуальные» (API сделано — STATUS_DONE).
    Актуальный запрос провисает, когда API создан: админ жмёт «API создано»,
    и строка переезжает в «неактуальные».
    """

    STATUS_PENDING = "pending"
    STATUS_DONE = "done"

    STATUS_CHOICES = (
        (STATUS_PENDING, "Актуальный"),
        (STATUS_DONE, "Неактуальный"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="ai_dl_api_requests",
        verbose_name="Кто попросил",
    )
    external_user_id = models.CharField(max_length=255, blank=True, db_index=True, verbose_name="ID на dl.gsu.by")
    user_full_name = models.CharField(max_length=500, blank=True, default="", verbose_name="ФИО")
    username = models.CharField(max_length=255, blank=True, default="", verbose_name="Логин")
    description = models.TextField(blank=True, default="", verbose_name="Описание")
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True,
        verbose_name="Статус",
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True, verbose_name="Когда попросил")
    resolved_at = models.DateTimeField(null=True, blank=True, verbose_name="Когда сделано")
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="ai_dl_api_requests_resolved",
        verbose_name="Кто сделал",
    )
    comment = models.TextField(blank=True, default="", verbose_name="Комментарий")

    class Meta:
        db_table = "ai_ai_dl_api_request"
        verbose_name = "Запрос API к DL"
        verbose_name_plural = "Запросы API к DL"
        ordering = ("-created_at",)
        indexes = [
            # Вкладки «актуальные/неактуальные» + сортировка по дате.
            models.Index(fields=["status", "created_at"], name="ai_dl_api_req_status_idx"),
        ]

    def __str__(self) -> str:
        who = self.user_full_name or self.username or self.external_user_id or "—"
        return f"{who}: {self.description[:60]}"


class AIDbBackupDownload(models.Model):
    """Отчёт о скачивании резервной копии БД через админку.

    Хранит снимок «кто, когда, какую версию скачал»: поля личности
    дублируются строками, чтобы отчёт оставался читаемым даже после
    удаления пользователя (FK при этом обнуляется).
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="ai_db_backup_downloads",
        verbose_name="Пользователь",
    )
    external_user_id = models.CharField(
        max_length=255, blank=True, default="",
        verbose_name="ID пользователя dl.gsu.by",
    )
    username = models.CharField(max_length=255, blank=True, default="", verbose_name="Логин")
    user_full_name = models.CharField(max_length=500, blank=True, default="", verbose_name="ФИО")
    filename = models.CharField(max_length=255, verbose_name="Файл бэкапа")
    downloaded_at = models.DateTimeField(
        auto_now_add=True, db_index=True, verbose_name="Когда скачал",
    )

    class Meta:
        db_table = "ai_db_backup_download"
        verbose_name = "Скачивание бэкапа БД"
        verbose_name_plural = "Скачивания бэкапов БД"
        ordering = ("-downloaded_at", "-id")

    def __str__(self) -> str:
        who = self.user_full_name or self.username or self.external_user_id or "—"
        return f"{who}: {self.filename}"


# ФИО -> Email
class UserToEmailDictionary(models.Model):
    """Справочник: ФИО разработчика → email."""

    user = models.CharField(
        max_length=100,
        unique=True,
        verbose_name="ФИО Разработчика",
    )
    email = models.EmailField(
        max_length=100,
        verbose_name="Email",
    )

    class Meta:
        db_table = "ai_user_to_email"
        verbose_name = "Соответствие ФИО → Email"
        verbose_name_plural = "Соответствия ФИО → Email"
        ordering = ("user",)

    def __str__(self):
        return f"{self.user} [{self.email}]"


class EmailSubscriptionTypes(models.TextChoices):
  UPDATE_REPORT = "update_report", "Получение обновления"  
  TASK_ASSIGN = "task_assign", "Сообщение о назначении вам таска"
  WEEKLY_TASKS_REPORT = "weekly_tasks_report", "Еженедельное напоминание о незакрытых тасках"

class EmailSubscriptions(models.Model):
  user = models.CharField("ФИО (Фамилия Имя)", max_length=255, db_index=True)
  subscription_type = models.CharField(
      "Тип рассылки",
      max_length=50,
      choices=EmailSubscriptionTypes.choices,
  )
    

  class Meta:
    unique_together = ("user", "subscription_type")
    verbose_name = "Подписка на рассылку"
    verbose_name_plural = "Подписки на рассылки"

  def __str__(self):
    return f"{self.user} — {self.get_subscription_type_display()}: Подписан"


class PromptTranslationTask(models.Model):
    """Фоновая задача перевода промпта/темы на другие языки (RU/EN/FR)."""

    STATUS_PENDING = "pending"
    STATUS_RUNNING = "running"
    STATUS_DONE = "done"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = (
        (STATUS_PENDING, "В очереди"),
        (STATUS_RUNNING, "В работе"),
        (STATUS_DONE, "Готово"),
        (STATUS_FAILED, "Ошибка"),
        (STATUS_CANCELLED, "Отменена"),
    )

    OBJECT_PROMPT = "prompt"
    OBJECT_SHARED_PROMPT = "shared_prompt"
    OBJECT_TOPIC = "topic"
    OBJECT_CHOICES = (
        (OBJECT_PROMPT, "Промпт"),
        (OBJECT_SHARED_PROMPT, "Общий промпт"),
        (OBJECT_TOPIC, "Тема"),
    )

    object_type = models.CharField(max_length=16, choices=OBJECT_CHOICES)
    object_id = models.PositiveIntegerField()
    source_lang = models.CharField(max_length=2)
    targets = models.JSONField(default=list)
    source_hash = models.CharField(max_length=64)
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True,
    )
    error = models.TextField(blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ai_prompttranslationtask"
        verbose_name = "Задача перевода промпта"
        verbose_name_plural = "Задачи перевода промптов"
        ordering = ("id",)
        indexes = [
            models.Index(fields=["status", "id"], name="ai_prompttrans_status_idx"),
            models.Index(
                fields=["object_type", "object_id"], name="ai_prompttrans_object_idx",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.object_type}#{self.object_id} "
            f"{self.source_lang} -> {','.join(self.targets or [])} [{self.status}]"
        )

# end of models.py
