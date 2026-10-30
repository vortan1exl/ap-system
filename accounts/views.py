"""Authentication and entry-point views for the accounts app."""
from django.conf import settings
from django.contrib.auth.views import LoginView
from django.shortcuts import redirect, resolve_url


class RoleLoginView(LoginView):
    """Login view that sends students to /works/ and teachers/staff to
    /teacher/works/ after a successful login.

    An explicit ``?next=...`` value always wins (Django's standard behaviour);
    settings.LOGIN_REDIRECT_URL stays ``/works/`` per contract.
    """

    template_name = "registration/login.html"
    redirect_authenticated_user = True

    def get_success_url(self):
        url = self.get_redirect_url()
        if url:
            return url
        user = self.request.user
        if user.is_authenticated and user.is_teacher_like:
            return "/teacher/works/"
        return resolve_url(settings.LOGIN_REDIRECT_URL)


def home(request):
    """``/`` -> role-aware landing page (or login for anonymous visitors)."""
    if not request.user.is_authenticated:
        return redirect(settings.LOGIN_URL)
    if request.user.is_teacher_like:
        return redirect("/teacher/works/")
    return redirect("/works/")
