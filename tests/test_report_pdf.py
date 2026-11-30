"""Report screen / JSON / PDF content and consistency for demo and arbitrary works."""
from __future__ import annotations

import re

import pytest

from tests.helpers import (
    QUOTE_7,
    SEARCH_AREA,
    SOURCE_TITLE,
    make_docx_bytes,
    page_html,
    pdf_text,
    percent_pattern,
    report_of,
    squash,
    upload_ok,
)
from tests.test_uploads_demo import load_matching

REF_QUOTES = [
    "Датчики измеряют влажность почвы каждые десять минут",
    "Контроллер сохраняет результаты измерений во внутренней памяти устройства",
    "Насос отключается при достижении заданного уровня влажности",
]
PARAPHRASE_WORK_QUOTE = (
    "Вечером сотрудник станции сопоставляет показания приборов за прошедшие сутки и "
    "фиксирует резкие изменения температуры в дневнике наблюдений. После проверки он "
    "отправляет сводку дежурному инженеру для дальнейшего анализа состояния теплицы"
)
PARAPHRASE_SOURCE_QUOTE = (
    "Вечером оператор станции сравнивает показания приборов за прошедшие сутки и "
    "отмечает резкие изменения температуры в журнале наблюдений. После проверки он "
    "передаёт сводку дежурному инженеру для дальнейшего анализа состояния теплицы"
)


def _get_report(client, work_id: str) -> tuple[dict, object]:
    response = client.get(f"/api/v1/works/{work_id}/report")
    assert response.status_code == 200, (
        f"GET report for {work_id} -> {response.status_code}: {page_html(response)[:300]!r}"
    )
    data = response.json()
    return report_of(data), data


def _check_report_contract(report: dict, work_id: str, work_title: str):
    """Fields required by docs/MINI_CONTRACT.md for the report object."""
    assert report["work_id"] == work_id
    assert report["title"] == work_title
    assert report["student_name"] == "Тестов Иван", f"student_name={report['student_name']!r}"
    assert report["group_code"] == "6233"
    assert isinstance(report["checked_at"], str) and report["checked_at"].strip(), "checked_at missing"
    # Samara local time: DD.MM.YYYY HH:MM (date at least).
    assert re.search(r"\d{2}\.\d{2}\.\d{4}", report["checked_at"]), (
        f"checked_at should be formatted for Samara, got {report['checked_at']!r}"
    )
    assert report["search_area"] == SEARCH_AREA == "Локальная база источников"
    assert isinstance(report["uniqueness"], (int, float))
    assert isinstance(report["borrowed"], (int, float))
    assert isinstance(report["uniqueness_bp"], int)
    assert isinstance(report["borrowed_bp"], int)
    assert report["uniqueness_bp"] + report["borrowed_bp"] == 10000
    assert report["uniqueness"] == pytest.approx(report["uniqueness_bp"] / 100.0)
    assert report["borrowed"] == pytest.approx(report["borrowed_bp"] / 100.0)
    assert report["algorithm_version"] == "proto-1"
    assert isinstance(report["source_snapshot"], list) and report["source_snapshot"]

    # Sources: code/title/url/share; share sum + uniqueness == 10000.
    assert isinstance(report["sources"], list)
    for source in report["sources"]:
        for key in ("code", "title", "url", "share_bp", "share_percent"):
            assert key in source, f"source entry missing {key!r}: {source!r}"
        assert isinstance(source["share_bp"], int) and source["share_bp"] >= 0
        assert source["share_percent"] == pytest.approx(source["share_bp"] / 100.0)
        if source["code"] == "src_112":
            assert source["title"] == SOURCE_TITLE
            assert source["url"] == "local://src_112"
    assert sum(s["share_bp"] for s in report["sources"]) + report["uniqueness_bp"] == 10000, (
        f"shares {[s['share_bp'] for s in report['sources']]} + uniqueness {report['uniqueness_bp']} != 10000"
    )
    assert sum(s["share_bp"] for s in report["sources"]) == report["borrowed_bp"]

    # Matches: required keys, spans, quotes, kind.
    assert isinstance(report["matches"], list)
    by_id = {}
    for match in report["matches"]:
        for key in (
            "id",
            "kind",
            "source_code",
            "work_span",
            "source_span",
            "work_quote",
            "source_quote",
            "included",
        ):
            assert key in match, f"report match missing {key!r}: {match!r}"
        assert match["kind"] in ("exact", "paraphrase")
        assert isinstance(match["work_span"], list) and len(match["work_span"]) == 2
        assert isinstance(match["source_span"], list) and len(match["source_span"]) == 2
        assert 0 <= match["work_span"][0] < match["work_span"][1]
        assert 0 <= match["source_span"][0] < match["source_span"][1]
        assert isinstance(match["work_quote"], str) and match["work_quote"].strip()
        assert isinstance(match["source_quote"], str) and match["source_quote"].strip()
        by_id[match["id"]] = match

    # Per-source share is stored on the included matches of that source
    # (the matching service stores it on the first included match; the sum
    # over a source's included matches must equal the source's share_bp).
    for source in report["sources"]:
        match_share_sum = sum(
            int(m.get("source_share_bp", 0) or 0)
            for m in report["matches"]
            if m["included"] and m["source_code"] == source["code"]
        )
        assert match_share_sum == source["share_bp"], (
            f"sum of match source_share_bp for {source['code']} is {match_share_sum}, "
            f"source share_bp is {source['share_bp']}"
        )

    # Included/excluded lists agree with the matches list.
    included = report.get("included_matches")
    if included is not None:
        assert [m["id"] for m in included] == [m["id"] for m in report["matches"] if m["included"]]
        assert len(included) == sum(1 for m in report["matches"] if m["included"])
    return by_id


