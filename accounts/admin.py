"""Admin for study groups and the custom role-aware user."""
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.db.models import Count

from .models import StudyGroup, User


@admin.register(StudyGroup)
class StudyGroupAdmin(admin.ModelAdmin):
    list_display = ("code", "title", "students_count", "teachers_count")
    search_fields = ("code", "title")

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                _students_count=Count("students", distinct=True),
                _teachers_count=Count("teachers", distinct=True),
            )
        )

    @admin.display(description="Студентов", ordering="_students_count")
    def students_count(self, obj):
        return obj._students_count

    @admin.display(description="Преподавателей", ordering="_teachers_count")
    def teachers_count(self, obj):
        return obj._teachers_count


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    fieldsets = BaseUserAdmin.fieldsets + (
        (
            "Роль и учебная группа",
            {"fields": ("role", "study_group", "teaches")},
        ),
    )
    add_fieldsets = BaseUserAdmin.add_fieldsets + (
        (
            "Роль и учебная группа",
            {"fields": ("role", "study_group", "teaches")},
        ),
    )
    list_display = (
        "username",
        "first_name",
        "last_name",
        "role",
        "study_group",
        "is_staff",
        "is_active",
    )
    list_filter = ("role", "study_group", "is_staff", "is_superuser", "is_active")
    search_fields = ("username", "first_name", "last_name", "email")
    filter_horizontal = ("groups", "user_permissions", "teaches")
    ordering = ("username",)
