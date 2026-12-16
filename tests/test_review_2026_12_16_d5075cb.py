"""Regression tests for R01-R05 on commit d5075cb (2026-12-16).

Verifies structural fixes (zero hardcoding):
- R01 [P0]: HWPX/PDF outer layout container table unwrapping preserves articles & nested tables
- R02 [P0]: Catalog/classification number prefix stripping merges editions cleanly
- R03 [P0]: Agenda header & unbalanced bracket rejection protects doc_type disambiguation
- R04 [P0]: Closing-delimiter & FIE citation fragments are not split as standalone articles
- R05 [P2]: Date-only, approval-stamped, and CMS-code broken titles recover cleanly
"""

from __future__ import annotations

import re
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from src.db_builder import (
    RE_EDITION_CATALOG_PREFIX,
    _clean_reg_title_candidate,
    _extract_preamble_reg_title,
    _has_unbalanced_brackets,
    _normalize_edition_doc_type,
    _strip_matching_outer_brackets,
    normalize_doc_type,
    recover_doc_title,
)
from src.parser import (
    _bbox_contains,
    _detect_chunk_header,
    _is_hwpx_layout_container_table,
    _is_pdf_layout_container_table,
    _walk_hwpx_paragraph,
)
from src.rules_service import DEFAULT_DB_PATH, svc_get_exact_article


def _db_path() -> Path:
    return Path(DEFAULT_DB_PATH)


def _has_db() -> bool:
    return _db_path().exists()


# ---------------------------------------------------------------------------
# R01 [P0]: Outer layout/container table unwrapping (HWPX & PDF)
# ---------------------------------------------------------------------------


def test_r01_hwpx_layout_container_table_unwraps_body_and_preserves_nested_table() -> None:
    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    body_text = (
        "제1조(목적) 이 규약은 체육 진흥과 회원단체의 건전한 육성을 목적으로 한다. " + ("가나다라마바사아자차 " * 25) + "\n"
        "제2조(명칭) 본 회는 시험체육회라 칭한다. " + ("가나다라마바사아자차 " * 20) + "\n"
        "제3조(사업) 본 회는 다음 각 호의 사업을 수행한다."
    )
    xml_str = f"""
    <hp:p xmlns:hp="{hp}">
      <hp:run>
        <hp:tbl>
          <hp:tr>
            <hp:tc><hp:subList><hp:p><hp:run><hp:t>시험체육회 규약</hp:t></hp:run></hp:p></hp:subList></hp:tc>
          </hp:tr>
          <hp:tr>
            <hp:tc><hp:subList><hp:p><hp:run><hp:t>전부개정</hp:t></hp:run></hp:p></hp:subList></hp:tc>
            <hp:tc><hp:subList><hp:p><hp:run><hp:t>2024년 02월 06일</hp:t></hp:run></hp:p></hp:subList></hp:tc>
          </hp:tr>
          <hp:tr>
            <hp:tc>
              <hp:subList>
                <hp:p><hp:run><hp:t>{body_text}</hp:t></hp:run></hp:p>
                <hp:p>
                  <hp:run>
                    <hp:tbl>
                      <hp:tr>
                        <hp:tc><hp:subList><hp:p><hp:run><hp:t>구분</hp:t></hp:run></hp:p></hp:subList></hp:tc>
                        <hp:tc><hp:subList><hp:p><hp:run><hp:t>기준</hp:t></hp:run></hp:p></hp:subList></hp:tc>
                      </hp:tr>
                      <hp:tr>
                        <hp:tc><hp:subList><hp:p><hp:run><hp:t>정회원</hp:t></hp:run></hp:p></hp:subList></hp:tc>
                        <hp:tc><hp:subList><hp:p><hp:run><hp:t>10명 이상</hp:t></hp:run></hp:p></hp:subList></hp:tc>
                      </hp:tr>
                    </hp:tbl>
                  </hp:run>
                </hp:p>
              </hp:subList>
            </hp:tc>
          </hp:tr>
        </hp:tbl>
      </hp:run>
    </hp:p>
    """
    p_elem = ET.fromstring(xml_str)
    outer_tbl = p_elem.find(f".//{{{hp}}}tbl")
    assert outer_tbl is not None
    assert _is_hwpx_layout_container_table(outer_tbl)

    blocks: list[tuple[str, bool]] = []
    _walk_hwpx_paragraph(p_elem, blocks)

    plain_texts = [t for t, is_tbl in blocks if not is_tbl]
    table_texts = [t for t, is_tbl in blocks if is_tbl]
    assert any("전부개정 2024년 02월 06일" in t for t in plain_texts)
    assert any("제1조(목적)" in t and "제2조(명칭)" in t for t in plain_texts)
    assert len(table_texts) == 1
    assert "| 구분 | 기준 |" in table_texts[0]


