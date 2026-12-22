"""Композиция сообщений для режимов WebSocket-чата (chat/solve/find_error)."""

from ai.core.i18n import get_language_instruction
from .prompt_resolver import PromptResolver, get_default_shared_prompt


class ModeMessageBuilder:
    """Базовый класс для построения сообщения в конкретном режиме чата."""

    mode: str = ""

    async def build(self, data: dict, resolver: PromptResolver) -> str:
        raise NotImplementedError

    @staticmethod
    def _language_requirements(ui_language: str, prog_lng_name: str) -> str:
        """Требования курса к коду (массивы 100, для i8086 — только 8086)."""
        from ai.core.i18n import get_ui_language_suffix
        from .language_requirements import language_requirements

        text = language_requirements(
            prog_lng_name, ui_suffix=get_ui_language_suffix(ui_language),
        )
        return ("\n" + text) if text else ""


class ChatModeBuilder(ModeMessageBuilder):
    async def build(self, data: dict, resolver: PromptResolver) -> str:
        from ..models import AIRequestLog

        # Вложение приходит уже извлечённым ТЕКСТОМ (ai/services/file_upload.py);
        # блок добавляется к сообщению в фиксированном порядке: текст
        # пользователя → содержимое файла → препромпт. Картинка — только
        # маркер: её байты идут отдельным multimodal-каналом.
        from .file_upload import attachment_payload, build_file_block

        self.mode = AIRequestLog.MODE_CHAT
        message = str(data.get("message") or "")
        language = data.get("language", "Russian")
        preprompt = data.get("preprompt", "")
        topic_name = data.get("topic_name", "")

        parts = [message] if message else []
        file_block = build_file_block(attachment_payload(data), language)
        if file_block:
            parts.append(file_block)
        if preprompt:
            prompt_text = await resolver.resolve_text(preprompt, language, "", topic_name)
            if prompt_text:
                prefix = "Preprompt" if language not in ("Русский", "Russian") else "Промпт"
                parts.append(f"{prefix}: {prompt_text}")
        return "\n\n".join(parts)


class SolveModeBuilder(ModeMessageBuilder):
    async def build(self, data: dict, resolver: PromptResolver) -> str:
        from ..models import AIRequestLog
        from .file_upload import attachment_payload, build_file_block

        self.mode = AIRequestLog.MODE_SOLVE
        language = data.get("language", "Russian")
        message = data.get("message", "")
        prog_lng_name = data.get("programming_language_name", "")
        topic_name = data.get("topic_name", "")
        prompt_id = data.get("preprompt")

        default_prompt = await get_default_shared_prompt("solve")
        if default_prompt:
            base = default_prompt.get_effective_text(language, prog_lng_name, topic_name, message, "")
        else:
            base = self._build_default_message(language, prog_lng_name, topic_name, message)

        # Вложение — после условия задачи (base), до препромпта и требований.
        file_block = build_file_block(attachment_payload(data), language)
        if file_block:
            base += f"\n\n{file_block}"

        prompt_text = await resolver.resolve_text(
            prompt_id, language, prog_lng_name, topic_name, message,
            allowed_mode="solve",
        )
        if prompt_text:
            prefix = "Preprompt" if language not in ("Русский", "Russian") else "Промпт"
            base += f"\n\n{prefix}: {prompt_text}"
        # Требования курса к коду (массивы на 100 элементов, для i8086 — только
        # инструкции 8086) — те же, что и в пакетном прогоне
        # (services/language_requirements.py, единый источник).
        base += self._language_requirements(language, prog_lng_name)
        return base

    def _build_default_message(self, ui_language, prog_lng_name, topic_name, message):
        # Клауза «на языке X, тема Y» — только когда поля заданы. На /ai/solve-problem/
        # язык/тема больше не выбираются и поля приходят пустыми — клауза опускается,
        # чтобы не получить «на языке , тема .».
        if prog_lng_name and topic_name:
            clause = {
                "Russian": f" на языке {prog_lng_name}, тема {topic_name}",
                "English": f" in {prog_lng_name}, topic {topic_name}",
                "Français": f" en {prog_lng_name}, sujet {topic_name}",
            }
        elif prog_lng_name:
            clause = {
                "Russian": f" на языке {prog_lng_name}",
                "English": f" in {prog_lng_name}",
                "Français": f" en {prog_lng_name}",
            }
        else:
            clause = {"Russian": "", "English": "", "Français": ""}
        c = clause.get(ui_language, clause["Russian"])
        if ui_language == "English":
            return f"I have a programming problem{c}. Solve it.\n\nProblem:\n{message}"
        if ui_language == "Français":
            return f"J'ai un problème de programmation{c}. Résolvez-le.\n\nProblème:\n{message}"
        return f"У меня есть задача по программированию{c}. Реши задачу.\n\nЗадача:\n{message}"


_FIND_ERROR_REFERENCE_HEADER = {
    "Russian": (
        "Ниже — правильная реализация этой же задачи. Используй её только как "
        "ориентир по смыслу/алгоритму; не копируй её и не считай различия в "
        "стиле ошибками. Ошибки ищи в ошибочной программе выше."
    ),
    "English": (
        "Below is a correct implementation of the same task. Use it only as a "
        "hint about the meaning/algorithm; do not copy it and do not treat "
        "style differences as errors. Look for errors in the faulty program above."
    ),
    "Français": (
        "Ci-dessous une implémentation correcte de la même tâche. Utilise-la "
        "uniquement comme repère de sens/algorithme ; ne la copie pas et ne "
        "considère pas les différences de style comme des erreurs. Cherche les "
        "erreurs dans le programme erroné ci-dessus."
    ),
}


