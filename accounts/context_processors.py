"""Template context processor exposing the current user's role information.

Keys: ``role``, ``display_name``, ``study_group``, ``is_staff_role``.
``is_teacher`` is also provided as a convenience for base navigation.
"""


def role_info(request):
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return {
            "role": "",
            "display_name": "",
            "study_group": None,
            "is_staff_role": False,
            "is_teacher": False,
        }

    is_staff_role = bool(user.is_staff or user.is_superuser)
    role = user.role
    return {
        "role": role,
        "display_name": user.display_name,
        "study_group": user.study_group if user.study_group_id else None,
        "is_staff_role": is_staff_role,
        "is_teacher": bool(role == "teacher" or is_staff_role),
    }
