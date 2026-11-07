"""Web routes for the works app (included at the site root by config/urls.py).

- ``/works/``           -> works_list   (name ``works_list``)
- ``/works/new/``       -> works_upload (name ``works_upload``)
- ``/works/<uuid>/``    -> work_detail  (name ``work_detail``)
- ``/teacher/works/``   -> teacher_works (name ``teacher_works``)

Report/decision routes (``/works/<uuid>/report/`` etc.) belong to
``reports.urls`` and are included after this module; their suffixes do not
collide with ``/works/<uuid>/``.
"""
from django.urls import path

from . import views

urlpatterns = [
    path("works/", views.works_list, name="works_list"),
    path("works/new/", views.works_upload, name="works_upload"),
    path("works/<uuid:work_id>/", views.work_detail, name="work_detail"),
    path("teacher/works/", views.teacher_works, name="teacher_works"),
]