def test_r01_hwpx_balanced_data_table_is_not_container() -> None:
    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    xml_str = f"""
    <hp:tbl xmlns:hp="{hp}">
      <hp:tr>
        <hp:tc><hp:subList><hp:p><hp:run><hp:t>항목</hp:t></hp:run></hp:p></hp:subList></hp:tc>
        <hp:tc><hp:subList><hp:p><hp:run><hp:t>금액</hp:t></hp:run></hp:p></hp:subList></hp:tc>
      </hp:tr>
      <hp:tr>
        <hp:tc><hp:subList><hp:p><hp:run><hp:t>여비</hp:t></hp:run></hp:p></hp:subList></hp:tc>
        <hp:tc><hp:subList><hp:p><hp:run><hp:t>50,000원</hp:t></hp:run></hp:p></hp:subList></hp:tc>
      </hp:tr>
    </hp:tbl>
    """
    tbl = ET.fromstring(xml_str)
    assert not _is_hwpx_layout_container_table(tbl)


def test_r01_pdf_layout_container_detection() -> None:
    outer = (10.0, 10.0, 580.0, 820.0)
    inner = (60.0, 200.0, 520.0, 400.0)
    assert _bbox_contains(outer, inner)
    assert not _bbox_contains(inner, outer)
    assert not _bbox_contains(inner, inner)

    # Outer frame enclosing another table
    assert _is_pdf_layout_container_table(outer, [["a", "b"], ["c", "d"]], [outer, inner])
    # Single-column page border
    assert _is_pdf_layout_container_table(outer, [["제1조(목적) ..."], ["제2조(명칭) ..."]], [outer])
    # Mixed-column table whose single cell holds the full regulation body
    body = "제1조(목적) " + ("본문 내용 " * 80) + "\n제2조(명칭) 본 회는 시험회라 한다."
    assert _is_pdf_layout_container_table(outer, [["개정일", "2026-01-01"], [body, ""]], [outer])
    # Regular multi-column data table must NOT be flagged
    assert not _is_pdf_layout_container_table(inner, [["구분", "점수"], ["A등급", "90점 이상"]], [inner])


@pytest.mark.skipif(not _has_db(), reason="DB not present")
def test_r01_db_container_table_regulations_recovered() -> None:
    conn = sqlite3.connect(_db_path())
    try:
        checks = [
            ("부산광역시유도회", "규약", 50, "20240206"),
            ("서울특별시검도회", "심사규정", 35, None),
            ("서울특별시검도회", "규약", 50, None),
        ]
        for org, doc, min_arts, exp_date in checks:
            row = conn.execute(
                """
                SELECT effective_date, article_count
                FROM regulations
                WHERE org_name = ? AND doc_type = ? AND is_latest = 1
                """,
                [org, doc],
            ).fetchone()
            assert row is not None, f"missing latest {org}/{doc}"
            eff, art_cnt = row
            assert art_cnt >= min_arts, f"{org}/{doc} article_count={art_cnt} < {min_arts}"
            if exp_date is not None:
                assert eff == exp_date, f"{org}/{doc} effective_date={eff} != {exp_date}"
    finally:
        conn.close()

    for org, doc in [("부산광역시유도회", "규약"), ("서울특별시검도회", "심사규정"), ("서울특별시검도회", "규약")]:
        res = svc_get_exact_article(org_name=org, doc_type=doc, article_num="제1조")
        assert not res.is_error, f"{org}/{doc} 제1조 lookup failed: {res.text[:200]}"
        assert "제1조" in res.text


