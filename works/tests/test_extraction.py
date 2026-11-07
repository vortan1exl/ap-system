"""Unit tests for :mod:`works.services.extraction` (no database needed).

Covers DOCX/PDF extraction order, offsets, page count policy, contract error
codes/messages and the inclusive 10 MiB size limit.
"""
from __future__ import annotations

import io
import shutil
import tempfile
import zipfile
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

from works.services.extraction import (
    MAX_FILE_SIZE,
    MSG_CORRUPT_DOCX,
    MSG_CORRUPT_PDF,
    MSG_INVALID_FORMAT,
    MSG_NO_TEXT,
    MSG_PDF_NO_TEXT,
    MSG_TOO_LARGE,
    MSG_UNREADABLE,
    ExtractError,
    extract_document,
    extract_docx,
    extract_pdf,
    validate_extension,
    validate_size,
)

BASE = Path(settings.BASE_DIR)
DEMO_INPUT = BASE / "docs" / "demo" / "input"


class ExtractionTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp(prefix="works_tests_extract_", dir=str(BASE / ".tmp")))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)
        super().tearDownClass()

    # --- demo files -------------------------------------------------------
    def test_ref05_docx_extracts_paragraphs_and_offsets(self):
        result = extract_docx(str(DEMO_INPUT / "ref_05.docx"))
        self.assertEqual(result.file_format, "docx")
        self.assertEqual(len(result.paragraphs), 8)
        self.assertIsNone(result.page_count)
        self.assertFalse(result.page_count_estimated)
        self.assertEqual(result.char_count, len(result.text))
        self.assertTrue(result.text.startswith("В небольшой школьной оранжерее"))
        for paragraph in result.paragraphs:
            self.assertEqual(result.text[paragraph.start : paragraph.end], paragraph.raw)
        self.assertEqual([p.ordinal for p in result.paragraphs], list(range(8)))
        from matching.tokens import normalize_text, tokenize

        self.assertEqual(len(tokenize(result.text)), 100)
        first_norm = normalize_text(result.paragraphs[0].raw)
        self.assertTrue(first_norm.startswith("в небольшой школьной оранжерее"))
        self.assertNotIn("  ", first_norm)

    def test_ref05_pdf_keeps_text_layer_and_page_count(self):
        result = extract_pdf(str(DEMO_INPUT / "ref_05.pdf"))
        self.assertEqual(result.file_format, "pdf")
        self.assertEqual(result.page_count, 1)
        self.assertFalse(result.page_count_estimated)
        self.assertEqual(len(result.paragraphs), 8)
        for paragraph in result.paragraphs:
            self.assertEqual(result.text[paragraph.start : paragraph.end], paragraph.raw)
        # Soft line breaks inside a PDF block are preserved for normalize_text.
        self.assertIn("\n", result.paragraphs[0].raw)

        from matching.tokens import normalize_text, tokenize

        self.assertEqual(len(tokenize(result.text)), 100)
        docx_result = extract_docx(str(DEMO_INPUT / "ref_05.docx"))
        self.assertEqual(
            [normalize_text(p.raw) for p in result.paragraphs],
            [normalize_text(p.raw) for p in docx_result.paragraphs],
        )

    def test_token_counts_ref17_original(self):
        from matching.tokens import tokenize

        self.assertEqual(len(tokenize(extract_docx(str(DEMO_INPUT / "ref_17.docx")).text)), 100)
        self.assertEqual(
            len(tokenize(extract_docx(str(DEMO_INPUT / "original_01.docx")).text)), 78
        )

    # --- DOCX structure ---------------------------------------------------
    def test_docx_tables_are_extracted_in_document_order(self):
        from docx import Document

        doc = Document()
        doc.add_paragraph("До таблицы.")
        table = doc.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "Ячейка A"
        table.cell(0, 1).text = "Ячейка B"
        doc.add_paragraph("После таблицы.")
        path = self.tmp / "table.docx"
        doc.save(str(path))

        result = extract_docx(str(path))
        self.assertEqual(
            [p.raw for p in result.paragraphs],
            ["До таблицы.", "Ячейка A", "Ячейка B", "После таблицы."],
        )

    def test_docx_footnotes_are_appended_when_present(self):
        source = (DEMO_INPUT / "ref_05.docx").read_bytes()
        footnotes_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:t>sep</w:t></w:r></w:p></w:footnote>'
            '<w:footnote w:id="2"><w:p><w:r><w:t>Текст сноски.</w:t></w:r></w:p></w:footnote>'
            "</w:footnotes>"
        ).encode("utf-8")
        path = self.tmp / "with_footnote.docx"
        with zipfile.ZipFile(io.BytesIO(source)) as zin, zipfile.ZipFile(
            path, "w", zipfile.ZIP_DEFLATED
        ) as zout:
            for info in zin.infolist():
                zout.writestr(info.filename, zin.read(info.filename))
            zout.writestr("word/footnotes.xml", footnotes_xml)

        result = extract_docx(str(path))
        self.assertEqual(len(result.paragraphs), 9)
        self.assertEqual(result.paragraphs[-1].raw, "Текст сноски.")
        self.assertEqual(
            result.text[result.paragraphs[-1].start : result.paragraphs[-1].end],
            "Текст сноски.",
        )

    # --- validation / errors ---------------------------------------------
    def test_extension_validation(self):
        self.assertEqual(validate_extension("Ref_05.DOCX"), "docx")
        self.assertEqual(validate_extension("report.pdf"), "pdf")
        for bad in ("src_112.txt", "work.odt", "noext", "archive.docx.zip"):
            with self.assertRaises(ExtractError) as ctx:
                validate_extension(bad)
            self.assertEqual(ctx.exception.code, "INVALID_FORMAT")
            self.assertEqual(ctx.exception.message, MSG_INVALID_FORMAT)
            self.assertEqual(ctx.exception.http_status, 415)

    def test_size_limit_is_inclusive(self):
        validate_size(MAX_FILE_SIZE)  # 10_485_760 is allowed
        self.assertEqual(MAX_FILE_SIZE, 10_485_760)
        with self.assertRaises(ExtractError) as ctx:
            validate_size(MAX_FILE_SIZE + 1)
        self.assertEqual(ctx.exception.code, "FILE_TOO_LARGE")
        self.assertEqual(ctx.exception.message, MSG_TOO_LARGE)
        self.assertEqual(ctx.exception.http_status, 413)

    def test_zero_byte_and_empty_documents(self):
        from docx import Document

        zero = self.tmp / "zero.docx"
        zero.write_bytes(b"")
        with self.assertRaises(ExtractError) as ctx:
            extract_docx(str(zero))
        self.assertEqual((ctx.exception.code, ctx.exception.message, ctx.exception.http_status), ("NO_TEXT", MSG_NO_TEXT, 422))

        empty = self.tmp / "empty.docx"
        Document().save(str(empty))
        with self.assertRaises(ExtractError) as ctx:
            extract_docx(str(empty))
        self.assertEqual((ctx.exception.code, ctx.exception.message), ("NO_TEXT", MSG_NO_TEXT))

    def test_corrupt_docx(self):
        broken = self.tmp / "broken.docx"
        broken.write_bytes((DEMO_INPUT / "ref_05.docx").read_bytes()[:200])
        with self.assertRaises(ExtractError) as ctx:
            extract_docx(str(broken))
        self.assertEqual(ctx.exception.code, "CORRUPT_DOCX")
        self.assertEqual(ctx.exception.message, MSG_UNREADABLE)
        self.assertEqual(ctx.exception.http_status, 422)

        fake = self.tmp / "fake.docx"
        fake.write_bytes(b"plain text, not a docx archive")
        with self.assertRaises(ExtractError) as ctx:
            extract_docx(str(fake))
        self.assertEqual((ctx.exception.code, ctx.exception.message), ("CORRUPT_DOCX", MSG_CORRUPT_DOCX))

    def test_corrupt_and_scanned_pdf(self):
        import pymupdf

        jpeg = self.tmp / "jpeg_as.pdf"
        jpeg.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 100)
        with self.assertRaises(ExtractError) as ctx:
            extract_pdf(str(jpeg))
        self.assertEqual(
            (ctx.exception.code, ctx.exception.message, ctx.exception.http_status),
            ("CORRUPT_PDF", MSG_CORRUPT_PDF, 422),
        )

        scan = self.tmp / "scan_no_text.pdf"
        doc = pymupdf.open()
        page = doc.new_page()
        page.draw_rect(pymupdf.Rect(50, 50, 300, 300), color=(0, 0, 0), fill=(0.8, 0.8, 0.8))
        doc.save(str(scan))
        doc.close()
        with self.assertRaises(ExtractError) as ctx:
            extract_pdf(str(scan))
        self.assertEqual(
            (ctx.exception.code, ctx.exception.message),
            ("PDF_NO_TEXT", MSG_PDF_NO_TEXT),
        )

    def test_extract_document_dispatch(self):
        result = extract_document(str(DEMO_INPUT / "ref_05.pdf"))
        self.assertEqual(result.file_format, "pdf")
        result = extract_document(str(DEMO_INPUT / "original_01.docx"), "docx")
        self.assertEqual(result.file_format, "docx")
        with self.assertRaises(ExtractError) as ctx:
            extract_document(str(DEMO_INPUT / "ref_05.docx"), "txt")
        self.assertEqual(ctx.exception.code, "INVALID_FORMAT")
