"""Централизованная конфигурация внешних AI API (ключи, URL, прокси).

Загружает .env из корня проекта. Содержит токены для SambaNova, Groq,
OpenRouter, Ollama и URL бот-пулов (Web DeepSeek на :3000, Web Kimi на :3001).
"""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent.parent
load_dotenv(BASE_DIR / ".env")

SC_TOKEN = os.getenv("SC_TOKEN")
GROQ_TOKEN = os.getenv("GROQ_TOKEN")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")

# FreePay — OpenAI-совместимый агрегатор (https://api.freepay.space/v1).
# strip() — вставленный из буфера ключ с пробелами/CR ломает Bearer-заголовок.
FREEPAY_API_KEY = (os.getenv("FREEPAY_API_KEY") or "").strip() or None
FREEPAY_BASE_URL = (
    (os.getenv("FREEPAY_BASE_URL") or "https://api.freepay.space/v1").strip().rstrip("/")
)

BOT_POOL_URL = os.getenv("BOT_POOL_URL", "http://localhost:3000").rstrip("/")

# Web Kimi bot-пул (WebPools/, сайт kimi, loopback :3001). Отдельный от DeepSeek —
# namespaced KIMI_* env, чтобы не коллизировать с PORT/SERVICE_MODEL/BOT_USERNAME.
KIMI_POOL_URL = os.getenv("KIMI_POOL_URL", "http://localhost:3001").rstrip("/")

# Ollama (Cloud модели вида '<name>:cloud' требуют bearer-токен; локальный
# Ollama работает без ключа на http://localhost:11434).
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
# strip() — вставленный из буфера ключ с концевыми пробелами/возвратом каретки
# ломает httpx-заголовок Authorization (Bearer …) крэшем, а не ошибкой API.
OLLAMA_API_KEY = (os.getenv("OLLAMA_API_KEY") or os.getenv("OLLAMA_TOKEN") or "").strip() or None

# PROXY — историческое имя проекта; стандартные HTTP(S)_PROXY тоже понимаем
# (иначе клиент с trust_env=False при непустом только стандартном прокси
# уходил бы напрямую и не достучался до интернета). Единый источник для
# всех внешних вызовов — см. ai/env_mode.py (прокси = маркер прода).
PROXY = (
    os.getenv("PROXY")
    or os.getenv("HTTPS_PROXY")
    or os.getenv("HTTP_PROXY")
    or ""
).strip() or None
proxies = {"http": PROXY, "https": PROXY} if PROXY else None

# Centralized SambaCloud model IDs to avoid code edits on every deprecation.
SAMBANOVA_MODEL_DEEPSEEK_R1_DISTILL_LLAMA_70B = os.getenv(
    "SAMBANOVA_MODEL_DEEPSEEK_R1_DISTILL_LLAMA_70B",
    "DeepSeek-R1-Distill-Llama-70B",
)
SAMBANOVA_MODEL_DEEPSEEK_V3_1 = os.getenv("SAMBANOVA_MODEL_DEEPSEEK_V3_1", "DeepSeek-V3.1")
SAMBANOVA_MODEL_DEEPSEEK_V3_1_CB = os.getenv("SAMBANOVA_MODEL_DEEPSEEK_V3_1_CB", "DeepSeek-V3.1-cb")
SAMBANOVA_MODEL_DEEPSEEK_V3_2 = os.getenv("SAMBANOVA_MODEL_DEEPSEEK_V3_2", "DeepSeek-V3.2")
SAMBANOVA_MODEL_LLAMA_4_MAVERICK_17B_128E_INSTRUCT = os.getenv(
    "SAMBANOVA_MODEL_LLAMA_4_MAVERICK_17B_128E_INSTRUCT",
    "Llama-4-Maverick-17B-128E-Instruct",
)
SAMBANOVA_MODEL_META_LLAMA_3_3_70B_INSTRUCT = os.getenv(
    "SAMBANOVA_MODEL_META_LLAMA_3_3_70B_INSTRUCT",
    "Meta-Llama-3.3-70B-Instruct",
)
SAMBANOVA_MODEL_MINIMAX_M2_5 = os.getenv("SAMBANOVA_MODEL_MINIMAX_M2_5", "MiniMax-M2.5")
SAMBANOVA_MODEL_MINIMAX_M2_7 = os.getenv("SAMBANOVA_MODEL_MINIMAX_M2_7", "MiniMax-M2.7")
SAMBANOVA_MODEL_GEMMA_3_12B_IT = os.getenv("SAMBANOVA_MODEL_GEMMA_3_12B_IT", "gemma-3-12b-it")
SAMBANOVA_MODEL_GPT_OSS = os.getenv("SAMBANOVA_MODEL_GPT_OSS", "gpt-oss-120b")