# ---------------------------------------------------------------------------
# R02 [P0]: Catalog/classification number prefix stripping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_doc", "expected_doc"),
    [
        ("111.기금관리규정", "기금관리규정"),
        ("11031.갑질행위신고및피해자지원지침", "갑질행위신고및피해자지원지침"),
        ("160-생활체육위원회규정", "생활체육위원회규정"),
        ("111_마케팅규정", "마케팅규정"),
        ("2-1.인사규정", "인사규정"),
        ("12.제2차_운영규정", "운영규정"),
        ("101.CompetitionRules", "CompetitionRules"),
        # Negative guards: years, historical dates, and short codes must stay intact
        ("2024-운영규정", "2024-운영규정"),
        ("1999.정관", "1999.정관"),
        ("3.1절기념행사규정", "3.1절기념행사규정"),
        ("3-D경기규정", "3-D경기규정"),
    ],
)
def test_r02_catalog_prefix_stripping(raw_doc: str, expected_doc: str) -> None:
    final_doc, _ = _normalize_edition_doc_type(raw_doc, "20250101")
    assert final_doc == expected_doc


@pytest.mark.skipif(not _has_db(), reason="DB not present")
def test_r02_db_biathlon_fund_single_latest_and_no_catalog_prefix_latest() -> None:
    conn = sqlite3.connect(_db_path())
    try:
        rows = conn.execute(
            """
            SELECT doc_type, effective_date, is_latest
            FROM regulations
            WHERE org_name = '대한바이애슬론연맹'
              AND doc_type LIKE '%기금관리규정%'
              AND is_latest = 1
            """
        ).fetchall()
        assert len(rows) == 1, f"expected 1 latest 기금관리규정, got {rows}"
        assert rows[0][0] == "기금관리규정"

        latest_docs = conn.execute(
            "SELECT org_name, doc_type FROM regulations WHERE is_latest = 1"
        ).fetchall()
        bad = [(o, d) for o, d in latest_docs if RE_EDITION_CATALOG_PREFIX.match(d)]
        assert not bad, f"catalog-prefixed latest doc_types remain: {bad[:10]}"
    finally:
        conn.close()


@pytest.mark.skipif(not _has_db(), reason="DB not present")
def test_r02_service_catalog_prefix_query_fallback() -> None:
    res = svc_get_exact_article(
        org_name="대한바이애슬론연맹",
        doc_type="111.기금관리규정",
        article_num="제1조",
    )
    assert not res.is_error, f"catalog-prefixed query failed: {res.text[:200]}"
    assert "기금관리규정" in res.text
    assert "제1조" in res.text


# ---------------------------------------------------------------------------
# R03 [P0]: Agenda header & unbalanced bracket protection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "[심의사항] 2-2. 경기인등록규정 개정 안스포츠공정위원회 규정",
        "(보고사항) 1. 인사규정 개정안",
        "【의결사항 3】 정관 개정",
        "심의안건 2. 회계규정",
        "안건 1. 선수위원회규정",
        "심의사항]22.경기인등록규정",
        "경기인등록규정(개정안",
    ],
)
def test_r03_agenda_and_unbalanced_title_candidates_rejected(line: str) -> None:
    assert _clean_reg_title_candidate(line, "대한바이애슬론연맹") == ""
    assert _extract_preamble_reg_title(line + "\n제정 2020.01.01", "대한바이애슬론연맹") == ""


