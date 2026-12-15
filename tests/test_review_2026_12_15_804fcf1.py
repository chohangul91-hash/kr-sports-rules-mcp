"""리뷰(2026-12-15, 커밋 804fcf1)에서 발견한 R01~R03 및 이전 cf14629 R03 변형 회귀 테스트.

주간 갱신이나 외부 네트워크에 의존하지 않도록 최소 고정 픽스처만 사용합니다.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

import scripts.run_ocr_cache as roc
from src.db_builder import (
    RE_BROKEN_TITLE,
    is_non_regulation_doc,
    normalize_doc_type,
    recover_doc_meta,
    recover_doc_title,
)


def test_r01_run_ocr_cache_collects_long_low_density_scanned_pdf(tmp_path: Path) -> None:
    """R01: 전체 글자 수가 3,000자 이상이더라도 페이지당 밀도가 120자 미만인 대형 혼합 스캔 PDF는 OCR 대상에 포함돼야 한다."""
    db_path = tmp_path / "mini.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE regulations (
            id INTEGER PRIMARY KEY,
            org_name TEXT,
            doc_type TEXT,
            source_file TEXT,
            file_format TEXT,
            effective_date TEXT,
            is_latest INTEGER
        );
        CREATE TABLE articles (
            id INTEGER PRIMARY KEY,
            regulation_id INTEGER,
            chunk_type TEXT,
            content TEXT
        );
        """
    )
    sf = "세계장애인육상연맹(WorldParaAthletics)_ClassificationRulesAndRegulations_20230217.pdf"
    conn.execute(
        "INSERT INTO regulations VALUES (1, '세계장애인육상연맹(WorldParaAthletics)', "
        "'ClassificationRulesAndRegulations', ?, '.pdf', '20230217', 1)",
        (sf,),
    )
    conn.execute("INSERT INTO articles VALUES (1, 1, 'preamble', ?)", ("x" * 18072,))
    conn.commit()
    conn.close()

    fake_raw = tmp_path / "raw_docs"
    fake_raw.mkdir()
    (fake_raw / sf).write_bytes(b"%PDF-1.4\n")
    fake_cache = tmp_path / "ocr_cache"
    fake_cache.mkdir()

    with (
        patch.object(roc, "RAW_DOCS_DIR", fake_raw),
        patch.object(roc, "OCR_CACHE_DIR", fake_cache),
        patch.object(roc, "_pdf_page_stats", return_value=(183, False)),
    ):
        targets = roc._collect_targets(db_path)

    target_files = [t[2] for t in targets]
    assert sf in target_files, "183쪽 18,072자(98.8자/쪽) 혼합 스캔 PDF가 HAVING total_chars < 3000에 걸려 누락됨"


@pytest.mark.parametrize("label", ["파일", "첨부", "첨부파일", "다운로드", "파일1", "FILE"])
def test_r02_broken_title_matches_generic_file_label(label: str) -> None:
    """R02: '파일' 같은 일반 첨부 라벨이 깨진 제목(RE_BROKEN_TITLE)으로 판별돼 본문에서 실제 규정명(정관)을 복원해야 한다."""
    assert RE_BROKEN_TITLE.match(label) is not None
    recovered = recover_doc_title(
        "광주광역시체육회",
        label,
        [{"chunk_type": "preamble", "content": "정      관\n제정 2016. 2. 29."}],
    )
    assert recovered == "정관"


@pytest.mark.parametrize("real_title", ["정관", "문서관리규정", "자료실운영규정", "협회규정"])
def test_r02_broken_title_does_not_match_real_regulations(real_title: str) -> None:
    """R02 안전성: 실제 규정명은 깨진 제목으로 오탐되지 않아야 한다."""
    assert RE_BROKEN_TITLE.match(real_title) is None


