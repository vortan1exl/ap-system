"""JSON API routes for reports and decisions.

Included under ``/api/v1/`` by config/urls.py. Contract paths have no trailing
slash; trailing-slash aliases are accepted for convenience (same view, same
names with ``_slash`` suffix so ``reverse()`` never collides):

    GET  /api/v1/works/<uuid>/report        -> reports_api_report
    GET  /api/v1/works/<uuid>/report.pdf    -> reports_api_report_pdf
    POST /api/v1/works/<uuid>/decision      -> reports_api_decision
"""
from django.urls import path

from . import api_views

urlpatterns = [
    path(
        "works/<str:work_id>/report",
        api_views.api_report,
        name="reports_api_report",
    ),
    path(
        "works/<str:work_id>/report/",
        api_views.api_report,
        name="reports_api_report_slash",
    ),
    path(
        "works/<str:work_id>/report.pdf",
        api_views.api_report_pdf,
        name="reports_api_report_pdf",
    ),
    path(
        "works/<str:work_id>/report.pdf/",
        api_views.api_report_pdf,
        name="reports_api_report_pdf_slash",
    ),
    path(
        "works/<str:work_id>/decision",
        api_views.api_decision,
        name="reports_api_decision",
    ),
    path(
        "works/<str:work_id>/decision/",
        api_views.api_decision,
        name="reports_api_decision_slash",
    ),
]