def test_r03_bracket_helpers() -> None:
    assert _has_unbalanced_brackets("심의사항]22.경기인등록규정")
    assert _has_unbalanced_brackets("규정(미닫힘")
    assert not _has_unbalanced_brackets("규정(개정)")
    assert _strip_matching_outer_brackets("『정관』") == "정관"
    assert _strip_matching_outer_brackets("「인사규정」") == "인사규정"
    assert _strip_matching_outer_brackets("[A] [B]") == "[A] [B]"


@pytest.mark.skipif(not _has_db(), reason="DB not present")
def test_r03_db_no_agenda_polluted_or_unbalanced_doc_types() -> None:
    conn = sqlite3.connect(_db_path())
    try:
        rows = conn.execute(
            """
            SELECT doc_type, effective_date, is_latest
            FROM regulations
            WHERE org_name = '대한바이애슬론연맹'
              AND (doc_type LIKE '%심의사항%' OR doc_type = '스포츠공정위원회규정')
            ORDER BY effective_date
            """
        ).fetchall()
        assert all("심의사항" not in r[0] for r in rows), f"agenda doc_type remains: {rows}"
        latest_fair = [r for r in rows if r[0] == "스포츠공정위원회규정" and r[2] == 1]
        assert len(latest_fair) == 1

        all_docs = conn.execute("SELECT org_name, doc_type FROM regulations WHERE is_latest = 1").fetchall()
        unbalanced = [(o, d) for o, d in all_docs if _has_unbalanced_brackets(d)]
        assert not unbalanced, f"unbalanced bracket doc_types: {unbalanced[:10]}"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# R04 [P0]: Closing-delimiter & FIE citation fragment guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "제34조」에 따라 위원회를 구성한다.",
        "제31조의2)",
        "제5조] 참조",
        "제7조(목적)」에 따른 사항",
        "제12조』의 규정에 의하여",
        "제9조; 제10조에 준용한다.",
        "t.170.",
        "t.58).",
        "t.84, t.85 and t.101ss).",
        "t.158-162, t.165, t.170, for the offences of the 1st group.",
        "t.74 apply.",
        "t.70) and ready to fence, must be present at the time",
        "t.106.3.a/4.f",
        "t.170), for the offences of the 2nd group.",
        "Article 12) shall apply.",
        "Rule 5) of the regulations.",
    ],
)
def test_r04_citation_fragments_not_detected_as_articles(line: str) -> None:
    assert _detect_chunk_header(line) is None


@pytest.mark.parametrize(
    ("line", "expected_num"),
    [
        ("제1조(목적) 이 규정은 목적을 정한다.", "제1조"),
        ("제1조 : 명 칭", "제1조"),
        ("제12조 이 규정에서 사용하는 용어의 정의는 다음과 같다.", "제12조"),
        ("제31조의2(특례) 특례를 둔다.", "제31조의2"),
        ("t.1", "t.1"),
        ("t.105", "t.105"),
        ("t.170", "t.170"),
        ("t.105 Field of play", "t.105"),
        ("o.12 General Rules", "o.12"),
    ],
)
def test_r04_valid_headers_remain_detected(line: str, expected_num: str) -> None:
    hdr = _detect_chunk_header(line)
    assert hdr is not None
    assert hdr[0] == "article"
    assert hdr[1] == expected_num


