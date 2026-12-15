"""리뷰(2026-12-15, 커밋 251401b)에서 발견한 R01~R04 회귀 테스트.

주간 갱신이나 외부 네트워크에 의존하지 않도록 최소 고정 픽스처만 사용합니다.
"""
from __future__ import annotations

import threading
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from src import crawler
from src.db_builder import is_non_regulation_doc, recover_doc_meta
from src.parser import extract_blocks_from_hwpx


def _make_minimal_hwpx(path: Path, section_xml: str) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Contents/section0.xml", section_xml.encode("utf-8"))
    return path


def test_r01_hwpx_paragraph_inline_tags_preserve_tail_and_skip_deleted(tmp_path: Path) -> None:
    """R01: <hp:t> 내부 인라인 태그 뒤 tail 본문이 유지되고 deleteBegin~deleteEnd 삭제 텍스트는 제외돼야 한다."""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<hs:sec xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" '
        'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph">'
        "<hp:p><hp:run><hp:t>"
        "제1조(명칭)<hp:lineBreak/>본 회는 테스트협회라 한다.<hp:tab/>"
        "<hp:insertBegin/>제2조(목적)<hp:insertEnd/> "
        "<hp:deleteBegin/>구규정삭제문구<hp:deleteEnd/>"
        "본 조항은 유지되어야 한다."
        "</hp:t></hp:run></hp:p>"
        "</hs:sec>"
    )
    hwpx_file = _make_minimal_hwpx(tmp_path / "sample.hwpx", xml)
    blocks = extract_blocks_from_hwpx(hwpx_file)
    joined = "\n".join(text for text, _ in blocks)

    assert "제1조(명칭)" in joined
    assert "본 회는 테스트협회라 한다." in joined
    assert "제2조(목적)" in joined
    assert "본 조항은 유지되어야 한다." in joined
    assert "구규정삭제문구" not in joined


def test_r01_hwpx_unpaired_delete_begin_does_not_leak_to_next_paragraph(tmp_path: Path) -> None:
    """R01: 짝 없는 deleteBegin이 다음 문단 본문까지 소실시키지 않아야 한다."""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<hs:sec xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" '
        'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph">'
        "<hp:p><hp:run><hp:t>제1조(명칭)<hp:deleteBegin/>삭제된구문구</hp:t></hp:run></hp:p>"
        "<hp:p><hp:run><hp:t>제2조(목적) 다음 문단은 정상 유지된다.</hp:t></hp:run></hp:p>"
        "</hs:sec>"
    )
    hwpx_file = _make_minimal_hwpx(tmp_path / "unpaired.hwpx", xml)
    blocks = extract_blocks_from_hwpx(hwpx_file)
    joined = "\n".join(text for text, _ in blocks)

    assert "제1조(명칭)" in joined
    assert "삭제된구문구" not in joined
    assert "제2조(목적) 다음 문단은 정상 유지된다." in joined


def test_r01_hwpx_table_cell_inline_tags_preserve_tail(tmp_path: Path) -> None:
    """R01: 표 셀(<hp:tc>) 내부 <hp:t>의 인라인 태그 뒤 tail 본문도 잘리지 않아야 한다."""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<hs:sec xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" '
        'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph">'
        "<hp:p><hp:run><hp:tbl rowCnt='2' colCnt='2'>"
        "<hp:tr>"
        "<hp:tc><hp:subList><hp:p><hp:run><hp:t>구분</hp:t></hp:run></hp:p></hp:subList></hp:tc>"
        "<hp:tc><hp:subList><hp:p><hp:run><hp:t>기준</hp:t></hp:run></hp:p></hp:subList></hp:tc>"
        "</hp:tr>"
        "<hp:tr>"
        "<hp:tc><hp:subList><hp:p><hp:run><hp:t>항목A</hp:t></hp:run></hp:p></hp:subList></hp:tc>"
        "<hp:tc><hp:subList><hp:p><hp:run><hp:t>기본점수<hp:lineBreak/>세부기준 10점</hp:t></hp:run></hp:p></hp:subList></hp:tc>"
        "</hp:tr>"
        "</hp:tbl></hp:run></hp:p>"
        "</hs:sec>"
    )
    hwpx_file = _make_minimal_hwpx(tmp_path / "table.hwpx", xml)
    blocks = extract_blocks_from_hwpx(hwpx_file)
    joined = "\n".join(text for text, _ in blocks)

    assert "기본점수" in joined
    assert "세부기준 10점" in joined


