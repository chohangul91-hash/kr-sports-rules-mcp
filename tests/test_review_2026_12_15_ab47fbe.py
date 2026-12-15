"""리뷰(2026-12-15, ab47fbe) 구조적 개선 회귀 테스트."""

from __future__ import annotations

import pytest

from scripts.run_ocr_cache import _pdf_empty_page_ratio
from src.parser import (
    RAW_DOCS_DIR,
    _detect_chunk_header,
    _is_ocr_garbled_toc_line,
    _scan_toc_and_promoted_rules,
    parse_single_file,
)
from src.rules_service import svc_get_exact_article


def test_r01_ocr_garbled_toc_line_structural_detection() -> None:
    """R01: OCR 점선 오인식 목차 줄을 구조적으로 탐지하고 일반 문장은 오탐하지 않아야 한다."""
    garbled_toc_samples = [
        "4.1.2.4 ClaSS T54 eect c esses sessssscerseseseeesssseerssesesrersserses L4O",
        "41.4.1 ClaSS T40 wi eecceecetc nesses sessssssersssenes cesses LA",
        "4.2.5.5 Class FAG vse eeeeeeeeeeseeeeeeeeereressessasesnesesererereee LOL",
        "4.1.4 Running and jumping class profiles for Athletes affected by short stature............:00 L43",
        "4.3 Special provisions for Class AllOCatiON..........cccccsseeeeeessssseeeeesssseeeeessss LOD",
        "Article 7.2 Disciplinary Measures ........cccccssseeeeesssseeessss 42",
    ]
    for line in garbled_toc_samples:
        assert _is_ocr_garbled_toc_line(line), f"OCR 목차 노이즈 미탐지: {line}"
        assert _detect_chunk_header(line) is None, f"OCR 목차 줄이 조항 헤더로 오인식됨: {line}"

    normal_prose_samples = [
        "2.5.1.4 Monofins All monofins nneeeedd cceerrttiiffiiccaattiioonn bbyy CCMMAASS",
        "4.1.2.4 Class T54",
        "4.2.5.5 Class F46 Athletes with a unilateral upper limb impairment that meets the relevant MIC",
        "제1조(목적) 이 규정은 대한체육회 회원종목단체의 심판 운영에 관한 사항을 정함을 목적으로 한다.",
        "Article 12.3 The committee shall review all written submissions within 14 days.",
    ]
    for line in normal_prose_samples:
        assert not _is_ocr_garbled_toc_line(line), f"정상 문장이 OCR 목차로 오탐됨: {line}"


def test_r01_sandwiched_ocr_toc_entries_swept_by_cluster_pass() -> None:
    """R01: OCR 점선 노이즈 목차 군집 사이에 끼인 짧은 오인식 목차 줄도 함께 제외되어야 한다."""
    blocks = [
        (
            "\n".join(
                [
                    "4.1.2.4 ClaSS T54 eect c esses sessssscerseseseeesssseerssesesrersserses L4O",
                    "4.1.3.1 ClaSS T35 veces eet cece sessecessss nesses LAL",
                    "4.1.3.2 ClaSS T36 voces c necessities LAL",
                    "4.1.3.3 ClaSS T37 vicccccccccesseceesscccesssssscesessensessssssscecsesseneess LAD",
                    "4.1.3.4 ClaSS T38 voce cece cence nesses LAS",
                    "4.1.4.1 ClaSS T40 wi eecceecetc nesses sessssssersssenes cesses LA",
                    "4.1.3.2 Class T36",
                    "This Class includes Athletes with athetosis, ataxia, dystonia type Impairments.",
                ]
            ),
            False,
        )
    ]
    toc_positions, _ = _scan_toc_and_promoted_rules(blocks)
    # 군집 내부(라인 2: 4.1.3.2, 라인 4: 4.1.3.4)는 목차로 제외, 실제 본문(라인 6)은 유지
    assert (0, 2) in toc_positions
    assert (0, 4) in toc_positions
    assert (0, 6) not in toc_positions