@pytest.mark.skipif(not _has_db(), reason="DB not present")
def test_r04_db_no_citation_fragment_articles() -> None:
    conn = sqlite3.connect(_db_path())
    try:
        # Korean closing-delimiter fragments (e.g. '제34조」', '제31조의2)', '제5조]')
        re_ko_closing = re.compile(r"^제\s*\d+\s*조(?:\s*의\s*\d+)?\s*[;)\]}）】」』>〉»’”]")
        ko_rows = conn.execute(
            """
            SELECT org_name, doc_type, article_num, substr(content, 1, 60)
            FROM articles
            WHERE chunk_type = 'article' AND content LIKE '제%'
            """
        ).fetchall()
        real_ko_bad = [r for r in ko_rows if re_ko_closing.match(r[3] or "")]
        assert not real_ko_bad, f"Korean closing-delimiter article fragments found: {real_ko_bad[:10]}"

        # FIE TechnicalRules
        fie_rows = conn.execute(
            """
            SELECT article_num, article_title, substr(content, 1, 60)
            FROM articles
            WHERE org_name = '국제펜싱연맹(FIE)' AND chunk_type = 'article'
            """
        ).fetchall()
        assert len(fie_rows) >= 175, f"expected >= 175 FIE articles, got {len(fie_rows)}"
        fie_bad = [
            r for r in fie_rows
            if r[1] and (r[1][0] in ",).;-" or r[1][0].islower() or r[1].count(")") > r[1].count("("))
        ]
        assert not fie_bad, f"FIE citation-fragment articles remain: {fie_bad[:10]}"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# R05 [P2]: Broken doc title recovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("org", "raw_doc", "preamble", "expected"),
    [
        ("경상남도요트협회", "2022년3월7일", "경상남도요트협회 규약\n제정 2016.04.07", "규약"),
        (
            "대한보디빌딩협회",
            "1101.2023.3.7.문체부승인",
            "(사)대한보디빌딩협회 임직원 직무관련 범죄 고발 기준\n제1조(목적)",
            "임직원직무관련범죄고발기준",
        ),
        ("서울특별시검도회", "kd_rule_17", "서울특별시검도회 규약\n개정 2026년 1월 31일", "규약"),
        ("시험협회", "2025.03.10", "| 사단법인 시험협회 윤리준칙 |\n| --- |", "윤리준칙"),
        ("시험협회", "bbs_doc_99", "재단법인 시험협회 인사관리기준\n제정 2024.01.01", "인사관리기준"),
        (
            "시험협회",
            "PDF",
            "| 2019 시험 오픈<br>대회 배너 |  |\n| --- | --- |\n시험협회 운영규정\n제1조(목적)",
            "운영규정",
        ),
    ],
)
def test_r05_broken_title_recovery(org: str, raw_doc: str, preamble: str, expected: str) -> None:
    chunks = [{"chunk_type": "preamble", "content": preamble, "chapter": ""}]
    assert recover_doc_title(org, raw_doc, chunks) == expected


@pytest.mark.skipif(not _has_db(), reason="DB not present")
def test_r05_db_broken_titles_recovered() -> None:
    conn = sqlite3.connect(_db_path())
    try:
        for org, bad_title, expected in [
            ("경상남도요트협회", "2022년3월7일", "규약"),
            ("대한보디빌딩협회", "1101.2023.3.7.문체부승인", "임직원직무관련범죄고발기준"),
            ("서울특별시검도회", "kd_rule_17", "규약"),
        ]:
            bad_cnt = conn.execute(
                "SELECT COUNT(*) FROM regulations WHERE org_name = ? AND doc_type = ?",
                [org, bad_title],
            ).fetchone()[0]
            assert bad_cnt == 0, f"{org} still has broken doc_type={bad_title}"
            ok_cnt = conn.execute(
                "SELECT COUNT(*) FROM regulations WHERE org_name = ? AND doc_type = ? AND is_latest = 1",
                [org, expected],
            ).fetchone()[0]
            assert ok_cnt == 1, f"{org} missing recovered latest doc_type={expected}"

        generic_broken = conn.execute(
            """
            SELECT org_name, doc_type, source_file
            FROM regulations
            WHERE upper(trim(doc_type)) IN ('PDF', 'HWP', 'HWPX', 'DOC', 'DOCX', 'FILE', '문서', '첨부', '첨부파일')
            """
        ).fetchall()
        assert not generic_broken, f"generic file-label doc_types remain: {generic_broken[:10]}"
    finally:
        conn.close()
