"""Optional integration web routes.

Included at the site root (last) by config/urls.py:

    GET /integration/journal/  -> staff-only view of the mock IS journal
                                  (name ``integration_journal``)

Students and non-staff teachers get 403; anonymous visitors are redirected to
login. The journal itself is written by the standalone mock server
(``integration/mock_server.py``). If only the mock's own ``GET /journal``
endpoint is wanted, this route is optional and harmless.
"""
from django.urls import path

from . import views

urlpatterns = [
    path("integration/journal/", views.journal_view, name="integration_journal"),
]