def test_r01_world_para_athletics_db_lookup_clean() -> None:
    """R01: DB에서 WorldParaAthletics Rule 4.2.5.5 직접 조회 성공 및 유령 Rule 41.4.1 제거 확인."""
    res_4255 = svc_get_exact_article(
        org_name="세계장애인육상연맹(WorldParaAthletics)",
        doc_type="ClassificationRulesAndRegulations",
        article_num="Rule 4.2.5.5",
    )
    assert not res_4255.is_error, f"Rule 4.2.5.5 조회 실패:\n{res_4255.text[:300]}"
    assert "Class F46" in res_4255.text
    assert "eeeeeeeeee" not in res_4255.text

    res_4141 = svc_get_exact_article(
        org_name="세계장애인육상연맹(WorldParaAthletics)",
        doc_type="ClassificationRulesAndRegulations",
        article_num="Rule 41.4.1",
    )
    assert res_4141.is_error and res_4141.error_code == "NOT_FOUND"


@pytest.mark.skipif(not RAW_DOCS_DIR.exists(), reason="raw_docs 원본 폴더 없음(PR CI 환경)")
def test_r01_world_para_athletics_reparse_no_garbled_toc_chunks() -> None:
    """R01: WorldParaAthletics 재파싱 시 OCR 목차 오인식 청크가 생성되지 않아야 한다."""
    pdf_path = (
        RAW_DOCS_DIR
        / "세계장애인육상연맹(WorldParaAthletics)_ClassificationRulesAndRegulations_20230217.pdf"
    )
    if not pdf_path.exists():
        pytest.skip("WorldParaAthletics 원본 PDF 없음")

    parsed = parse_single_file(pdf_path)
    assert parsed is not None
    art_chunks = [c for c in parsed["chunks"] if c.get("chunk_type") == "article"]

    assert not [c for c in art_chunks if c.get("article_num") == "Rule 41.4.1"]
    for rule_num in ("Rule 4.1.2.4", "Rule 4.1.3.2", "Rule 4.1.3.4", "Rule 4.2.5.5"):
        matches = [c for c in art_chunks if c.get("article_num") == rule_num]
        assert len(matches) == 1, f"{rule_num} 중복 ({len(matches)}건)"


@pytest.mark.skipif(not RAW_DOCS_DIR.exists(), reason="raw_docs 원본 폴더 없음(PR CI 환경)")
def test_r02_pdf_empty_page_ratio_distinguishes_blank_vs_scanned_pages() -> None:
    """R02: 이미지·윤곽선이 없는 백지 페이지는 제외하고 실제 스캔·윤곽선 페이지만 계수해야 한다."""
    normal_text_pdfs = [
        "부산광역시체육회_PDF_20260917_24f5ec.pdf",
        "세종특별자치시장애인체육회_위원회등실비변상규정_20260219.pdf",
        "세종특별자치시장애인체육회_학교체육회원회운영규정_20260219.pdf",
        "경상북도장애인체육회_우수선수육성지원규정_20260304.pdf",
    ]
    for fname in normal_text_pdfs:
        p = RAW_DOCS_DIR / fname
        if p.exists():
            ratio = _pdf_empty_page_ratio(p)
            assert ratio < 0.5, f"정상 텍스트 PDF({fname}) 백지 오탐: {ratio:.2f}"

    scanned_pdfs = [
        "대한축구협회_심판규정_20250121.pdf",
        "대한주짓수회_상단고정공지대한주짓수회복장규정안내2026.02.14.수정본_20260214.pdf",
    ]
    for fname in scanned_pdfs:
        p = RAW_DOCS_DIR / fname
        if p.exists():
            ratio = _pdf_empty_page_ratio(p)
            assert ratio >= 0.5, f"실제 이미지·윤곽선 PDF({fname}) 미탐지: {ratio:.2f}"


def test_prev_804fcf1_r01_kfa_referee_regulation_searchable_in_db() -> None:
    """804fcf1 R01 완결: 대한축구협회 심판규정 제1조가 OCR 캐시 후 DB에서 정상 조회되어야 한다."""
    res = svc_get_exact_article(
        org_name="대한축구협회",
        doc_type="심판규정",
        article_num="제1조",
    )
    assert not res.is_error, f"대한축구협회 심판규정 제1조 조회 실패:\n{res.text[:300]}"
    assert "제1조" in res.text
    assert "심판위원회" in res.text
