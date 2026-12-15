"""리뷰(2026-12-15, 커밋 cf14629)에서 발견한 R02~R03 회귀 테스트.

주간 갱신이나 외부 네트워크에 의존하지 않도록 최소 고정 픽스처만 사용합니다.
"""
from __future__ import annotations

import pytest

from src.db_builder import is_non_regulation_doc, recover_doc_meta


@pytest.mark.parametrize(
    ("doc_type", "article_count", "orig_filename", "chunks"),
    [
        (
            "2027년장애인생활체육지도자배치...",
            0,
            "2027년+장애인생활체육지도자+배치+지원+계획.pdf",
            [{"content": "배치지원 계획 2027년 장애인 생활체육 지도자 Ⅰ 사업목적"}],
        ),
        (
            "생활체육통합프로그램선정...",
            0,
            "2027+통합프로그램+서비스이용+확약서.hwp",
            [{"content": "[관련자료] 2027 생활체육 통합프로그램 | 1. 이용자 사항 | 성명(본인) | 생년월일 |"}],
        ),
        (
            "제36회대전장애인생활체육대회개최...",
            0,
            "제36회+대전장애인생활체육대회+대회+개요(게시용).pdf",
            [{"content": "제36회 대전장애인생활체육대회 Ⅰ 대회개요"}],
        ),
        (
            "Ⅰ.대회개요",
            0,
            "",
            [{"content": "Ⅰ. 대회개요 1. 대회명 2. 일시 및 장소"}],
        ),
        (
            "제1회한화생명인비테이셔널[10월7일...",
            0,
            "10월7일(수) 출발시간표.pdf",
            [{"content": "October 6-8, 2026 / Tee Times: Wednesday, October 7, 2026 | 조 | 시간 | 선수명 |"}],
        ),
    ],
)
def test_r02_is_non_regulation_doc_filters_url_plus_and_event_artifacts(
    doc_type: str,
    article_count: int,
    orig_filename: str,
    chunks: list[dict[str, str]],
) -> None:
    """R02: URL '+' 인코딩 원본 파일명과 배치지원계획·확약서·대회개요·출발시간표는 비규정으로 걸러져야 한다."""
    assert is_non_regulation_doc(doc_type, article_count, orig_filename, chunks) is True


def test_r02_does_not_block_real_regulations_with_five_or_more_articles() -> None:
    """R02: 조항이 5개 이상인 정상 규정은 강키워드 조건에 오차단되지 않아야 한다."""
    assert is_non_regulation_doc("공로연금대상자선정내규", 12, "공로연금+대상자+선정+내규.hwp") is False
    assert is_non_regulation_doc("대회개요및운영규정", 8, "대회+개요+및+운영+규정.pdf") is False


def test_r03_recover_doc_meta_preserves_future_effective_date_from_body() -> None:
    """R03: 파일명 날짜가 수집일(crawl_date)이고 본문 부칙에 시행 예정일이 명시된 경우 00000000으로 버리지 않고 시행 예정일을 복원해야 한다."""
    chunks = [
        {"chunk_type": "addendum", "content": "부칙 제1조(시행일) 이 규정은 2027. 1. 1.부터 시행한다."}
    ]
    _, recovered_date = recover_doc_meta(
        org_name="테스트협회",
        doc_type="테스트규정",
        effective_date="20261220",
        source_file="테스트협회_테스트규정_20261220.hwp",
        chunks=chunks,
        crawl_date="20261220",
    )
    assert recovered_date == "20270101"


def test_r03_recover_doc_meta_rejects_far_future_typo_date() -> None:
    """R03: 부칙 오타 등 2년을 초과하는 과도한 미래 날짜는 시행일로 채택하지 않아야 한다."""
    chunks = [
        {"chunk_type": "addendum", "content": "부칙 제1조(시행일) 이 규정은 2099. 1. 1.부터 시행한다."}
    ]
    _, recovered_date = recover_doc_meta(
        org_name="테스트협회",
        doc_type="테스트규정",
        effective_date="20261220",
        source_file="테스트협회_테스트규정_20261220.hwp",
        chunks=chunks,
        crawl_date="20261220",
    )
    assert recovered_date == "00000000"


def test_r03_recover_doc_meta_ignores_sunset_and_subclause_future_dates() -> None:
    """R03: 경과조치 유효기간('까지 효력을 가진다')이나 개별 조항 유예일은 규정 전체 시행일로 오인하지 않아야 한다."""
    chunks = [
        {
            "chunk_type": "addendum",
            "content": (
                "제1조(시행일) 이 규정은 이사회 의결을 거친 날부터 시행한다.\n"
                "제2조(경과조치) ① 제4조 제1호는 2024년 1월 1일부터 시행한다.\n"
                "② 제4조 제2호는 2026년 12월 31일까지 효력을 가진다."
            ),
        }
    ]
    _, recovered_date = recover_doc_meta(
        org_name="테스트협회",
        doc_type="전임지도자운영규정",
        effective_date="20261213",
        source_file="테스트협회_전임지도자운영규정_20261213.pdf",
        chunks=chunks,
        crawl_date="20261213",
    )
    assert recovered_date == "20240101"