def test_r02_regional_auto_propagates_partial_list_error() -> None:
    """R02: crawl_regional_auto 내부 하위 어댑터의 _partial_list_error가 원본 source로 전파돼야 한다."""
    base = "https://" + "example.invalid"
    cand = crawler.RegulationCandidate(
        org_name="테스트시체육회",
        title="정관",
        download_url=f"{base}/statute.hwp",
        referer=f"{base}/board1",
    )

    def fake_board_detail(sub_src, _client):
        sub_src["_partial_list_error"] = "HTTP 503 on page 2"
        return [cand]

    source = {
        "org_name": "테스트시체육회",
        "adapter": "regional_auto",
        "url": f"{base}/board1",
    }
    with (
        patch.object(crawler, "crawl_generic_direct", return_value=[]),
        patch.object(crawler, "crawl_board_detail", side_effect=fake_board_detail),
    ):
        got = crawler.crawl_regional_auto(source, MagicMock())

    assert len(got) == 1
    assert source.get("_partial_list_error"), "하위 _partial_list_error가 상위 source로 전파되지 않음"


def test_r02_regional_auto_records_partial_error_on_extra_url_failure() -> None:
    """R02: extra_urls 중 일부 URL이 예외로 실패하면 _partial_list_error를 남겨 폴백 복원을 트리거해야 한다."""
    base = "https://" + "example.invalid"
    cand = crawler.RegulationCandidate(
        org_name="테스트시체육회",
        title="정관",
        download_url=f"{base}/statute.hwp",
        referer=f"{base}/board1",
    )

    def fake_direct(sub_src, _client):
        if sub_src["url"].endswith("board1"):
            return [cand]
        raise httpx.TimeoutException("board2 timeout")

    source = {
        "org_name": "테스트시체육회",
        "adapter": "regional_auto",
        "url": f"{base}/board1",
        "extra_urls": [f"{base}/board2"],
    }
    with (
        patch.object(crawler, "crawl_generic_direct", side_effect=fake_direct),
        patch.object(crawler, "crawl_board_detail", side_effect=httpx.TimeoutException("board2 timeout")),
        patch.object(crawler, "_collect_html_body_candidates", side_effect=httpx.TimeoutException("board2 timeout")),
    ):
        got = crawler.crawl_regional_auto(source, MagicMock())

    assert len(got) == 1
    assert source.get("_partial_list_error"), "extra_urls 일부 실패가 _partial_list_error로 기록되지 않음"


def test_r02_regional_partial_error_triggers_fallback_targets(tmp_path: Path) -> None:
    """R02: regional_auto 부분 실패가 _crawl_single_source -> collect_failed_fallback_targets로 연결돼야 한다."""
    base = "https://" + "example.invalid"
    cand = crawler.RegulationCandidate(
        org_name="테스트시체육회",
        title="정관",
        download_url=f"{base}/statute.hwp",
        referer=f"{base}/board1",
    )

    def fake_direct(sub_src, _client):
        if sub_src["url"].endswith("board1"):
            return [cand]
        raise httpx.TimeoutException("board2 timeout")

    source = {
        "org_name": "테스트시체육회",
        "adapter": "regional_auto",
        "url": f"{base}/board1",
        "extra_urls": [f"{base}/board2"],
    }
    ok_res = crawler.CrawlResult(
        org_name="테스트시체육회",
        title="정관",
        filename="테스트시체육회_정관_20260101.hwp",
        filepath=tmp_path / "테스트시체육회_정관_20260101.hwp",
        size_bytes=1024,
        sha256="abc",
        status="downloaded",
    )
    with (
        patch.object(crawler, "crawl_generic_direct", side_effect=fake_direct),
        patch.object(crawler, "crawl_board_detail", side_effect=httpx.TimeoutException("board2 timeout")),
        patch.object(crawler, "_collect_html_body_candidates", side_effect=httpx.TimeoutException("board2 timeout")),
        patch.object(crawler, "download_candidate", return_value=ok_res),
    ):
        results = crawler._crawl_single_source(source, {"files": {}}, threading.Lock(), tmp_path)

    _, failed_orgs = crawler.collect_failed_fallback_targets(results, state_path=tmp_path / "missing_state.json")
    assert "테스트시체육회" in failed_orgs


