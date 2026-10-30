"""Admin for sources and source versions.

- Source: add, edit, enable/disable (actions) and see version counts.
- SourceVersion: read-only (immutable after creation; built by seed/indexing).

Users and study groups are managed in the accounts admin.
"""
from django.contrib import admin
from django.db.models import Count

from .models import Source, SourceVersion


@admin.register(Source)
class SourceAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "title",
        "url",
        "is_active",
        "versions_count",
        "created_at",
    )
    list_filter = ("is_active",)
    search_fields = ("code", "title", "url")
    readonly_fields = ("created_at",)
    actions = ("enable_sources", "disable_sources")

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_versions_count=Count("versions"))

    @admin.display(description="Версий", ordering="_versions_count")
    def versions_count(self, obj):
        return obj._versions_count

    @admin.action(description="Включить выбранные источники")
    def enable_sources(self, request, queryset):
        updated = queryset.update(is_active=True)
        self.message_user(request, f"Включено источников: {updated}.")

    @admin.action(description="Отключить выбранные источники")
    def disable_sources(self, request, queryset):
        updated = queryset.update(is_active=False)
        self.message_user(request, f"Отключено источников: {updated}.")


@admin.register(SourceVersion)
class SourceVersionAdmin(admin.ModelAdmin):
    list_display = ("source", "version", "sha256_short", "created_at")
    list_filter = ("source",)
    search_fields = ("source__code", "sha256")
    readonly_fields = ("source", "version", "sha256", "text", "created_at")
    fields = readonly_fields

    @admin.display(description="SHA-256")
    def sha256_short(self, obj):
        return obj.sha256[:12] + "…" if obj.sha256 else ""

    def has_add_permission(self, request):
        # Versions are created by seed_demo / the indexing service, never by hand.
        return False

    def has_change_permission(self, request, obj=None):
        # Immutable after creation: view only.
        return False

    def has_delete_permission(self, request, obj=None):
        # Disable the source instead of deleting its versions.
        return False
