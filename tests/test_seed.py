"""Seed idempotency and source index checks (isolated QA database)."""
from __future__ import annotations

import hashlib
import io
import os
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts.models import StudyGroup, User
from works.models import Fragment, Shingle, Source, SourceVersion
from tests.helpers import DEMO_SOURCES, SOURCE_TITLE, SOURCE_URL

SOURCE_FILE = DEMO_SOURCES / "src_112.txt"


def run_seed(*args: str) -> str:
    out = io.StringIO()
    with mock.patch.dict(os.environ, {"DEMO": "1"}):
        call_command("seed_demo", "--no-admin", *args, verbosity=0, stdout=out, stderr=out)
    return out.getvalue()


def seed_counts() -> dict:
    return {
        "users": User.objects.count(),
        "groups": StudyGroup.objects.count(),
        "sources": Source.objects.count(),
        "source_versions": SourceVersion.objects.count(),
        "source_fragments": Fragment.objects.filter(source_version__isnull=False).count(),
        "source_only_fragments": Fragment.objects.filter(
            source_version__isnull=False, work__isnull=True
        ).count(),
        "work_fragments": Fragment.objects.filter(work__isnull=False).count(),
        "shingles": Shingle.objects.count(),
    }


def test_seed_demo_creates_expected_reference_data():
    """After the session seed: groups, users, roles, src_112 v1 with index."""
    groups = {g.code: g for g in StudyGroup.objects.all()}
    assert "6233" in groups and "6234" in groups

    s1 = User.objects.get(username="student_test01")
    assert s1.last_name == "Тестов" and s1.first_name == "Иван"
    assert s1.role == "student"
    assert s1.study_group is not None and s1.study_group.code == "6233"
    assert s1.check_password("Test#2026")
    assert s1.is_authenticated  # trivial property; ensure it is a real User

    s2 = User.objects.get(username="student_test02")
    assert s2.last_name == "Иванов" and s2.study_group.code == "6233"

    s3 = User.objects.get(username="student_test03")
    assert s3.study_group.code == "6234"

    t1 = User.objects.get(username="teacher_test01")
    assert t1.last_name == "Смирнов" and t1.role == "teacher"
    assert t1.check_password("Teach#2026")
    assert list(t1.teaches.values_list("code", flat=True)) == ["6233"]

    t2 = User.objects.get(username="teacher_test02")
    assert t2.role == "teacher"
    assert list(t2.teaches.values_list("code", flat=True)) == ["6234"]

    # QA seeds with --no-admin: no staff account.
    assert not User.objects.filter(username="admin").exists()

    # Single active source src_112, version 1, text from docs/demo/sources.
    assert Source.objects.count() == 1
    source = Source.objects.get(code="src_112")
    assert source.title == SOURCE_TITLE
    assert source.url == SOURCE_URL
    assert source.is_active is True
    versions = list(source.versions.all())
    assert len(versions) == 1
    version = versions[0]
    expected_text = SOURCE_FILE.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").strip()
    assert version.version == 1
    assert version.text == expected_text
    assert version.sha256 == hashlib.sha256(expected_text.encode("utf-8")).hexdigest()

    # Source paragraphs + shingles built by seed (via index_source_version).
    frags = list(version.fragments.order_by("ordinal"))
    assert len(frags) == 4
    assert [f.ordinal for f in frags] == [0, 1, 2, 3]
    assert frags[0].raw.startswith("Датчики измеряют влажность почвы")
    assert frags[3].raw.startswith("Вечером оператор станции")
    shingles = Shingle.objects.filter(source_version=version).count()
    assert shingles >= 35, f"expected source shingles indexed, got {shingles}"


def test_seed_demo_is_idempotent():
    """Running seed_demo twice does not change any row counts or versions."""
    before = seed_counts()
    assert before["shingles"] > 0, "source index missing before re-seed (matching not ready?)"

    run_seed()
    after_first = seed_counts()
    run_seed()
    after_second = seed_counts()

    assert after_first == before, f"re-seed changed counts: {before} -> {after_first}"
    assert after_second == before, f"second re-seed changed counts: {before} -> {after_second}"

    source = Source.objects.get(code="src_112")
    assert source.versions.count() == 1
    assert list(source.versions.values_list("version", flat=True)) == [1]
    assert source.latest_version.fragments.count() == 4
    assert Shingle.objects.filter(source_version=source.latest_version).count() >= 35


def test_seed_requires_demo_guard():
    """Without DEMO=1 and without --allow/--demo the command refuses to run."""
    before = seed_counts()
    out = io.StringIO()
    env = dict(os.environ)
    env.pop("DEMO", None)
    with mock.patch.dict(os.environ, env, clear=True):
        with pytest.raises(CommandError):
            call_command("seed_demo", verbosity=0, stdout=out, stderr=out)
    assert seed_counts() == before


def test_index_source_version_is_idempotent():
    """matching.services.index_source_version can be re-run without duplicates."""
    from matching.services import index_source_version

    source = Source.objects.get(code="src_112")
    version = source.latest_version
    shingles_before = Shingle.objects.filter(source_version=version).count()
    frags_before = version.fragments.count()
    assert shingles_before > 0 and frags_before == 4

    index_source_version(version)
    index_source_version(version)

    assert Shingle.objects.filter(source_version=version).count() == shingles_before
    assert version.fragments.count() == frags_before
    assert source.versions.count() == 1