def test_ref_05_report_json_fields(demo_works, student1):
    ref = demo_works["ref_05.docx"]
    work_id = str(ref["id"])
    report, _raw = _get_report(student1, work_id)

    assert report["uniqueness_bp"] == 7800
    assert report["borrowed_bp"] == 2200
    assert report["uniqueness"] == pytest.approx(78.0)
    assert report["borrowed"] == pytest.approx(22.0)
    assert report["tokens_n"] == 100
    assert report["covered_c"] == 22

    by_id = _check_report_contract(report, work_id, "ref_05")

    # One source src_112 with 22% share and three exact matches.
    assert [s["code"] for s in report["sources"]] == ["src_112"]
    source = report["sources"][0]
    assert source["share_bp"] == 2200 and source["share_percent"] == pytest.approx(22.0)

    matches = report["matches"]
    assert len(matches) == 3, f"expected 3 matches, got {[(m['kind'], m['work_span']) for m in matches]}"
    assert all(m["included"] for m in matches)
    assert [m["kind"] for m in matches] == ["exact", "exact", "exact"]
    assert [m["work_span"] for m in matches] == [[20, 27], [43, 51], [68, 75]]
    assert [m["source_span"] for m in matches] == [[0, 7], [7, 15], [15, 22]]
    assert all(m["source_code"] == "src_112" for m in matches)
    assert [m["work_quote"].strip() for m in matches] == REF_QUOTES
    assert [m["source_quote"].strip() for m in matches] == REF_QUOTES
    for match in matches:
        assert match["kind_display"] == "Прямое совпадение"
    # Per contract the source share is stored on the included matches of that
    # source (matching stores the full share on the first included match, 0 on
    # the following ones) so the included match shares sum to 2200.
    assert sum(m["source_share_bp"] for m in matches) == 2200, (
        f"included match source_share_bp should sum to 2200, got {[m['source_share_bp'] for m in matches]}"
    )
    assert all(m["source_share_bp"] >= 0 for m in matches)

    # Highlight segments cover the full original text exactly.
    work, _check, _matches = load_matching(work_id)
    segments = report["highlight_segments"]
    assert isinstance(segments, list) and segments
    assert "".join(seg["text"] for seg in segments) == work.extracted_text, (
        "highlight_segments must cover the full original work text without gaps/duplication"
    )
    highlighted = [seg for seg in segments if seg.get("kind") in ("exact", "paraphrase")]
    assert len(highlighted) == 3
    assert [squash(seg["text"]).strip() for seg in highlighted] == REF_QUOTES
    assert all(seg.get("match_id") in by_id for seg in highlighted), "highlight match_id not in matches"
    assert all(seg.get("source_code") == "src_112" for seg in highlighted)


