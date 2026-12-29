"""Prometheus /metrics: память процесса, GC, платформа.

Включается только ``PROMETHEUS_ENABLED=1``. Если задан ``PROMETHEUS_TOKEN``,
эндпоинт требует ``Authorization: Bearer <token>`` (или ``?token=``), чтобы
не отдавать телеметрию в публичную сеть.
"""

from __future__ import annotations

from django.conf import settings
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseNotFound


# --- Счётчики Ollama prefix-cache (prompt_eval_cached_count) ---
try:  # pragma: no cover — prometheus_client опционален
    from prometheus_client import Counter as _Counter

    OLLAMA_PROMPT_TOKENS = _Counter(
        "ai_ollama_prompt_tokens_total",
        "Ollama prompt tokens evaluated in total",
    )
    OLLAMA_CACHED_PROMPT_TOKENS = _Counter(
        "ai_ollama_cached_prompt_tokens_total",
        "Ollama prompt tokens served from server-side prefix cache",
    )
except Exception:  # pragma: no cover
    OLLAMA_PROMPT_TOKENS = None
    OLLAMA_CACHED_PROMPT_TOKENS = None


def record_ollama_cache(prompt_tokens: int, cached_tokens: int) -> None:
    """Учесть фактические токены промпта и попадание в prefix-кэш Ollama."""
    if OLLAMA_PROMPT_TOKENS is None:
        return
    if prompt_tokens:
        OLLAMA_PROMPT_TOKENS.inc(int(prompt_tokens))
    if cached_tokens:
        OLLAMA_CACHED_PROMPT_TOKENS.inc(int(cached_tokens))


def metrics_view(request):
    if not getattr(settings, "PROMETHEUS_ENABLED", False):
        return HttpResponseNotFound("metrics disabled")
    token = (getattr(settings, "PROMETHEUS_TOKEN", "") or "").strip()
    if token:
        auth = (request.headers.get("Authorization") or "").strip()
        supplied = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
        if supplied != token and request.GET.get("token") != token:
            return HttpResponseForbidden("forbidden")
    try:
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
    except ImportError:
        return HttpResponse("prometheus_client is not installed", status=503)
    return HttpResponse(generate_latest(), content_type=CONTENT_TYPE_LATEST)
