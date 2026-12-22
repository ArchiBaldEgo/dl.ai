"""Тестовый пакет ai: модули сгруппированы по доменам."""
import os

# Dev-bypass аутентификации выключен на весь тестовый процесс: прогон с
# обычными settings наследует локальный .env (load_dotenv в DjangoTest/settings.py),
# и без-DLSID тесты middleware провижинили бы fake-юзера вместо 302.
# DevAuthBypassTests включает флаг точечно через patch.dict.
os.environ["AI_DEV_AUTH_BYPASS"] = "0"