def test_ref_17_report_json_paraphrase(demo_works, student1):
    work_id = str(demo_works["ref_17.docx"]["id"])
    report, _raw = _get_report(student1, work_id)

    assert report["uniqueness_bp"] == 7100
    assert report["borrowed_bp"] == 2900
    assert report["tokens_n"] == 100 and report["covered_c"] == 29
    _check_report_contract(report, work_id, "ref_17")

    assert len(report["sources"]) == 1
    assert report["sources"][0]["code"] == "src_112"
    assert report["sources"][0]["share_bp"] == 2900

    included = [m for m in report["matches"] if m["included"]]
    assert len(included) == 1, f"expected one included paraphrase, got {included!r}"
    match = included[0]
    assert match["kind"] == "paraphrase"
    assert match["kind_display"] == "Предполагаемое перефразирование"
    assert match["work_span"] == [71, 100]
    assert match["source_span"] == [22, 51]
    assert match["source_code"] == "src_112"
    assert match["source_share_bp"] == 2900
    assert squash(match["work_quote"]).rstrip(".") == squash(PARAPHRASE_WORK_QUOTE).rstrip(".")
    assert squash(match["source_quote"]).rstrip(".") == squash(PARAPHRASE_SOURCE_QUOTE).rstrip(".")

    # All non-included rows (absorbed exact windows) must be marked included=False.
    assert all(m["included"] is False for m in report["matches"] if m["id"] != match["id"])

    # Highlight segments: one paraphrase segment for the whole paragraph + plain text.
    segments = report["highlight_segments"]
    work, _check, _matches = load_matching(work_id)
    assert "".join(seg["text"] for seg in segments) == work.extracted_text
    highlighted = [seg for seg in segments if seg.get("kind") in ("exact", "paraphrase")]
    assert len(highlighted) == 1
    seg = highlighted[0]
    assert seg["kind"] == "paraphrase"
    assert seg["match_id"] == match["id"]
    assert seg["source_code"] == "src_112"
    assert squash(seg["text"]).rstrip(".") == squash(PARAPHRASE_WORK_QUOTE).rstrip(".")


def test_report_screen_html_for_student_and_teacher(demo_works, student1, teacher1):
    ref = demo_works["ref_05.docx"]
    work_id = str(ref["id"])

    # --- Student view: report content, read-only (no decision form). -------
    response = student1.get(f"/works/{work_id}/report/")
    assert response.status_code == 200
    html = page_html(response)

    assert "Тестов Иван" in html, "student name missing on report screen"
    assert "Тестов" in html and "Иван" in html
    assert "6233" in html, "group code missing on report screen"
    assert "ref_05" in html
    assert re.search(r"\d{2}\.\d{2}\.\d{4}", html), "date (DD.MM.YYYY) missing on report screen"
    assert percent_pattern(78).search(html), "uniqueness 78% missing on report screen"
    assert percent_pattern(22).search(html), "borrowed 22% missing on report screen"
    assert SEARCH_AREA in html, "search_area missing on report screen"
    assert SOURCE_TITLE in html, "source title missing on report screen"
    assert "src_112" in html
    assert 'href="/sources/src_112/"' in html, "gated source link missing on report screen"
    assert f'href="/works/{work_id}/report.pdf"' in html, "PDF link missing on report screen"
    for quote in REF_QUOTES:
        assert squash(quote) in squash(html), f"quote missing on report screen: {quote!r}"
    assert "Прямое совпадение" in html
    assert "Совпадение №1" in html and "Совпадение №3" in html
    assert "Локальная база источников" in html

    # Read-only: student gets no decision form and no false claim that a
    # decision has already been saved (the work is still undecided).
    assert 'name="decision"' not in html, "student report screen must not contain the decision form"
    assert 'name="comment"' not in html, "student report screen must not contain the comment field"
    assert f'action="/works/{work_id}/decision/"' not in html
    assert "Решение ещё не принято" in html, "undecided student report should say no decision yet"
    assert "Решение сохранено преподавателем" not in html, (
        "undecided work must not claim 'Решение сохранено преподавателем' on the student report page"
    )

    # --- Teacher view: same data + decision form. --------------------------
    response = teacher1.get(f"/works/{work_id}/report/")
    assert response.status_code == 200
    html = page_html(response)
    assert "Тестов Иван" in html and "6233" in html
    assert percent_pattern(78).search(html) and percent_pattern(22).search(html)
    assert SOURCE_TITLE in html
    assert 'name="decision"' in html, "teacher report screen must contain the decision form"
    assert 'name="comment"' in html
    assert f'action="/works/{work_id}/decision/"' in html
    assert 'value="admitted"' in html and 'value="revision_required"' in html
    assert "Сохранить решение" in html
    assert "Допущена к защите" in html and "На доработку" in html
    for quote in REF_QUOTES:
        assert squash(quote) in squash(html)


