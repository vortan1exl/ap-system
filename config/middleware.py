"""Custom middleware for the prototype."""
from django.http import JsonResponse


class ApiGuest401Middleware:
    """Return JSON 401 for unauthenticated API requests before CSRF checks.

    Django's CSRF middleware would otherwise answer an anonymous POST/PUT to
    ``/api/...`` with an HTML 403. The contract requires JSON 401 for guests
    on API paths, so handle that before CSRF runs.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith("/api/"):
            user = getattr(request, "user", None)
            if user is None or not user.is_authenticated:
                return JsonResponse(
                    {"code": "UNAUTHORIZED", "message": "Требуется вход в систему."},
                    status=401,
                )
        return self.get_response(request)
