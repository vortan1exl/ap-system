"""Root URL configuration for the prototype.

Includes are deliberately tolerant of the placeholder modules created by the
foundation: every include target exists right now (possibly with empty
``urlpatterns``) and is filled in by the owning agent later.
"""
from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path
from django.views.decorators.http import require_GET

admin.site.site_header = "Проверка уникальности работ"
admin.site.site_title = "Проверка уникальности"
admin.site.index_title = "Администрирование"


@require_GET
def health(request):
    """Public liveness endpoint: ``GET /health/`` -> ``{"status": "ok"}``."""
    return JsonResponse({"status": "ok"})


urlpatterns = [
    path("admin/", admin.site.urls),
    path("health/", health, name="health"),
    # accounts: /login/, /logout/, / (role-aware redirect)
    path("", include("accounts.urls")),
    # works: /works/..., /teacher/works/... (ingestion agent fills)
    path("", include("works.urls")),
    # reports: /works/<uuid>/report/, /works/<uuid>/report.pdf, /sources/<code>/
    path("", include("reports.urls")),
    # JSON API: works + reports both live under /api/v1/ (different subpaths)
    path("api/v1/", include("works.api_urls")),
    path("api/v1/", include("reports.api_urls")),
    # integration: optional web routes (journal/retry); owner defines paths
    path("", include("integration.urls")),
]