def test_report_screen_html_for_ref_17_paraphrase(demo_works, student1):
    work_id = str(demo_works["ref_17.docx"]["id"])
    response = student1.get(f"/works/{work_id}/report/")
    assert response.status_code == 200
    html = page_html(response)
    assert percent_pattern(71).search(html), "uniqueness 71% missing for ref_17 report screen"
    assert percent_pattern(29).search(html), "borrowed 29% missing for ref_17 report screen"
    assert "Предполагаемое перефразирование" in html
    assert squash(PARAPHRASE_WORK_QUOTE) in squash(html), "ref_17 work quote missing on screen"
    assert squash(PARAPHRASE_SOURCE_QUOTE) in squash(html), "ref_17 source quote missing on screen"
    assert SOURCE_TITLE in html and SEARCH_AREA in html
    assert 'name="decision"' not in html


def test_report_for_arbitrary_doc_with_non_round_percentage(student1):
    """7 borrowed words out of 17 tokens -> 4118 bp borrowed / 5882 bp unique."""
    content = make_docx_bytes(
        [
            "Команда инженеров тщательно проверила прототип нового устройства перед началом испытаний.",
            QUOTE_7,
        ]
    )
    work_json, _ = upload_ok(
        student1,
        "report_arbitrary_17.docx",
        content,
        title="Произвольный отчёт: 7 слов из 17",
    )
    work_id = str(work_json["id"])
    assert work_json["status"] == "checked"

    report, _raw = _get_report(student1, work_id)
    # 10000 * 7 / 17 = 4117.647... -> 4118 half-up; uniqueness 10000 - 4118 = 5882.
    assert report["tokens_n"] == 17 and report["covered_c"] == 7
    assert report["borrowed_bp"] == 4118, f"borrowed_bp={report['borrowed_bp']}, expected 4118"
    assert report["uniqueness_bp"] == 5882, f"uniqueness_bp={report['uniqueness_bp']}, expected 5882"
    assert report["uniqueness"] == pytest.approx(58.82)
    assert report["borrowed"] == pytest.approx(41.18)
    by_id = _check_report_contract(report, work_id, "Произвольный отчёт: 7 слов из 17")

    assert len(report["sources"]) == 1
    assert report["sources"][0]["code"] == "src_112"
    assert report["sources"][0]["share_bp"] == 4118
    assert report["sources"][0]["share_percent"] == pytest.approx(41.18)

    included = [m for m in report["matches"] if m["included"]]
    assert len(included) == 1
    assert included[0]["kind"] == "exact"
    assert included[0]["work_span"] == [10, 17]
    assert included[0]["source_span"] == [0, 7]
    assert included[0]["work_quote"].strip() == QUOTE_7.rstrip(".")
    assert included[0]["source_share_bp"] == 4118

    # Screen and PDF carry the computed percentages, not demo values.
    html = page_html(student1.get(f"/works/{work_id}/report/"))
    assert percent_pattern(58.82).search(html), "58.82% missing on arbitrary report screen"
    assert percent_pattern(41.18).search(html), "41.18% missing on arbitrary report screen"
    assert "Произвольный отчёт: 7 слов из 17" in html
    assert not percent_pattern(78).search(html), "demo 78% must not leak into an arbitrary report"
    assert not percent_pattern(22).search(html), "demo 22% must not leak into an arbitrary report"

    pdf = student1.get(f"/works/{work_id}/report.pdf")
    assert pdf.status_code == 200
    text = pdf_text(pdf.content)
    assert "58.82%" in squash(text), f"PDF missing computed uniqueness 58.82%: {squash(text)[:400]!r}"
    assert "41.18%" in squash(text), "PDF missing computed borrowed 41.18%"
    assert percent_pattern(78).search(text) is None, "demo 78% must not appear in arbitrary PDF"