@pytest.mark.parametrize(
    ("raw_doc_type", "expected"),
    [
        ("상단고정공지협회규정대한주짓수회정관", "대한주짓수회정관"),
        ("상단고정공지협회규정스포츠공정위원회규정", "스포츠공정위원회규정"),
        ("상단고정공지대한주짓수회복장규정안내2026.02.14.수정본", "대한주짓수회복장규정안내2026.02.14.수정본"),
        ("협회규정국가대표선발및운영규정", "국가대표선발및운영규정"),
        ("협회규정임직원행동강령", "임직원행동강령"),
        ("[공지]대한체육회정관", "대한체육회정관"),
        ("협회규정", "협회규정"),
        ("협회규정집", "협회규정집"),
    ],
)
def test_r02_normalize_doc_type_strips_pinned_notice_ui_prefix(raw_doc_type: str, expected: str) -> None:
    """R02: normalize_doc_type은 '상단고정공지'·'협회규정' 웹 게시판 UI 접두어를 제거하되 단독 '협회규정'은 보존해야 한다."""
    assert normalize_doc_type("대한주짓수회", raw_doc_type, 30) == expected


@pytest.mark.parametrize(
    ("doc_type", "orig_fn", "expected"),
    [
        ("2026년도제4차국기원심사예상시간표", "2026년도 제4차 국기원 심사 예상시간표.pdf", True),
        ("경기시간표", "경기시간표.pdf", True),
        ("심사규정", "심사규정.pdf", False),
        ("승품단심사규정", "승품단심사규정.hwp", False),
    ],
)
def test_r03_is_non_regulation_doc_filters_exam_timetable(doc_type: str, orig_fn: str, expected: bool) -> None:
    """R03: 심사 예상시간표 등 행사 시간표는 비규정 문서로 걸러지되 정상 심사규정은 보존돼야 한다."""
    assert (
        is_non_regulation_doc(
            doc_type,
            0,
            orig_fn,
            [{"content": "2026년도 제4차 승품·단 심사\n예 상 시 간 표\n2026.12.05.(토) 동구, 북구, 서구"}],
        )
        is expected
    )


@pytest.mark.parametrize(
    "addendum_text",
    [
        "부칙 제1조(시행일) 본 규정은 2027년 1월 1일부터 시행한다.",
        "부칙 제1조(시행일) 이 규정은 2027. 1. 1. 시행한다.",
        "부칙 제1조(시행일) 2027년 1월 1일부터 시행한다.",
        "부칙 제1조(시행일) ① 2027-01-01부터 시행한다.",
    ],
)
def test_prev_cf14629_r03_recover_doc_meta_future_date_variants(addendum_text: str) -> None:
    """이전 cf14629 R03 변형: '본 규정은', '부터' 생략, 주어 생략 등 일반 부칙 시행일 문구에서도 시행 예정일을 복원해야 한다."""
    _, recovered_date = recover_doc_meta(
        org_name="테스트협회",
        doc_type="테스트규정",
        effective_date="20261220",
        source_file="테스트협회_테스트규정_20261220.hwp",
        chunks=[{"chunk_type": "addendum", "content": addendum_text}],
        crawl_date="20261220",
    )
    assert recovered_date == "20270101"


def test_prev_cf14629_r03_does_not_promote_single_article_future_exception() -> None:
    """안전성: 개별 조항에만 미래 시행일이 부여된 경우 규정 전체 시행일로 오판하지 않아야 한다."""
    addendum = (
        "부 칙 (2023. 9. 13.)\n"
        "제1조(시행일) 이 규정은 이사회의 의결한 날부터 시행한다.\n"
        "제2조(종전 부칙의 개정) 지도자의 등록자격에 관한 제25조 제1항은 2027년 1월 1일부터 시행한다."
    )
    _, recovered_date = recover_doc_meta(
        org_name="대한검도회",
        doc_type="경기인등록규정",
        effective_date="20261220",
        source_file="대한검도회_경기인등록규정_20261220.hwp",
        chunks=[{"chunk_type": "addendum", "content": addendum}],
        crawl_date="20261220",
    )
    assert recovered_date == "20230913"
