"""JSON API routes for works (included under ``/api/v1/`` by config/urls.py).

Canonical paths follow CONTRACT.md (no trailing slash); trailing-slash
aliases are accepted as a convenience.  Work ids are parsed in the views so an
invalid UUID yields a JSON 404 rather than Django's HTML 404.

Reports/integration routes under ``/api/v1/works/<uuid>/report``, ``/report.pdf``
and ``/decision`` belong to ``reports.api_urls`` and are included after this
module; their suffixes do not collide with these patterns.

URL names (kept distinct from reports' ``reports_api_*`` names):
- ``works_api_list`` / ``works_api_list_slash``
- ``works_api_detail`` / ``works_api_detail_slash``
- ``works_api_fragments`` / ``works_api_fragments_slash``
"""
from django.urls import path

from . import api_views

urlpatterns = [
    # Collection: GET (paginated list with filters) / POST (multipart upload).
    path("works", api_views.works_collection, name="works_api_list"),
    path("works/", api_views.works_collection, name="works_api_list_slash"),
    # Fragments (before/after detail is irrelevant: different segment counts).
    path(
        "works/<str:work_id>/fragments",
        api_views.work_fragments,
        name="works_api_fragments",
    ),
    path(
        "works/<str:work_id>/fragments/",
        api_views.work_fragments,
        name="works_api_fragments_slash",
    ),
    # Detail.
    path("works/<str:work_id>", api_views.work_detail_api, name="works_api_detail"),
    path(
        "works/<str:work_id>/",
        api_views.work_detail_api,
        name="works_api_detail_slash",
    ),
]
