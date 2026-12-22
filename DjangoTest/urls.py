"""
URL-маршруты проекта DjangoTest.

Содержит:
- health-check эндпоинт (/health)
- AI admin (/ai/admin/) с кастомным admin site
- AI app URLs (страницы чата, решения задач, поиска ошибок)
- AI API эндпоинты (языки, темы, промпты, данные задач dl.gsu.by)
- static files
"""
from django.conf import settings
from django.conf.urls.static import static
from django.urls import path, include

from ai.admin.site import ai_admin_site
from ai.admin.urls import get_ai_admin_urls
from ai.api import check_ai as check_ai_api
from ai.views import (
    get_languages,
    get_topics,
    get_prompts,
    get_shared_prompts,
    get_problem_data,
    get_model_stats_view,
    get_task_info_view,
    get_task_solution_view,
    send_solution_view,
    get_solution_result_view,
    get_dl_test_data_view,
    health_view,
    github_pr_verdict_view,
    github_pr_notify_view,
    set_password_view,
    get_groq_limits_view,
    wizard_seen_view,
    upload_file_view,
)

urlpatterns = [
    path('health', health_view, name='health'),
    path('ai/admin/', include(get_ai_admin_urls())),
    path('', include('ai.urls')),
    path('ai/api/languages/', get_languages, name='get_languages'),
    path('ai/api/topics/', get_topics, name='get_topics'),
    path('ai/api/shared-prompts/', get_shared_prompts, name='get_shared_prompts'),
    path('ai/api/prompts/', get_prompts, name='get_prompts'),
    path('ai/api/problem-data/', get_problem_data, name='get_problem_data'),
    path('ai/api/model-stats/', get_model_stats_view, name='get_model_stats'),
    path('ai/api/task-info/', get_task_info_view, name='get_task_info'),
    path('ai/api/task-solution/', get_task_solution_view, name='get_task_solution'),
    path('ai/api/groq-limits/', get_groq_limits_view, name='get_groq_limits'),
    path('ai/api/send-solution/', send_solution_view, name='send_solution'),
    path('ai/api/get-solution-result/', get_solution_result_view, name='get_solution_result'),
    path('ai/api/dl-test-data/', get_dl_test_data_view, name='get_dl_test_data'),
    path(
        'ai/api/github/pr-verdict/',
        github_pr_verdict_view,
        name='github_pr_verdict',
    ),
    path(
        'ai/api/github/notify/',
        github_pr_notify_view,
        name='github_pr_notify',
    ),
    path('ai/api/wizard-seen/', wizard_seen_view, name='ai_wizard_seen'),
    path('ai/api/file/', upload_file_view, name='upload_file'),
    # Легаси-алиас для открытых вкладок со старым JS (тот же view).
    path('ai/api/pdf/', upload_file_view, name='upload_pdf'),
    path('ai/api/check-ai/', check_ai_api.api_index, name='dl_check_ai_index'),
    path('ai/api/check-ai/single/', check_ai_api.single_check, name='dl_check_ai_single'),
    path('ai/api/check-ai/similar/', check_ai_api.similar_check, name='dl_check_ai_similar'),
    path('ai/api/check-ai/batch/', check_ai_api.submit_batch, name='dl_check_ai_batch'),
    path('ai/api/check-ai/batch/<uuid:batch_id>/', check_ai_api.batch_status, name='dl_check_ai_batch_status'),
    path('ai/api/check-ai/batch/<uuid:batch_id>/results/', check_ai_api.batch_results, name='dl_check_ai_batch_results'),

] + static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