def _find_error_reference_block(language: str, code: str) -> str:
    """Блок «правильная программа» для режима «В чём ошибка?».

    Код берётся из кэша решённых задач (``TaskSolution``, verdict=passed) для
    этой же задачи и языка. Нет решённой задачи — блок пустой (промпт сам
    достаточен).
    """
    code = (code or "").strip()
    if not code:
        return ""
    header = _FIND_ERROR_REFERENCE_HEADER.get(
        language, _FIND_ERROR_REFERENCE_HEADER["Russian"],
    )
    return f"{header}\n\nПравильная программа / correct program:\n~~~\n{code}\n~~~"


class FindErrorModeBuilder(ModeMessageBuilder):
    async def build(self, data: dict, resolver: PromptResolver) -> str:
        from ..models import AIRequestLog
        from .file_upload import attachment_payload, build_file_block

        self.mode = AIRequestLog.MODE_FIND_ERROR
        language = data.get("language", "Russian")
        message = data.get("message", "")
        code = data.get("code", "")
        prog_lng_name = data.get("programming_language_name", "")
        topic_name = data.get("topic_name", "")
        prompt_id = data.get("preprompt")

        default_prompt = await get_default_shared_prompt("find_error")
        if default_prompt:
            base = default_prompt.get_effective_text(language, prog_lng_name, topic_name, message, code)
        else:
            base = self._build_default_message(language, prog_lng_name, topic_name, message, code)

        # Вложение — после условия/кода (base), до препромпта.
        file_block = build_file_block(attachment_payload(data), language)
        if file_block:
            base += f"\n\n{file_block}"

        # Решённая задача (принятый код из кэша TaskSolution) — эталон для
        # поиска ошибок. Нет решённой — обходимся промптом (блок пустой).
        reference_block = _find_error_reference_block(
            language, data.get("reference_code") or "",
        )
        if reference_block:
            base += f"\n\n{reference_block}"

        prompt_text = await resolver.resolve_text(
            prompt_id, language, prog_lng_name, topic_name, message, code,
            allowed_mode="find_error",
        )
        if prompt_text:
            prefix = "Preprompt" if language not in ("Русский", "Russian") else "Промпт"
            base += f"\n\n{prefix}: {prompt_text}"
        # Требования курса к коду — те же, что в «Реши задачу» и batch-solve
        # (единый источник — language_requirements). Для ассемблера это
        # критично: без «только инструкции 8086» модель выдаёт 80386/Pentium.
        base += self._language_requirements(language, prog_lng_name)
        return base

    def _build_default_message(self, ui_language, prog_lng_name, topic_name, message, code):
        if ui_language == "English":
            return (
                f"I have a programming problem in {prog_lng_name}, topic {topic_name}. I wrote code, but it does not work. "
                f"Find the error.\n\nProblem:\n{message}\n\nCode:\n{code}"
            )
        if ui_language == "Français":
            return (
                f"J'ai un problème de programmation en {prog_lng_name}, sujet {topic_name}. J'ai écrit du code, mais il ne fonctionne pas. "
                f"Trouvez l'erreur.\n\nProblème:\n{message}\n\nCode:\n{code}"
            )
        return (
            f"У меня есть задача по программированию на языке {prog_lng_name}, тема {topic_name}. Я написал код, но он не работает. "
            f"Найди ошибку.\n\nЗадача:\n{message}\n\nКод:\n{code}"
        )


_MODE_BUILDERS: dict[str, type[ModeMessageBuilder]] = {
    "1": ChatModeBuilder,
    "2": SolveModeBuilder,
    "3": FindErrorModeBuilder,
}


class MessageComposer:
    """Compose the final message sent to the AI model based on request data."""

    def __init__(self, resolver: PromptResolver | None = None):
        self.resolver = resolver or PromptResolver()
        self._builders: dict[str, ModeMessageBuilder] = {
            key: cls() for key, cls in _MODE_BUILDERS.items()
        }

    def register_builder(self, mode_key: str, builder: ModeMessageBuilder) -> None:
        self._builders[mode_key] = builder

    async def compose(self, data: dict, previous_language: str | None = None) -> tuple[str, str]:
        """Return (message, log_mode)."""
        message_type = str(data.get("type", "1"))
        message = data.get("message", "")
        language = data.get("language", "Russian")

        # Always add a language instruction for non-Russian UI languages, so the
        # AI replies in the user's selected language. The previous-language gate
        # only suppressed the instruction when the language was unchanged — which
        # meant the very first message in EN/FR got a Russian reply.
        if language and language not in ("Russian", "Русский", ""):
            message += get_language_instruction(language)
            data["message"] = message  # propagate to builders

        builder = self._builders.get(message_type)
        if builder is None:
            return message, ""

        composed = await builder.build(data, self.resolver)
        log_mode = builder.mode
        return composed, log_mode

    def mode_from_message_type(self, message_type) -> str:
        builder = self._builders.get(str(message_type))
        return builder.mode if builder else ""
