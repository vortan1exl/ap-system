"""Accounts routes: /login/, POST /logout/, / (role-aware redirect).

No app_name is used on purpose so templates can use the plain names
``login``, ``logout`` and ``home``.
"""
from django.contrib.auth.views import LogoutView
from django.urls import path

from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("login/", views.RoleLoginView.as_view(), name="login"),
    # Django 5 LogoutView accepts POST only; redirects to LOGOUT_REDIRECT_URL (/login/).
    path("logout/", LogoutView.as_view(), name="logout"),
]
