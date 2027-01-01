"""Сбор ошибочных решений по задаче через DL API 

Пока эндпоинт /restapi/get-task-failed-solutions не реализован на стороне DL,
команда безопасно завершается с 0 сохранённых кейсов.
"""

from django.core.management.base import BaseCommand

from ai.services.find_error_collector import collect_from_dl_api


class Command(BaseCommand):
    help = "Собрать ошибочные решения по задаче через DL API"

    def add_arguments(self, parser):
        parser.add_argument("--node", type=int, required=True, help="ID узла DL (nodeId).")
        parser.add_argument("--course", type=int, default=None, help="ID курса DL (необязательно).")
        parser.add_argument("--session", type=str, default="", help="DLSID для DL API.")

    def handle(self, *args, **options):
        saved = collect_from_dl_api(
            session_id=options["session"],
            node_id=options["node"],
            course_id=options["course"],
        )
        self.stdout.write(self.style.SUCCESS(f"Сохранено/обновлено кейсов: {saved}"))