"""Django tests for upload, web works pages and the works JSON API.

Uses the real demo files, real extraction, real matching (seeded source +
shingles) against an isolated test database and a temporary MEDIA_ROOT.
"""
from __future__ import annotations

import hashlib
import io
import shutil
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings

from accounts.models import StudyGroup, User
from works.models import (
    Check,
    Decision,
    Delivery,
    Fragment,
    Match,
    Source,
    Work,
)

BASE = Path(settings.BASE_DIR)
DEMO_INPUT = BASE / "docs" / "demo" / "input"
DEMO_SOURCES = BASE / "docs" / "demo" / "sources"

_TMP_ROOT = BASE / ".tmp"
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
TEST_MEDIA_ROOT = Path(tempfile.mkdtemp(prefix="works_tests_media_", dir=str(_TMP_ROOT)))

REF05_DOCX = DEMO_INPUT / "ref_05.docx"
REF05_PDF = DEMO_INPUT / "ref_05.pdf"
REF17_DOCX = DEMO_INPUT / "ref_17.docx"
ORIGINAL_DOCX = DEMO_INPUT / "original_01.docx"
SRC_TXT = DEMO_SOURCES / "src_112.txt"
REF05_BYTES = REF05_DOCX.read_bytes()


def make_padded_docx(src_bytes: bytes, target_size: int) -> bytes:
    """Rebuild ref_05.docx as a valid DOCX zip whose size is exactly target_size."""
    zin = zipfile.ZipFile(io.BytesIO(src_bytes))
    entries = [
        (info.filename, info.compress_type, zin.read(info.filename))
        for info in zin.infolist()
    ]
    zin.close()

    def build(pad_len: int) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
            for name, compress_type, data in entries:
                zout.writestr(name, data, compress_type=compress_type)
            zout.writestr(
                zipfile.ZipInfo("word/padding.bin"),
                b"\x00" * pad_len,
                compress_type=zipfile.ZIP_STORED,
            )
        return buf.getvalue()

    base = build(0)
    pad = target_size - len(base)
    assert pad >= 0
    out = build(pad)
    assert len(out) == target_size
    return out


def make_scan_pdf() -> bytes:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.draw_rect(pymupdf.Rect(50, 50, 300, 300), color=(0, 0, 0), fill=(0.8, 0.8, 0.8))
    data = doc.tobytes()
    doc.close()
    return data


