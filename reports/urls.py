"""Web routes for reports, PDF download, decision and gated sources.

Included at the site root by config/urls.py. Paths follow docs/MINI_CONTRACT.md
exactly (trailing slash on web routes, no trailing slash on ``report.pdf``):

    GET  /works/<uuid>/report/      -> report_view
    GET  /works/<uuid>/report.pdf   -> report_pdf
    POST /works/<uuid>/decision/    -> decision_submit
    GET  /sources/<code>/           -> source_view (gated source excerpt)

``<str:work_id>`` is used instead of the ``<uuid:...>`` converter so malformed
ids get our friendly 404 page/JSON instead of Django's raw resolver 404; the
views validate the UUID themselves.
"""
from django.urls import path

from . import views

urlpatterns = [
    path(
        "works/<str:work_id>/report/",
        views.report_view,
        name="report_view",
    ),
    path(
        "works/<str:work_id>/report.pdf",
        views.report_pdf_view,
        name="report_pdf",
    ),
    path(
        "works/<str:work_id>/decision/",
        views.decision_view,
        name="decision_submit",
    ),
    path(
        "sources/<str:code>/",
        views.source_view,
        name="source_view",
    ),
]
