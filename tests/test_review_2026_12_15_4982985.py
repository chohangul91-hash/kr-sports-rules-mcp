"""리뷰(2026-12-15, 커밋 4982985)에서 발견한 R01(시행 예정일 구조적 복원) 및 OCR 필터 회귀 테스트.

주간 갱신이나 외부 네트워크에 의존하지 않도록 최소 고정 픽스처와 저장소 내 정적 메타데이터만 사용합니다.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from src.db_builder import build_database, recover_doc_meta
from src.rules_service import svc_get_exact_article, svc_list_available_regulations


def test_r01_recover_doc_meta_extracts_future_date_even_with_post_date_filename() -> None:
    """R01: 파일명에 게시일·승인일(예: 20260930)이 있더라도 부칙에 명시된 미래 시행일(20270101)을 우선 복원해야 한다."""
    _, recovered_date = recover_doc_meta(
        org_name="대한배구협회",
        doc_type="전국규모국내경기대회관리운영지침",
        effective_date="20260930",
        source_file="대한배구협회_전국규모국내경기대회관리운영지침_20260930.pdf",
        chunks=[
            {
                "chunk_type": "addendum",
                "content": "제7장 부 칙\n제27조(시행일) 이 지침은 2027년 1월 1일부터 시행한다.",
            }
        ],
        crawl_date="20261215",
        as_of="20261215",
    )
    assert recovered_date == "20270101"


@pytest.mark.parametrize(
    ("preamble_text", "expected"),
    [
        ("BWF Statutes, Section 4.1:\nLAWS OF BADMINTON\nIn Force: 04/01/2027 Version 6.0", "20270104"),
        ("OFFICIAL RULES\nEffective Date: 2027-02-01\nAll rights reserved", "20270201"),
        ("COMPETITION RULES\nIn Force: 1 January 2027", "20270101"),
        ("TECHNICAL REGULATIONS\nValid from January 15, 2027", "20270115"),
    ],
)
def test_r01_recover_doc_meta_extracts_english_in_force_future_date(
    preamble_text: str, expected: str
) -> None:
    """R01: 영문 국제규정의 표지/전문 명시 시행일이 미래면 파일명 업로드일 대신 실제 시행 예정일을 복원해야 한다."""
    _, recovered_date = recover_doc_meta(
        org_name="세계배드민턴연맹(BWF)",
        doc_type="LawsOfBadminton",
        effective_date="20260819",
        source_file="세계배드민턴연맹(BWF)_LawsOfBadminton_20260819.pdf",
        chunks=[{"chunk_type": "preamble", "content": preamble_text}],
        crawl_date="20261215",
        as_of="20261215",
    )
    assert recovered_date == expected


def test_r01_recover_doc_meta_does_not_promote_proviso_or_past_date() -> None:
    """안전성: 단서('다만, ...')·일부 조항 특례·유효하지 않은 날짜·과거 시행일은 미래 시행일로 오승격하지 않아야 한다."""
    _, d_proviso = recover_doc_meta(
        org_name="테스트협회",
        doc_type="테스트규정",
        effective_date="20260930",
        source_file="테스트협회_테스트규정_20260930.pdf",
        chunks=[
            {
                "chunk_type": "addendum",
                "content": (
                    "부칙 제1조(시행일) 이 규정은 공포한 날부터 시행한다. "
                    "다만, 제15조의 개정규정은 2027년 1월 1일부터 시행한다."
                ),
            }
        ],
        crawl_date="20261215",
        as_of="20261215",
    )
    assert d_proviso == "20260930"

    _, d_past_en = recover_doc_meta(
        org_name="세계배드민턴연맹(BWF)",
        doc_type="OldRules",
        effective_date="20250501",
        source_file="세계배드민턴연맹(BWF)_OldRules_20250501.pdf",
        chunks=[{"chunk_type": "preamble", "content": "In Force: 01/01/2025 Version 5.0"}],
        crawl_date="20261215",
        as_of="20261215",
    )
    assert d_past_en == "20250501"


def test_r01_intl_sources_bwf_laws_of_badminton_has_future_effective_date() -> None:
    """R01: db/intl_sources.json의 BWF LawsOfBadminton(In Force: 04/01/2027)은 미러 업로드일(20260819)이 아니라 실제 시행일(20270104)이어야 한다."""
    data = json.loads(Path("db/intl_sources.json").read_text(encoding="utf-8"))
    rows = [
        item for item in data
        if item.get("org_name") == "세계배드민턴연맹(BWF)" and item.get("doc_type") == "LawsOfBadminton"
    ]
    assert len(rows) == 1
    assert rows[0]["effective_date"] == "20270104"


def test_r01_end_to_end_build_and_service_warns_future_post_dated_doc(tmp_path: Path) -> None:
    """R01 종단 검증: 파일명에 게시일이 붙은 시행 예정본도 빌드 후 [시행 예정] 경고를 표시해야 한다."""
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    doc = {
        "org_name": "대한배구협회",
        "doc_type": "전국규모국내경기대회관리운영지침",
        "effective_date": "20260930",
        "source_file": "대한배구협회_전국규모국내경기대회관리운영지침_20260930.pdf",
        "file_format": ".pdf",
        "kordoc_converted": False,
        "article_count": 1,
        "annex_count": 0,
        "chunks": [
            {
                "chunk_type": "article",
                "article_num": "제1조",
                "article_title": "목적",
                "chapter": "제1장 총칙",
                "content": "제1조(목적) 이 지침은 국내경기대회 관리운영에 필요한 사항을 정한다.",
                "has_table": False,
            },
            {
                "chunk_type": "addendum",
                "article_num": "부칙",
                "article_title": "시행일",
                "chapter": "제7장 부칙",
                "content": "제27조(시행일) 이 지침은 2027년 1월 1일부터 시행한다.",
                "has_table": False,
            },
        ],
    }
    (parsed_dir / "doc.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    db_path = tmp_path / "test.db"
    build_database(parsed_json_dir=parsed_dir, db_path=db_path, as_of="20261215")

    conn = sqlite3.connect(str(db_path))
    eff = conn.execute("SELECT effective_date FROM regulations LIMIT 1").fetchone()[0]
    conn.close()
    assert eff == "20270101"

    listed = svc_list_available_regulations(org_name="대한배구협회", db_path=db_path, as_of="20261215")
    assert listed.is_error is False
    assert "[시행 예정]" in listed.text

    exact = svc_get_exact_article(
        org_name="대한배구협회",
        doc_type="전국규모국내경기대회관리운영지침",
        article_num="제1조",
        db_path=db_path,
        as_of="20261215",
    )
    assert exact.is_error is False
    assert "[시행 예정]" in exact.text