@override_settings(MEDIA_ROOT=str(TEST_MEDIA_ROOT))
class WorksIngestionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", "--demo", "--no-admin", stdout=io.StringIO())
        cls.student1 = User.objects.get(username="student_test01")
        cls.student2 = User.objects.get(username="student_test02")
        cls.student3 = User.objects.get(username="student_test03")
        cls.teacher1 = User.objects.get(username="teacher_test01")
        cls.teacher2 = User.objects.get(username="teacher_test02")

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEST_MEDIA_ROOT, ignore_errors=True)

    # --- helpers ----------------------------------------------------------
    def _login(self, username: str, password: str, client=None):
        client = client or self.client
        self.assertTrue(client.login(username=username, password=password))

    def _payload(self, source, filename=None, **fields):
        if isinstance(source, (str, Path)):
            path = Path(source)
            data, fname = path.read_bytes(), filename or path.name
        else:
            data, fname = source, filename
        payload = {
            "file": SimpleUploadedFile(fname, data),
            "kind": fields.pop("kind", "referat"),
            "discipline": fields.pop("discipline", "ОКПО"),
        }
        payload.update(fields)
        return payload

    def _api_upload(self, client, source, filename=None, **fields):
        return client.post(
            "/api/v1/works",
            self._payload(source, filename, **fields),
            format="multipart",
        )

    def _web_upload(self, client, source, filename=None, **fields):
        return client.post(
            "/works/new/",
            self._payload(source, filename, **fields),
            format="multipart",
        )

    def _media_count(self) -> int:
        return sum(1 for p in TEST_MEDIA_ROOT.rglob("*") if p.is_file())

    # --- web upload + detail ----------------------------------------------
    def test_web_upload_ref05_docx_creates_checked_work(self):
        self._login("student_test01", "Test#2026")
        r = self._web_upload(self.client, REF05_DOCX, kind="referat", discipline="ОКПО")
        self.assertEqual(r.status_code, 302)
        loc = r["Location"]
        self.assertRegex(loc, r"^/works/[0-9a-f-]{36}/$")
        work_id = loc.strip("/").split("/")[-1]
        work = Work.objects.get(pk=work_id)

        self.assertEqual(work.author_id, self.student1.pk)
        self.assertEqual(work.group.code, "6233")
        self.assertEqual(work.title, "ref_05")  # fallback = file stem
        self.assertEqual(work.kind, "referat")
        self.assertEqual(work.discipline, "ОКПО")
        self.assertEqual(work.file_name, "ref_05.docx")
        self.assertEqual(work.file_format, "docx")
        self.assertEqual(work.size, len(REF05_BYTES))
        self.assertEqual(work.sha256, hashlib.sha256(REF05_BYTES).hexdigest())
        self.assertEqual(work.status, "checked")
        self.assertEqual(work.error_code, "")
        self.assertEqual(work.page_count, None)
        self.assertFalse(work.page_count_estimated)
        self.assertEqual(work.char_count, len(work.extracted_text))
        self.assertTrue(work.extracted_text.startswith("В небольшой школьной оранжерее"))

        # Private storage under media/works/<uuid>/<name>.
        self.assertEqual(work.file.name, f"works/{work.id}/ref_05.docx")
        self.assertTrue((TEST_MEDIA_ROOT / work.file.name).is_file())

        # Paragraph fragments + offsets + shared normalization.
        from matching.tokens import normalize_text

        fragments = list(work.fragments.order_by("ordinal"))
        self.assertEqual(len(fragments), 8)
        self.assertEqual([f.ordinal for f in fragments], list(range(8)))
        for fragment in fragments:
            self.assertEqual(
                work.extracted_text[fragment.start_offset : fragment.end_offset],
                fragment.raw,
            )
            self.assertEqual(fragment.normalized, normalize_text(fragment.raw))

        # Check result computed by matching (3 exact quotes -> 78%).
        check = work.check
        self.assertIsInstance(check, Check)
        self.assertTrue(7600 <= check.uniqueness_bp <= 8000)
        self.assertEqual(check.borrowed_bp, 10000 - check.uniqueness_bp)
        matches = list(check.matches.all())
        self.assertEqual(len(matches), 3)
        self.assertTrue(all(m.kind == "exact" for m in matches))

        # Redirect target renders the success message and the contract context.
        r = self.client.get(loc)
        self.assertEqual(r.status_code, 200)
        html = r.content.decode("utf-8")
        self.assertIn("Работа загружена", html)
        ctx = r.context
        for key in (
            "work",
            "fragments",
            "is_teacher",
            "can_decide",
            "extracted_text",
            "decision",
            "decision_label",
            "report_url",
            "pdf_url",
        ):
            self.assertIn(key, ctx)
        self.assertFalse(ctx["is_teacher"])
        self.assertFalse(ctx["can_decide"])
        self.assertIsNone(ctx["decision"])
        self.assertEqual(ctx["decision_label"], "Ожидает решения")
        self.assertEqual(ctx["report_url"], f"/works/{work.id}/report/")
        self.assertEqual(ctx["pdf_url"], f"/works/{work.id}/report.pdf")
        self.assertEqual(ctx["extracted_text"], work.extracted_text)

        # Student list page renders the work.
        r = self.client.get("/works/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(work_id, r.content.decode("utf-8"))

    def test_detail_context_with_decision_and_delivery(self):
        self._login("student_test01", "Test#2026")
        r = self._web_upload(self.client, REF05_DOCX)
        work = Work.objects.order_by("-created_at").first()
        decision = Decision.objects.create(
            work=work,
            teacher=self.teacher1,
            decision="admitted",
            comment="Заимствования оформлены корректно",
            revision=1,
        )
        delivery = Delivery.objects.create(
            work=work,
            revision=1,
            snapshot={"work_id": str(work.id)},
            state="pending",
        )
        r = self.client.get(f"/works/{work.id}/")
        self.assertEqual(r.status_code, 200)
        html = r.content.decode("utf-8")
        self.assertIn("Допущена к защите", html)
        self.assertIn("Заимствования оформлены корректно", html)
        self.assertIn("Ожидает отправки", html)
        self.assertEqual(r.context["decision"].pk, decision.pk)
        self.assertEqual(r.context["decision"].decision, "admitted")
        self.assertEqual(r.context["decision"].comment, "Заимствования оформлены корректно")
        self.assertEqual(r.context["decision_label"], "Допущена к защите")
        self.assertEqual(r.context["delivery"].pk, delivery.pk)
        self.assertEqual(r.context["delivery"].state, "pending")

        self._login("teacher_test01", "Teach#2026")
        r = self.client.get(f"/works/{work.id}/")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context["can_decide"])
        self.assertIn("Заимствования оформлены корректно", r.content.decode("utf-8"))

    # --- API uploads + demo results + fragments + pagination --------------
    def test_api_upload_demo_results_fragments_and_pagination(self):
        self._login("student_test01", "Test#2026")

        r = self._api_upload(self.client, REF05_DOCX, title="", kind="referat", discipline="ОКПО")
        self.assertEqual(r.status_code, 201, r.content[:400])
        body = r.json()
        self.assertEqual(body["status"], "checked")
        self.assertEqual(body["file_name"], "ref_05.docx")
        self.assertEqual(body["size"], len(REF05_BYTES))
        self.assertEqual(body["title"], "ref_05")
        self.assertEqual(r["Location"], f"/api/v1/works/{body['id']}")
        self.assertTrue(7600 <= body["uniqueness_bp"] <= 8000)
        self.assertEqual(body["borrowed_bp"], 10000 - body["uniqueness_bp"])
        self.assertEqual(body["uniqueness"], body["uniqueness_bp"] / 100.0)
        self.assertEqual(body["actions"], {"view_report": True, "download_pdf": True, "decide": False})
        docx_id = body["id"]

        # ref_05.pdf: same 78% result, real page count, soft line breaks.
        r = self._api_upload(self.client, REF05_PDF, title="PDF-версия", kind="referat", discipline="ОКПО")
        self.assertEqual(r.status_code, 201, r.content[:400])
        pdf_body = r.json()
        self.assertEqual(pdf_body["status"], "checked")
        self.assertEqual(pdf_body["file_format"], "pdf")
        self.assertEqual(pdf_body["page_count"], 1)
        self.assertFalse(pdf_body["page_count_estimated"])
        self.assertTrue(7600 <= pdf_body["uniqueness_bp"] <= 8000)
        pdf_id = pdf_body["id"]

        # ref_17.docx: paraphrase (69-73%), one paraphrase match [71,100) -> [22,51).
        r = self._api_upload(self.client, REF17_DOCX, kind="Реферат", discipline="ОКПО")
        self.assertEqual(r.status_code, 201, r.content[:400])
        ref17_body = r.json()
        self.assertEqual(ref17_body["kind"], "referat")  # Russian label accepted
        self.assertEqual(ref17_body["title"], "ref_17")
        self.assertTrue(6900 <= ref17_body["uniqueness_bp"] <= 7300)
        work17 = Work.objects.get(pk=ref17_body["id"])
        matches17 = list(work17.check.matches.all())
        self.assertEqual(len(matches17), 1)
        self.assertEqual(matches17[0].kind, "paraphrase")
        self.assertEqual((matches17[0].work_start, matches17[0].work_end), (71, 100))
        self.assertEqual((matches17[0].source_start, matches17[0].source_end), (22, 51))

        # original_01.docx: no matches, >= 98%.
        r = self._api_upload(self.client, ORIGINAL_DOCX, title="Оригинал", kind="coursework", discipline="ОКПО")
        self.assertEqual(r.status_code, 201, r.content[:400])
        orig_body = r.json()
        self.assertEqual(orig_body["status"], "checked")
        self.assertGreaterEqual(orig_body["uniqueness_bp"], 9800)
        self.assertEqual(orig_body["check"]["tokens_n"], 78)
        self.assertEqual(Work.objects.get(pk=orig_body["id"]).check.matches.count(), 0)
        orig_id = orig_body["id"]

        # Fragments: list {ordinal, raw, normalized}; PDF/DOCX normalized equal.
        rf_docx = self.client.get(f"/api/v1/works/{docx_id}/fragments")
        rf_pdf = self.client.get(f"/api/v1/works/{pdf_id}/fragments")
        self.assertEqual(rf_docx.status_code, 200)
        self.assertEqual(rf_pdf.status_code, 200)
        f_docx, f_pdf = rf_docx.json(), rf_pdf.json()
        self.assertIsInstance(f_docx, list)
        self.assertEqual(len(f_docx), 8)
        self.assertEqual([i["ordinal"] for i in f_docx], list(range(8)))
        for item in f_docx + f_pdf:
            self.assertEqual(set(item.keys()), {"ordinal", "raw", "normalized"})
        self.assertEqual(
            [i["normalized"] for i in f_pdf], [i["normalized"] for i in f_docx]
        )
        self.assertTrue(any("\n" in i["raw"] for i in f_pdf))

        # Trailing-slash aliases work too.
        self.assertEqual(self.client.get(f"/api/v1/works/{docx_id}/fragments/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/v1/works/{docx_id}/").status_code, 200)
        self.assertEqual(self.client.get("/api/v1/works/").status_code, 200)

        # Detail payload: metadata, status, text, decision, actions.
        detail = self.client.get(f"/api/v1/works/{docx_id}").json()
        self.assertEqual(detail["id"], docx_id)
        self.assertEqual(detail["status"], "checked")
        self.assertEqual(detail["extracted_text"], detail["text"])
        self.assertTrue(detail["extracted_text"])
        self.assertEqual(detail["fragments_count"], 8)
        self.assertIsNone(detail["decision"])
        self.assertEqual(detail["decision_label"], "Ожидает решения")
        self.assertEqual(detail["check"]["uniqueness_bp"], detail["uniqueness_bp"])
        self.assertEqual(
            detail["fragments_url"], f"/api/v1/works/{docx_id}/fragments"
        )

        # Pagination: defaults 20, max 100, page 2 differs, bad values -> 400.
        lst = self.client.get("/api/v1/works")
        self.assertEqual(lst.status_code, 200)
        data = lst.json()
        self.assertEqual((data["page"], data["page_size"], data["count"]), (1, 20, 4))
        self.assertEqual(len(data["results"]), 4)
        p1 = self.client.get("/api/v1/works", {"page_size": 2, "page": 1}).json()
        p2 = self.client.get("/api/v1/works", {"page_size": 2, "page": 2}).json()
        self.assertEqual((len(p1["results"]), len(p2["results"])), (2, 2))
        self.assertEqual(p1["pages"], 2)
        self.assertTrue(p1["has_next"])
        self.assertTrue(p2["has_previous"])
        self.assertFalse({x["id"] for x in p1["results"]} & {x["id"] for x in p2["results"]})
        big = self.client.get("/api/v1/works", {"page_size": 1000}).json()
        self.assertEqual(big["page_size"], 100)
        for bad in ({"page": 0}, {"page": "x"}, {"page_size": 0}, {"page_size": "x"}):
            rr = self.client.get("/api/v1/works", bad)
            self.assertEqual(rr.status_code, 400)
            self.assertIn("code", rr.json())
            self.assertIn("message", rr.json())

        # Filters on own list.
        self.assertEqual(self.client.get("/api/v1/works", {"status": "checked"}).json()["count"], 4)
        self.assertEqual(self.client.get("/api/v1/works", {"status": "queued"}).json()["count"], 0)
        self.assertEqual(self.client.get("/api/v1/works", {"group": "6233"}).json()["count"], 4)
        self.assertEqual(self.client.get("/api/v1/works", {"group": "6234"}).json()["count"], 0)
        self.assertEqual(self.client.get("/api/v1/works", {"surname": "тестов"}).json()["count"], 4)
        self.assertEqual(self.client.get("/api/v1/works", {"surname": "иванов"}).json()["count"], 0)

        # Invalid/unknown UUID -> JSON 404 (not HTML).
        for bad_id in ("not-a-uuid", str(uuid.uuid4())):
            rr = self.client.get(f"/api/v1/works/{bad_id}")
            self.assertEqual(rr.status_code, 404)
            self.assertEqual(rr.json()["code"], "NOT_FOUND")
            rr = self.client.get(f"/api/v1/works/{bad_id}/fragments")
            self.assertEqual(rr.status_code, 404)
            self.assertEqual(rr.json()["code"], "NOT_FOUND")
        self.assertEqual(self.client.get(f"/api/v1/works/{orig_id}").status_code, 200)

        # Method not allowed -> JSON 405.
        rr = self.client.delete(f"/api/v1/works/{docx_id}")
        self.assertEqual(rr.status_code, 405)
        self.assertEqual(rr.json()["code"], "METHOD_NOT_ALLOWED")
        rr = self.client.delete("/api/v1/works")
        self.assertEqual(rr.status_code, 405)

    # --- access matrix + teacher list filters -----------------------------
    def test_access_matrix_teacher_filters_and_roles(self):
        # Fixtures: student1 (6233) 2 works; student2 (6233) 1 work; student3 (6234) 1 work.
        self._login("student_test01", "Test#2026")
        for _ in range(2):
            self.assertEqual(self._api_upload(self.client, REF05_DOCX).status_code, 201)
        s1_work = Work.objects.filter(author=self.student1).order_by("-created_at").first()
        self._login("student_test02", "Test#2026")
        self.assertEqual(self._api_upload(self.client, ORIGINAL_DOCX).status_code, 201)
        s2_work = Work.objects.filter(author=self.student2).first()
        self._login("student_test03", "Test#2026")
        self.assertEqual(self._api_upload(self.client, REF17_DOCX).status_code, 201)
        s3_work = Work.objects.filter(author=self.student3).first()

        # Anonymous: browser redirects, API JSON 401.
        anon = Client()
        for path in ("/works/", "/works/new/", f"/works/{s1_work.id}/", "/teacher/works/"):
            rr = anon.get(path)
            self.assertEqual(rr.status_code, 302, path)
            self.assertTrue(rr["Location"].startswith("/login/"), path)
        for path in ("/api/v1/works", f"/api/v1/works/{s1_work.id}", f"/api/v1/works/{s1_work.id}/fragments"):
            rr = anon.get(path)
            self.assertEqual(rr.status_code, 401, path)
            self.assertEqual(rr.json()["code"], "UNAUTHORIZED")
            self.assertTrue(rr.json()["message"])
        rr = anon.post("/api/v1/works", {"kind": "referat"}, format="multipart")
        self.assertEqual(rr.status_code, 401)
        self.assertEqual(rr.json()["code"], "UNAUTHORIZED")

        # Student2: no access to student1's work (same group, but only own).
        self._login("student_test02", "Test#2026")
        self.assertEqual(self.client.get(f"/works/{s1_work.id}/").status_code, 404)
        rr = self.client.get(f"/api/v1/works/{s1_work.id}")
        self.assertEqual((rr.status_code, rr.json()["code"]), (404, "NOT_FOUND"))
        self.assertEqual(self.client.get(f"/api/v1/works/{s1_work.id}/fragments").status_code, 404)
        own = self.client.get("/api/v1/works").json()
        self.assertEqual(own["count"], 1)
        self.assertEqual(own["results"][0]["id"], str(s2_work.id))
        self.assertNotIn(str(s1_work.id), self.client.get("/works/").content.decode("utf-8"))

        # Teacher1 (teaches 6233): sees student1 + student2 works, not 6234.
        self._login("teacher_test01", "Teach#2026")
        r = self.client.get("/teacher/works/")
        self.assertEqual(r.status_code, 200)
        ids = {str(w.id) for w in r.context["works"]}
        self.assertEqual(ids, {str(s1_work.id), str(s2_work.id), str(Work.objects.filter(author=self.student1).order_by("created_at").first().id)})
        self.assertNotIn(str(s3_work.id), ids)
        self.assertEqual([g.code for g in r.context["groups"]], ["6233"])
        self.assertEqual(set(r.context["filters"].keys()), {"surname", "status", "group"})
        self.assertEqual(r.context["status_choices"], Work.STATUS_CHOICES)

        # Case-insensitive Cyrillic surname over first/last/full name.
        for query in ("Тестов", "тестов", "ТЕСТОВ", "Тестов Иван"):
            rr = self.client.get("/teacher/works/", {"surname": query})
            self.assertEqual(rr.status_code, 200)
            found = {str(w.id) for w in rr.context["works"]}
            self.assertEqual(found, {str(s1_work.id), str(Work.objects.filter(author=self.student1).order_by("created_at").first().id)}, query)
            self.assertEqual(rr.context["filters"]["surname"], query)
        rr = self.client.get("/teacher/works/", {"surname": "иванов"})
        self.assertEqual({str(w.id) for w in rr.context["works"]}, {str(s2_work.id)})
        rr = self.client.get("/teacher/works/", {"surname": "Пётр"})
        self.assertEqual({str(w.id) for w in rr.context["works"]}, {str(s2_work.id)})
        rr = self.client.get("/teacher/works/", {"surname": "Соколова"})
        self.assertEqual(rr.context["works"], [])

        # Status/group filters: foreign group -> empty; combined filters kept.
        self.assertEqual(len(self.client.get("/teacher/works/", {"group": "6233"}).context["works"]), 3)
        self.assertEqual(self.client.get("/teacher/works/", {"group": "6234"}).context["works"], [])
        self.assertEqual(len(self.client.get("/teacher/works/", {"status": "checked"}).context["works"]), 3)
        self.assertEqual(self.client.get("/teacher/works/", {"status": "queued"}).context["works"], [])
        self.assertEqual(self.client.get("/teacher/works/", {"status": "bogus"}).context["works"], [])
        rr = self.client.get(
            "/teacher/works/",
            {"surname": "Тестов", "status": "checked", "group": "6233"},
        )
        self.assertEqual(len(rr.context["works"]), 2)
        self.assertEqual(
            rr.context["filters"],
            {"surname": "Тестов", "status": "checked", "group": "6233"},
        )

        # Teacher API list: same scope + filters.
        rr = self.client.get("/api/v1/works")
        self.assertEqual(rr.status_code, 200)
        self.assertEqual(rr.json()["count"], 3)
        self.assertEqual(
            {x["id"] for x in self.client.get("/api/v1/works", {"surname": "тестов"}).json()["results"]},
            {str(s1_work.id), str(Work.objects.filter(author=self.student1).order_by("created_at").first().id)},
        )
        self.assertEqual(self.client.get("/api/v1/works", {"surname": "иванов"}).json()["count"], 1)
        self.assertEqual(self.client.get("/api/v1/works", {"group": "6234"}).json()["count"], 0)
        self.assertEqual(self.client.get("/api/v1/works", {"status": "checked"}).json()["count"], 3)
        self.assertEqual(self.client.get("/api/v1/works", {"status": "queued"}).json()["count"], 0)

        # Teacher1 may view the group work card; can_decide True; API decide action.
        rr = self.client.get(f"/works/{s1_work.id}/")
        self.assertEqual(rr.status_code, 200)
        self.assertTrue(rr.context["is_teacher"])
        self.assertTrue(rr.context["can_decide"])
        detail = self.client.get(f"/api/v1/works/{s1_work.id}").json()
        self.assertTrue(detail["can_decide"])
        self.assertTrue(detail["actions"]["decide"])

        # Teacher2 (teaches 6234): foreign -> 404; own group only.
        self._login("teacher_test02", "Teach#2026")
        self.assertEqual(self.client.get(f"/works/{s1_work.id}/").status_code, 404)
        self.assertEqual(self.client.get(f"/api/v1/works/{s1_work.id}").status_code, 404)
        self.assertEqual(self.client.get(f"/api/v1/works/{s1_work.id}/fragments").status_code, 404)
        rr = self.client.get("/teacher/works/")
        self.assertEqual({str(w.id) for w in rr.context["works"]}, {str(s3_work.id)})
        self.assertEqual(self.client.get("/api/v1/works").json()["count"], 1)
        self.assertEqual(self.client.get("/api/v1/works", {"surname": "Тестов"}).json()["count"], 0)

        # Teacher cannot upload: GET -> redirect to cabinet, POST -> 403.
        rr = self.client.get("/works/new/")
        self.assertEqual((rr.status_code, rr["Location"]), (302, "/teacher/works/"))
        self.assertEqual(self._web_upload(self.client, REF05_DOCX).status_code, 403)
        rr = self._api_upload(self.client, REF05_DOCX)
        self.assertEqual((rr.status_code, rr.json()["code"]), (403, "FORBIDDEN"))
        self.assertEqual(Work.objects.count(), 4)

        # Student cannot open the teacher cabinet.
        self._login("student_test01", "Test#2026")
        self.assertEqual(self.client.get("/teacher/works/").status_code, 403)

        # Staff sees everything (all groups, foreign works, API list all).
        staff = User.objects.create_user(
            username="staff_test", password="Staff#2026", role="teacher",
            is_staff=True, is_superuser=True,
        )
        self._login("staff_test", "Staff#2026")
        self.assertEqual(self.client.get(f"/works/{s1_work.id}/").status_code, 200)
        self.assertEqual(self.client.get(f"/works/{s3_work.id}/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/v1/works/{s3_work.id}").status_code, 200)
        rr = self.client.get("/teacher/works/")
        self.assertEqual(len(rr.context["works"]), 4)
        self.assertEqual([g.code for g in rr.context["groups"]], ["6233", "6234"])
        self.assertEqual(self.client.get("/api/v1/works").json()["count"], 4)

    # --- rejected uploads --------------------------------------------------
    def test_rejected_uploads_leave_no_work_or_media(self):
        from docx import Document

        self._login("student_test02", "Test#2026")  # no works yet
        self.assertEqual(Work.objects.count(), 0)

        empty_docx = io.BytesIO()
        Document().save(empty_docx)
        cases = [
            ("txt extension", SRC_TXT.read_bytes(), "src_112.txt", 415, "INVALID_FORMAT", "Допустимые форматы: DOCX, PDF"),
            ("zero-byte docx", b"", "empty.docx", 422, "NO_TEXT", "Файл не содержит текста"),
            ("empty docx", empty_docx.getvalue(), "empty.docx", 422, "NO_TEXT", "Файл не содержит текста"),
            ("truncated docx", REF05_BYTES[:200], "broken.docx", 422, "CORRUPT_DOCX", "Не удалось прочитать файл"),
            ("jpeg as pdf", b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 100, "work.pdf", 422, "CORRUPT_PDF", "Файл повреждён или не является документом PDF"),
            ("scan pdf", make_scan_pdf(), "scan_no_text.pdf", 422, "PDF_NO_TEXT", "В файле не найден текст. Загрузите файл с текстовым слоем"),
            ("plain text as docx", b"plain text, not a docx", "fake.docx", 422, "CORRUPT_DOCX", "Файл повреждён или не является документом DOCX"),
        ]
        for label, content, filename, exp_status, exp_code, exp_message in cases:
            with self.subTest(label):
                works_before = Work.objects.count()
                media_before = self._media_count()
                rr = self._api_upload(self.client, content, filename=filename)
                self.assertEqual(rr.status_code, exp_status, rr.content[:300])
                body = rr.json()
                self.assertEqual(body["code"], exp_code)
                self.assertEqual(body["message"], exp_message)
                self.assertEqual(Work.objects.count(), works_before)
                self.assertEqual(self._media_count(), media_before)

        # Missing file: API 400 JSON, web 400 page with «Выберите файл».
        media_before = self._media_count()
        rr = self.client.post("/api/v1/works", {"kind": "referat", "discipline": "ОКПО"}, format="multipart")
        self.assertEqual((rr.status_code, rr.json()["code"], rr.json()["message"]), (400, "NO_FILE", "Выберите файл"))
        rr = self.client.post("/works/new/", {"kind": "referat", "discipline": "ОКПО"}, format="multipart")
        self.assertEqual(rr.status_code, 400)
        self.assertIn("Выберите файл", rr.content.decode("utf-8"))
        self.assertEqual(Work.objects.count(), 0)
        self.assertEqual(self._media_count(), media_before)

        # Web form rejection (student path) renders the error message as 4xx.
        rr = self._web_upload(self.client, SRC_TXT)
        self.assertEqual(rr.status_code, 415)
        self.assertIn("Допустимые форматы: DOCX, PDF", rr.content.decode("utf-8"))
        self.assertEqual(rr.context["error"], "Допустимые форматы: DOCX, PDF")
        self.assertEqual(Work.objects.count(), 0)
        self.assertEqual(self._media_count(), media_before)

        # Metadata validation errors.
        rr = self._api_upload(self.client, REF05_DOCX, kind="bogus")
        self.assertEqual((rr.status_code, rr.json()["code"]), (400, "INVALID_KIND"))
        rr = self._api_upload(self.client, REF05_DOCX, title="x" * 256)
        self.assertEqual((rr.status_code, rr.json()["code"]), (400, "TITLE_TOO_LONG"))
        rr = self._api_upload(self.client, REF05_DOCX, discipline="x" * 256)
        self.assertEqual((rr.status_code, rr.json()["code"]), (400, "DISCIPLINE_TOO_LONG"))
        self.assertEqual(Work.objects.count(), 0)

        # Oversize (10_485_761 bytes) -> 413, no Work/media.
        oversize = make_padded_docx(REF05_BYTES, 10_485_760 + 1)
        works_before, media_before = Work.objects.count(), self._media_count()
        rr = self._api_upload(self.client, oversize, filename="thesis_10_5mb.docx")
        self.assertEqual(rr.status_code, 413)
        body = rr.json()
        self.assertEqual((body["code"], body["message"]), ("FILE_TOO_LARGE", "Размер файла превышает 10 МБ"))
        self.assertEqual(Work.objects.count(), works_before)
        self.assertEqual(self._media_count(), media_before)

    def test_size_limit_boundary_is_inclusive(self):
        self._login("student_test02", "Test#2026")
        boundary = make_padded_docx(REF05_BYTES, 10_485_760)
        self.assertEqual(len(boundary), 10_485_760)
        rr = self._api_upload(self.client, boundary, filename="thesis_10mb.docx")
        self.assertEqual(rr.status_code, 201, rr.content[:400])
        body = rr.json()
        self.assertEqual(body["size"], 10_485_760)
        self.assertEqual(body["status"], "checked")
        work = Work.objects.get(pk=body["id"])
        self.assertEqual(work.size, 10_485_760)
        self.assertTrue((TEST_MEDIA_ROOT / work.file.name).is_file())

    # --- CSRF --------------------------------------------------------------
    def test_csrf_enforced_for_session_api_and_web(self):
        csrf_client = Client(enforce_csrf_checks=True)
        rr = csrf_client.get("/login/")
        self.assertEqual(rr.status_code, 200)
        token = csrf_client.cookies["csrftoken"].value
        rr = csrf_client.post(
            "/login/",
            {"username": "student_test01", "password": "Test#2026", "csrfmiddlewaretoken": token},
        )
        self.assertEqual(rr.status_code, 302)
        token = csrf_client.cookies["csrftoken"].value

        # Upload form still renders a CSRF token.
        rr = csrf_client.get("/works/new/")
        self.assertEqual(rr.status_code, 200)
        self.assertIn("csrfmiddlewaretoken", rr.content.decode("utf-8"))

        # API POST without token -> 403 (CSRF middleware), no Work created.
        works_before = Work.objects.count()
        rr = csrf_client.post(
            "/api/v1/works",
            {"file": SimpleUploadedFile("csrf.docx", REF05_BYTES), "kind": "referat", "discipline": "ОКПО"},
            format="multipart",
        )
        self.assertEqual(rr.status_code, 403)
        self.assertEqual(Work.objects.count(), works_before)

        # API POST with X-CSRFToken header -> 201.
        rr = csrf_client.post(
            "/api/v1/works",
            {"file": SimpleUploadedFile("csrf.docx", REF05_BYTES), "kind": "referat", "discipline": "ОКПО"},
            format="multipart",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(rr.status_code, 201, rr.content[:300])
        self.assertEqual(Work.objects.count(), works_before + 1)

        # Web upload: without token -> 403; with header token -> 302.
        rr = csrf_client.post(
            "/works/new/",
            {"file": SimpleUploadedFile("csrf_web.docx", REF05_BYTES), "kind": "referat", "discipline": "ОКПО"},
            format="multipart",
        )
        self.assertEqual(rr.status_code, 403)
        rr = csrf_client.post(
            "/works/new/",
            {"file": SimpleUploadedFile("csrf_web.docx", REF05_BYTES), "kind": "referat", "discipline": "ОКПО"},
            format="multipart",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(rr.status_code, 302)

    # --- check failure handling -------------------------------------------
    def test_check_failure_states_do_not_500(self):
        self._login("student_test02", "Test#2026")

        # NO_SOURCES: run_check persists failed/NO_SOURCES itself; upload is 201.
        Source.objects.filter(code="src_112").update(is_active=False)
        try:
            rr = self._api_upload(self.client, REF05_DOCX, title="Без источников")
            self.assertEqual(rr.status_code, 201)
            body = rr.json()
            self.assertEqual(body["status"], "failed")
            self.assertEqual(body["error_code"], "NO_SOURCES")
            self.assertTrue(body["error_message"])
            self.assertEqual(body["actions"], {"view_report": False, "download_pdf": False, "decide": False})
            work = Work.objects.get(pk=body["id"])
            self.assertEqual(work.error_code, "NO_SOURCES")
            self.assertFalse(Check.objects.filter(work=work).exists())
            self.assertTrue((TEST_MEDIA_ROOT / work.file.name).is_file())
            self.assertEqual(work.fragments.count(), 8)
            rr = self.client.get(f"/works/{work.id}/")
            self.assertEqual(rr.status_code, 200)
            html = rr.content.decode("utf-8")
            self.assertIn("Проверка не выполнена", html)
            self.assertIn("Ошибка проверки", html)
            self.assertEqual(self.client.get(f"/api/v1/works/{work.id}/fragments").status_code, 200)
        finally:
            Source.objects.filter(code="src_112").update(is_active=True)

        # TEXT_TOO_SHORT: extraction ok, run_check fails clearly.
        from docx import Document

        buf = io.BytesIO()
        doc = Document()
        doc.add_paragraph("Привет мир.")
        doc.save(buf)
        rr = self._api_upload(self.client, buf.getvalue(), filename="short.docx", title="Короткий")
        self.assertEqual(rr.status_code, 201)
        body = rr.json()
        self.assertEqual((body["status"], body["error_code"]), ("failed", "TEXT_TOO_SHORT"))
        self.assertIn("коротк", body["error_message"].lower())

        # Unexpected exception inside run_check -> logged + failed CHECK_FAILED.
        with mock.patch("matching.services.run_check", side_effect=RuntimeError("boom")):
            rr = self._api_upload(self.client, ORIGINAL_DOCX, title="Сбой")
        self.assertEqual(rr.status_code, 201)
        body = rr.json()
        self.assertEqual((body["status"], body["error_code"]), ("failed", "CHECK_FAILED"))
        self.assertTrue(body["error_message"])
        failed_work = Work.objects.get(pk=body["id"])
        self.assertTrue(failed_work.extracted_text)
        self.assertEqual(failed_work.fragments.count(), 5)

        # matching.services not importable -> failed CHECK_UNAVAILABLE, no 500.
        with mock.patch.dict(sys.modules, {"matching.services": None}):
            rr = self._api_upload(self.client, ORIGINAL_DOCX, title="Нет модуля")
        self.assertEqual(rr.status_code, 201)
        body = rr.json()
        self.assertEqual((body["status"], body["error_code"]), ("failed", "CHECK_UNAVAILABLE"))
        self.assertIn("недоступ", body["error_message"].lower())