def test_r02_gnsports_and_jbpsa_record_partial_error() -> None:
    """R02: 전용 어댑터(crawl_gnsports_org, crawl_jbpsa_org)도 부분 실패 시 _partial_list_error를 기록해야 한다."""
    base = "https://" + "example.invalid"

    gn_src = {"org_name": "경상남도체육회", "url": f"{base}/rule1", "extra_urls": [f"{base}/rule2"]}
    mock_client = MagicMock()
    mock_client.get.side_effect = [
        MagicMock(status_code=200, url=f"{base}/rule1", text="<html></html>", content=b"<html></html>"),
        httpx.TimeoutException("rule2 timeout"),
    ]
    crawler.crawl_gnsports_org(gn_src, mock_client)
    assert gn_src.get("_partial_list_error")

    jb_src = {"org_name": "전북특별자치도장애인체육회", "url": f"{base}/board", "homepage": base}
    jb_client = MagicMock()
    jb_client.post.side_effect = httpx.TimeoutException("redirect timeout")
    with patch.object(crawler, "crawl_regional_auto", return_value=[]):
        crawler.crawl_jbpsa_org(jb_src, jb_client)
    assert jb_src.get("_partial_list_error")


def test_r03_recover_doc_meta_resets_crawl_date_when_body_has_no_date() -> None:
    """R03: 본문에 날짜가 없는 문서는 crawl_date가 20261213이 아니더라도 수집일을 시행일로 굳히지 말고 00000000으로 초기화해야 한다."""
    chunks = [
        {"chunk_type": "article", "content": "제1조(목적) 이 규정은 사무운영에 관한 사항을 정한다."}
    ]
    _, recovered_date = recover_doc_meta(
        org_name="충청남도검도회",
        doc_type="사무운영규정",
        effective_date="20261214",
        source_file="충청남도검도회_사무운영규정_20261214.hwp",
        chunks=chunks,
        crawl_date="20261214",
    )
    assert recovered_date == "00000000"


def test_r03_recover_doc_meta_keeps_date_when_confirmed_in_body() -> None:
    """R03: 본문에 실제 시행일이 crawl_date와 동일하게 명시된 경우는 유지해야 한다."""
    chunks = [
        {"chunk_type": "addendum", "content": "부칙 제1조(시행일) 이 규정은 2026. 12. 14.부터 시행한다."}
    ]
    _, recovered_date = recover_doc_meta(
        org_name="충청남도검도회",
        doc_type="사무운영규정",
        effective_date="20261214",
        source_file="충청남도검도회_사무운영규정_20261214.hwp",
        chunks=chunks,
        crawl_date="20261214",
    )
    assert recovered_date == "20261214"


@pytest.mark.parametrize(
    ("doc_type", "article_count", "orig_filename", "chunks"),
    [
        (
            "주소",
            0,
            "전북특별자치도장애인체육회_주소_20260930.pdf",
            [{"content": "■ 접근성 품질인증 및 시험평가 등에 관한 고시 [별지 제1호서식]\n접근성 품질인증서\n1. 인증유형: 웹사이트"}],
        ),
        (
            "광주광역시장애인양궁협회제7대회장선거공고",
            0,
            "",
            [{"content": "[별지 제1호 서식]\n공 고\n제7대 회장 선거일정을 다음과 같이 공고합니다."}],
        ),
        (
            "전남광주통합특별시장애인체육상수상자선정결과안내",
            0,
            "",
            [{"content": "2026 전남광주통합특별시 장애인체육상 수상자 선정결과"}],
        ),
        (
            "위원회규정_301각종위원회의설치및운영에관한규정",
            0,
            "",
            [{"content": "6. 각종위원회 설치 및 운영에 관한 규정 신구조문표(2026).hwp\n개정(안) 신·구 비교표"}],
        ),
        (
            "붙임4_심판규칙집대조표",
            0,
            "",
            [{"content": "경기 및 심판 규칙집 신구 대조표\n| 조항 | 기존 | 개정(안) |"}],
        ),
    ],
)
def test_r04_is_non_regulation_doc_filters_non_reg_artifacts(
    doc_type: str,
    article_count: int,
    orig_filename: str,
    chunks: list[dict[str, str]],
) -> None:
    """R04: 웹접근성 인증서·선거공고·수상자 결과·신구조문대조표는 비규정 문서로 걸러져야 한다."""
    assert is_non_regulation_doc(doc_type, article_count, orig_filename, chunks) is True
