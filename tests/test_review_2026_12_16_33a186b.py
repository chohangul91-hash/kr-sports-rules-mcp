"""Regression tests for R01 [P0] on commit 33a186b (2026-12-16).

Trailing file-size/date/bracket UI labels (e.g. '2024.06.19개정HWP52KB',
'20200504', '［제정2021.07.22.］') must be stripped structurally so old and
new editions group under the same doc_type and only the newest edition remains
is_latest=1.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from src.db_builder import _normalize_edition_doc_type, normalize_doc_type
from src.rules_service import (
    DEFAULT_DB_PATH,
    svc_get_exact_article,
    svc_search_regulations,
)


def _db_path() -> Path:
    return Path(DEFAULT_DB_PATH)


@pytest.mark.parametrize(
    ("org", "raw_doc", "eff", "expected_doc"),
    [
        ("서울특별시e스포츠협회", "정관2024.06.19개정HWP52KB", "20240619", "정관"),
        ("서울특별시e스포츠협회", "정관2025.10.30개정HWP85KB", "20251030", "정관"),
        ("서울특별시e스포츠협회", "가입탈퇴규정2025.10.30개정HWP66KB", "20251030", "가입탈퇴규정"),
        ("경상남도배드민턴협회", "규약20200504", "20200504", "규약"),
        ("충청남도체육회", "노사협의회운영규정［제정2021.07.22.］", "20210722", "노사협의회운영규정"),
        ("충청남도체육회", "민원처리내규[제정2021.08.19.］", "20210819", "민원처리내규"),
        ("충청남도체육회", "종합체육대회경기운영내규[일부개정2025.02.24.］", "20250224", "종합체육대회경기운영내규"),
        ("대한빙상경기연맹", "정관23.4.27.개정1", "20230427", "정관"),
        ("대한에어로빅힙합협회", "정관개정본", "20250408", "정관"),
        ("대한핸드볼협회", "정관_전문_개정_홈페이지_공고", "20261111", "정관"),
        ("경상북도검도회", "붙임2_경기인등록규정6차_개정", "20240101", "경기인등록규정"),
        ("경상북도검도회", "붙임3._심사규정_개정_17게시용", "20230913", "심사규정"),
        ("대한체육회", "2026년도예산편성지침", "20260101", "2026년도예산편성지침"),
        ("대한야구소프트볼협회", "제107회전국체육대회운영규정(야구)", "20260101", "제107회전국체육대회운영규정(야구)"),
    ],
)
def test_r01_normalize_strips_glued_file_size_and_revision_date(
    org: str, raw_doc: str, eff: str, expected_doc: str
) -> None:
    norm = normalize_doc_type(org, raw_doc, 50)
    final_doc, _ = _normalize_edition_doc_type(norm, eff)
    assert final_doc == expected_doc


def test_r01_seoul_esports_charter_has_single_latest_edition() -> None:
    conn = sqlite3.connect(_db_path())
    try:
        rows = conn.execute(
            """
            SELECT id, doc_type, effective_date, is_latest
            FROM regulations
            WHERE org_name = '서울특별시e스포츠협회'
              AND doc_type LIKE '정관%'
              AND is_latest = 1
            ORDER BY effective_date
            """
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) == 1, f"expected 1 latest 정관, found {rows}"
    assert rows[0][1] == "정관"
    assert rows[0][2] == "20251030"


def test_r01_seoul_esports_search_and_exact_article_no_superseded_as_latest() -> None:
    search_res = svc_search_regulations(
        query="이사회",
        org_name="서울특별시e스포츠협회",
        only_latest=True,
        limit=10,
    )
    assert "2024.06.19" not in search_res.text
    assert "HWP52KB" not in search_res.text

    exact_res = svc_get_exact_article(
        org_name="서울특별시e스포츠협회",
        doc_type="정관",
        article_num="제1조",
    )
    assert not exact_res.is_error, f"Exact lookup failed: {exact_res.text[:200]}"
    assert "20251030" in exact_res.text


def test_r01_gyeongnam_badminton_no_duplicate_latest_gyuyak() -> None:
    conn = sqlite3.connect(_db_path())
    try:
        rows = conn.execute(
            """
            SELECT id, doc_type, effective_date, is_latest
            FROM regulations
            WHERE org_name = '경상남도배드민턴협회'
              AND doc_type LIKE '규약%'
              AND is_latest = 1
            """
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) == 1, f"expected 1 latest 규약, found {rows}"
    assert rows[0][1] == "규약"
