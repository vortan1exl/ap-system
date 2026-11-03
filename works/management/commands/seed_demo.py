"""Idempotent demo seed: groups, users/passwords, active source src_112.

Guarded: runs only when the ``DEMO=1`` environment variable is set or when
``--demo`` / ``--allow`` is passed explicitly:

    $env:DEMO='1'; .\\.venv\\Scripts\\python.exe manage.py seed_demo
    .\\.venv\\Scripts\\python.exe manage.py seed_demo --allow

``--with-admin`` / ``DEMO_ADMIN=0`` control the optional staff account; by
default (in demo mode) ``admin / Admin#2026`` is created.

The command is re-runnable:
- users, groups and the source are get_or_create + field sync (no duplicates);
- the source version is keyed by (source, sha256) so re-importing identical
  text never creates a new version;
- Paragraph Fragment rows for the source are created only if missing;
- ``matching.services.index_source_version(source_version)`` is imported
  lazily and called when available. If matching is not implemented yet, the
  command leaves a clear note and succeeds; rerunning it after matching lands
  builds the Shingles idempotently (the indexing service owns idempotency).
"""
from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import StudyGroup, User
from works.models import Fragment, Shingle, Source, SourceVersion

SOURCE_CODE = "src_112"
SOURCE_TITLE = "Наблюдения за влажностью в теплице"
SOURCE_URL = "local://src_112"
SOURCE_RELATIVE_PATH = Path("docs") / "demo" / "sources" / "src_112.txt"

DEMO_USERS = [
    {
        "username": "student_test01",
        "password": "Test#2026",
        "first_name": "Иван",
        "last_name": "Тестов",
        "role": User.Role.STUDENT,
        "group": "6233",
        "teaches": [],
    },
    {
        "username": "student_test02",
        "password": "Test#2026",
        "first_name": "Пётр",
        "last_name": "Иванов",
        "role": User.Role.STUDENT,
        "group": "6233",
        "teaches": [],
    },
    {
        "username": "student_test03",
        "password": "Test#2026",
        "first_name": "Анна",
        "last_name": "Соколова",
        "role": User.Role.STUDENT,
        "group": "6234",
        "teaches": [],
    },
    {
        "username": "teacher_test01",
        "password": "Teach#2026",
        "first_name": "Сергей",
        "last_name": "Смирнов",
        "role": User.Role.TEACHER,
        "group": None,
        "teaches": ["6233"],
    },
    {
        "username": "teacher_test02",
        "password": "Teach#2026",
        "first_name": "Чужой",
        "last_name": "Преподаватель",
        "role": User.Role.TEACHER,
        "group": None,
        "teaches": ["6234"],
    },
]

ADMIN_CREDENTIALS = {
    "username": "admin",
    "password": "Admin#2026",
    "first_name": "Администратор",
    "last_name": "",
    "role": User.Role.TEACHER,
    "group": None,
    "teaches": ["6233", "6234"],
}

GROUP_CODES = ["6233", "6234"]


