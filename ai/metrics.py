"""Prometheus /metrics: память процесса, GC, платформа.

Включается только ``PROMETHEUS_ENABLED=1``. Если задан ``PROMETHEUS_TOKEN``,
эндпоинт требует ``Authorization: Bearer <token>`` (или ``?token=``), чтобы
не отдавать телеметрию в публичную сеть.
"""

from __future__ import annotations

from django.conf import settings
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseNotFound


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