def _assert_pdf_headers(response, work_id: str):
    assert response.status_code == 200, f"PDF download -> {response.status_code}"
    content_type = response["Content-Type"]
    assert content_type.lower().startswith("application/pdf"), f"PDF Content-Type: {content_type!r}"
    disposition = response["Content-Disposition"]
    assert "attachment" in disposition.lower(), f"PDF must be an attachment: {disposition!r}"
    expected_name = f"report_{work_id}.pdf"
    assert expected_name in disposition, f"PDF filename should be {expected_name!r}: {disposition!r}"
    body = response.content
    assert body[:5] == b"%PDF-", f"response body is not a PDF: starts {body[:20]!r}"
    return body


def test_ref_05_pdf_download_headers_and_text_content(demo_works, student1, teacher1):
    ref = demo_works["ref_05.docx"]
    work_id = str(ref["id"])

    # Web download.
    response = student1.get(f"/works/{work_id}/report.pdf")
    body = _assert_pdf_headers(response, work_id)
    text = squash(pdf_text(body))
    assert "Тестов" in text, "PDF must contain the student name"
    assert "Иван" in text
    assert "6233" in text, "PDF must contain the group code"
    assert "ref_05" in text, "PDF must contain the work title"
    assert re.search(r"\d{2}\.\d{2}\.\d{4}", text), "PDF must contain the check date"
    assert "78%" in text, f"PDF must contain uniqueness 78%: {text[:600]!r}"
    assert "22%" in text, "PDF must contain borrowed 22%"
    assert "Локальная база источников" in text, "PDF must contain the search area"
    assert SOURCE_TITLE in text, "PDF must contain the source title"
    assert "src_112" in text, "PDF must contain the source code"
    assert "Прямое совпадение" in text, "PDF must contain the match kind label"
    for quote in REF_QUOTES:
        assert quote in text, f"PDF must contain the quote {quote!r}"
    assert "Датчики измеряют влажность почвы каждые десять минут" in text
    # Sanity: no demo percentage leakage from other cases.
    assert "71%" not in text, "ref_05 PDF must not contain the ref_17 71% value"

    # API download returns the same document/headers.
    api_response = teacher1.get(f"/api/v1/works/{work_id}/report.pdf")
    api_body = _assert_pdf_headers(api_response, work_id)
    api_text = squash(pdf_text(api_body))
    assert "Тестов" in api_text and "78%" in api_text and "22%" in api_text
    assert SOURCE_TITLE in api_text
    assert api_text == text, "API PDF and web PDF should have the same extracted text"


def test_ref_17_pdf_contains_paraphrase_and_quotes(demo_works, student1):
    work_id = str(demo_works["ref_17.docx"]["id"])
    response = student1.get(f"/works/{work_id}/report.pdf")
    body = _assert_pdf_headers(response, work_id)
    text = squash(pdf_text(body))
    assert "Тестов" in text and "6233" in text
    assert "ref_17" in text or "ref_17.docx" in text
    assert "71%" in text, f"PDF must contain 71% uniqueness: {text[:600]!r}"
    assert "29%" in text, "PDF must contain 29% borrowed"
    assert "Предполагаемое перефразирование" in text, "PDF must contain the paraphrase kind label"
    assert "src_112" in text and SOURCE_TITLE in text
    assert squash(PARAPHRASE_WORK_QUOTE) in text, (
        f"PDF must quote the ref_17 paragraph: {text[:900]!r}"
    )
    assert squash(PARAPHRASE_SOURCE_QUOTE) in text, "PDF must quote the src_112 paragraph"
    assert "Локальная база источников" in text