# --- Text helpers (fallback if matching.tokens is not implemented yet) -----
def _fallback_normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFC", text or "")
    text = text.lower()
    # Join a hyphen-line-break between letters (e.g. "слово-\nпродолжение").
    text = re.sub(r"(?<=[^\W\d_])-\s*\n\s*(?=[^\W\d_])", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _normalize_text(text: str) -> str:
    """Use matching.tokens.normalize_text when available, else a local copy."""
    try:
        from matching.tokens import normalize_text as impl
    except Exception:
        return _fallback_normalize_text(text)
    try:
        return impl(text)
    except Exception:
        return _fallback_normalize_text(text)


def split_source_paragraphs(text: str):
    """Return ``[(raw, start, end), ...]`` paragraphs with offsets in ``text``.

    Source files in the demo use one paragraph per line. If a text contains
    blank-line-separated blocks, those blocks are treated as paragraphs;
    otherwise every non-empty line is a paragraph. Paragraph 1..3 of
    src_112.txt therefore map to source tokens [0,7), [7,15), [15,22) and
    paragraph 4 to [22,51), as required for the demo matches.
    """
    text = text or ""
    if re.search(r"\n[ \t]*\n", text):
        blocks = []
        for match in re.finditer(r"(?:^|\n)([^\n](?:.|\n)*?)(?=\n[ \t]*\n|\Z)", text):
            body = match.group(1)
            lead = len(body) - len(body.lstrip())
            raw = body.strip()
            if raw:
                start = match.start(1) + lead
                blocks.append((raw, start, start + len(raw)))
        if blocks:
            return blocks

    paragraphs = []
    for match in re.finditer(r"[^\n]+", text):
        raw = match.group(0).strip()
        if raw:
            start = match.start() + (len(match.group(0)) - len(match.group(0).lstrip()))
            paragraphs.append((raw, start, start + len(raw)))
    return paragraphs


class Command(BaseCommand):
    help = (
        "Идемпотентно наполняет демо-БД: группы 6233/6234, учебные пользователи, "
        "источник src_112 с версией 1, абзацами и шинглами. "
        "Только при DEMO=1 или с флагом --demo/--allow."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--demo",
            "--allow",
            dest="allow",
            action="store_true",
            help="Разрешить запуск без переменной окружения DEMO=1.",
        )
        admin_group = parser.add_mutually_exclusive_group()
        admin_group.add_argument(
            "--with-admin",
            dest="with_admin",
            action="store_true",
            help="Создать/обновить staff-пользователя admin / Admin#2026.",
        )
        admin_group.add_argument(
            "--no-admin",
            dest="no_admin",
            action="store_true",
            help="Не создавать staff-пользователя admin.",
        )

    # --- guard ------------------------------------------------------------
    def _is_demo_allowed(self, options) -> bool:
        return os.environ.get("DEMO") == "1" or bool(options.get("allow"))

    def _should_create_admin(self, options) -> bool:
        if options.get("with_admin"):
            return True
        if options.get("no_admin"):
            return False
        # Default in demo mode: create admin unless DEMO_ADMIN explicitly disables it.
        raw = os.environ.get("DEMO_ADMIN", "1").strip().lower()
        return raw not in ("0", "false", "no", "off", "нет")

    # --- source text ------------------------------------------------------
    def _read_source_text(self) -> str:
        path = Path(settings.BASE_DIR) / SOURCE_RELATIVE_PATH
        if not path.exists():
            raise CommandError(
                f"Не найден файл источника {path}. Ожидается текст из docs/demo/sources/src_112.txt."
            )
        raw = path.read_text(encoding="utf-8-sig")
        return raw.replace("\r\n", "\n").replace("\r", "\n").strip()

    # --- main -------------------------------------------------------------
    def handle(self, *args, **options):
        if not self._is_demo_allowed(options):
            raise CommandError(
                "seed_demo запускается только в демо-режиме: установите DEMO=1 "
                "или передайте --demo/--allow."
            )

        created_groups = []
        created_users = []
        updated_users = []

        with transaction.atomic():
            # 1. Study groups.
            groups = {}
            for code in GROUP_CODES:
                group, was_created = StudyGroup.objects.get_or_create(
                    code=code, defaults={"title": ""}
                )
                groups[code] = group
                if was_created:
                    created_groups.append(code)

            # 2. Demo users (passwords always re-applied so the documented
            #    credentials keep working after a rerun).
            users_spec = list(DEMO_USERS)
            if self._should_create_admin(options):
                users_spec.append(ADMIN_CREDENTIALS)

            for spec in users_spec:
                username = spec["username"]
                is_admin = username == "admin"
                user, was_created = User.objects.get_or_create(username=username)
                user.first_name = spec["first_name"]
                user.last_name = spec["last_name"]
                user.role = spec["role"]
                user.study_group = groups.get(spec["group"]) if spec["group"] else None
                user.is_active = True
                user.is_staff = bool(is_admin)
                user.is_superuser = bool(is_admin)
                user.set_password(spec["password"])
                user.save()
                user.teaches.set([groups[code] for code in spec["teaches"]])
                if was_created:
                    created_users.append(username)
                else:
                    updated_users.append(username)

            # 3. Active source + immutable version keyed by text hash.
            source, source_created = Source.objects.get_or_create(
                code=SOURCE_CODE,
                defaults={
                    "title": SOURCE_TITLE,
                    "url": SOURCE_URL,
                    "is_active": True,
                },
            )
            if not source_created:
                source.title = SOURCE_TITLE
                source.url = SOURCE_URL
                source.is_active = True
                source.save(update_fields=["title", "url", "is_active"])

            text = self._read_source_text()
            sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
            source_version, version_created = SourceVersion.objects.get_or_create(
                source=source,
                sha256=sha256,
                defaults={"version": 1, "text": text},
            )
            # If the same source already has other versions (e.g. admin import),
            # the unique (source, sha256) lookup above still prevents duplicates;
            # a brand-new hash from the demo file is always assigned the next
            # numeric version if version 1 is taken.
            if version_created and source.versions.exclude(pk=source_version.pk).exists():
                used = set(
                    source.versions.exclude(pk=source_version.pk).values_list(
                        "version", flat=True
                    )
                )
                next_version = 1
                while next_version in used:
                    next_version += 1
                if next_version != source_version.version:
                    # Only possible if the demo text changed while another
                    # version already occupies 1: recreate the row properly.
                    source_version.delete()
                    source_version = SourceVersion.objects.create(
                        source=source, version=next_version, text=text, sha256=sha256
                    )
                    version_created = True

        # 4. Source paragraph Fragments and the search index.
        #    matching.services.index_source_version is imported lazily: it may
        #    not exist yet when the foundation is verified; rerunning seed
        #    after matching is implemented builds the shingles.
        #
        #    When the service is available it owns fragment creation (per
        #    contract it creates source paragraph Fragments + Shingles). We
        #    clear any fallback/previous source fragments first, so the
        #    service behaves idempotently no matter whether it detects an
        #    existing index by shingles or by fragments: a run must never
        #    leave shingles unbuilt just because fallback fragments exist.
        #    If the service is missing/fails or only builds shingles, the
        #    fallback paragraphs below recreate the 4 source Fragments.
        index_note = None
        index_result = None
        fragments_created = 0
        index_fn = None
        try:
            from matching.services import index_source_version
        except Exception as exc:  # ImportError, missing function, import-time error
            index_source_version = None
            index_note = (
                "matching.services.index_source_version пока недоступен "
                f"({exc.__class__.__name__}); шинглы не построены. "
                "Повторите seed_demo после реализации matching."
            )

        if index_source_version is not None and not callable(index_source_version):
            index_note = (
                "matching.services.index_source_version не является вызываемой "
                "функцией; шинглы не построены. Повторите seed_demo после реализации matching."
            )
            index_source_version = None

        if index_source_version is not None:
            index_fn = index_source_version
            # Let the service recreate the source fragments itself.
            source_version.fragments.all().delete()
            try:
                index_result = index_fn(source_version)
            except Exception as exc:
                index_note = (
                    "matching.services.index_source_version завершился ошибкой "
                    f"({exc.__class__.__name__}: {exc}); шинглы могут быть не построены. "
                    "Исправьте matching и повторите seed_demo."
                )

        def ensure_fallback_fragments() -> int:
            if source_version.fragments.exists():
                return 0
            rows = [
                Fragment(
                    source_version=source_version,
                    ordinal=ordinal,
                    raw=raw,
                    normalized=_normalize_text(raw),
                    start_offset=start,
                    end_offset=end,
                )
                for ordinal, (raw, start, end) in enumerate(
                    split_source_paragraphs(text)
                )
            ]
            Fragment.objects.bulk_create(rows)
            return len(rows)

        # Service absent, failed, or built only the shingle index: keep the
        # paragraph rows so the source is browsable/reportable either way.
        fragments_created += ensure_fallback_fragments()

        shingles_count = Shingle.objects.filter(source_version=source_version).count()
        if shingles_count == 0 and index_note is None:
            index_note = (
                "Шинглы не построены (индекс пуст). Проверьте matching.services.index_source_version "
                "и повторите seed_demo."
            )

        # --- Report -------------------------------------------------------
        counts = {
            "users": User.objects.count(),
            "groups": StudyGroup.objects.count(),
            "sources": Source.objects.count(),
            "sourceversions": SourceVersion.objects.count(),
            "fragments": Fragment.objects.count(),
            "fragments_source": Fragment.objects.filter(
                source_version=source_version
            ).count(),
            "fragments_work": Fragment.objects.filter(work__isnull=False).count(),
            "shingles": shingles_count,
        }
        self.stdout.write(
            "seed_demo: "
            + (
                "созданы группы: "
                + (", ".join(created_groups) if created_groups else "нет (уже были)")
                + "; "
            )
            + (
                "созданы пользователи: "
                + (", ".join(created_users) if created_users else "нет")
                + ("; обновлены: " + ", ".join(updated_users) if updated_users else "")
                + "; "
            )
            + f"источник {SOURCE_CODE} (v{source_version.version}, sha256 {sha256[:12]}…): "
            + ("создан" if source_created or version_created else "уже был")
        )
        self.stdout.write(
            "ИТОГО: "
            f"пользователей={counts['users']}, групп={counts['groups']}, "
            f"источников={counts['sources']}, версий_источников={counts['sourceversions']}, "
            f"фрагментов={counts['fragments']} "
            f"(источник={counts['fragments_source']}, работы={counts['fragments_work']}), "
            f"шинглов={counts['shingles']}"
        )
        if index_result is not None:
            self.stdout.write(f"index_source_version -> {index_result}")
        if index_note:
            self.stdout.write(self.style.WARNING("ПРИМЕЧАНИЕ: " + index_note))
