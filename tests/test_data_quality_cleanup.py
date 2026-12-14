"""데이터 품질 감사 기반 정제 규칙(P0~P2) 회귀 테스트."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from src.db_builder import (
    build_database,
    is_non_regulation_doc,
    is_regional_central_copy,
    normalize_doc_type,
    sanitize_chunk_text,
)
from src.parser import extract_blocks_from_html


def _write_parsed(
    parsed_dir: Path,
    org_name: str,
    doc_type: str,
    effective_date: str,
    chunks: list[dict],
    ext: str = ".hwp",
    article_count: int | None = None,
) -> Path:
    source_file = f"{org_name}_{doc_type}_{effective_date}{ext}"
    if article_count is None:
        article_count = sum(1 for c in chunks if c.get("chunk_type") == "article")
    payload = {
        "parser_version": "test",
        "org_name": org_name,
        "doc_type": doc_type,
        "effective_date": effective_date,
        "source_file": source_file,
        "file_format": ext,
        "kordoc_converted": False,
        "kordoc_meta": {},
        "total_chunks": len(chunks),
        "article_count": article_count,
        "annex_count": 0,
        "table_chunk_count": 0,
        "chunks": chunks,
    }
    out = parsed_dir / f"{org_name}_{doc_type}_{effective_date}.json"
    out.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return out


def test_html_chrome_is_stripped(tmp_path: Path) -> None:
    html = """
    <html><body>
      <div id="sh_hd"><nav class="gnb">로그인 회원가입 사이트맵 메뉴</nav></div>
      <div class="cont_wrap">
        <p>제1조(목적) 이 규정은 부산광역시검도회 산하 검도장의 개설과 운영에 필요한 사항을 규정함을 목적으로 한다.</p>
        <p>제2조(자격) 도장 등록을 할 수 있는 자격은 부산광역시 내에 1년 이상 거주하고 검도사범자격증을 소지한 자로 한다. 사도의 덕망을 갖추어야 하며 체육시설업 신고를 필하여야 한다.</p>
        <p>제3조(사무소) 본회의 사무소는 부산광역시 연제구에 둔다. 기타 세부사항은 이사회에서 별도로 정한다.</p>
      </div>
      <div id="sh_ft"><footer>COPYRIGHT BUSAN KUMDO ALL RIGHTS RESERVED</footer></div>
    </body></html>
    """
    f = tmp_path / "sample.html"
    f.write_text(html, encoding="utf-8")
    blocks = extract_blocks_from_html(f)
    joined = "\n".join(str(b[0]) for b in blocks)
    assert "제1조(목적)" in joined
    assert "로그인" not in joined
    assert "COPYRIGHT" not in joined


def test_non_regulation_unconditional_and_event_filters() -> None:
    assert is_non_regulation_doc("2026경남도민일보배경남오픈탁구대회대회종료", 1)
    assert is_non_regulation_doc("2급볼링코치양성교육및자격검정필기교재", 45)
    assert is_non_regulation_doc("개인정보처리방침", 12)
    assert is_non_regulation_doc("제27회전국오픈탁구대회", 6)
    assert not is_non_regulation_doc("스포츠공정위원회규정", 30)
    assert not is_non_regulation_doc("제108회전국체육대회경기규정", 12)


def test_sanitize_chunk_text_cleans_control_pua_and_ligature() -> None:
    raw = "제1조\x07\x0b 목적 \ue011 항목\nThe compe\ufffdtion rule in\ufffdmated."
    cleaned = sanitize_chunk_text(raw)
    assert "\x07" not in cleaned
    assert "\x0b" not in cleaned
    assert "\ue011" not in cleaned
    assert "•" in cleaned
    assert "competition" in cleaned


def test_normalize_doc_type_strips_ext_and_unifies_omnibus() -> None:
    assert normalize_doc_type("대한체육회", "정관.pdf", 40) == "정관"
    assert normalize_doc_type("대한체육회", "_회계규정", 20) == "회계규정"
    assert normalize_doc_type("인천광역시장애인체육회", "인천장애인체육회규정집", 818) == "규정집"
    assert normalize_doc_type("인천광역시장애인체육회", "규정", 904) == "규정집"
    assert normalize_doc_type("인천광역시장애인체육회", "인사규정", 117) == "인사규정"


def test_build_database_skips_empty_central_copies_and_dedups_same_org(tmp_path: Path) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    db_path = tmp_path / "test.db"

    central_body = (
        "제1조(목적) 이 규정은 사단법인 대한보디빌딩협회의 경기인 등록 및 관리에 관한 사항을 규정함을 목적으로 한다. "
        "대한보디빌딩협회 산하 전국 단체의 선수·지도자 등록 절차와 자격 기준을 정한다."
    )
    _write_parsed(
        parsed_dir,
        "대한보디빌딩협회",
        "경기인등록규정",
        "20250115",
        [{"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": central_body, "has_table": False}],
    )
    # 시·도 단체가 중앙단체 규정을 원문 그대로 올린 경우 -> 차단 대상
    _write_parsed(
        parsed_dir,
        "전라남도보디빌딩협회",
        "경기인등록규정",
        "20250115",
        [{"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": central_body, "has_table": False}],
    )
    # 0청크 빈 PDF -> 스킵 대상
    _write_parsed(
        parsed_dir,
        "서울특별시야구소프트볼협회",
        "규약",
        "20250101",
        [],
        ext=".pdf",
        article_count=0,
    )
    # 동일 기관 내 서로 다른 doc_type으로 완전 동일 전문 중복 -> 1건만 유지
    same_body = (
        "사무국운영규정 제1조(목적) 이 규정은 대한장애인조정연맹 사무국의 직제와 복무 및 운영에 관한 "
        "필요한 사항을 규정함을 목적으로 하며, 모든 임직원은 본 규정을 준수하여야 한다. "
        "제2조(적용범위) 본 규정은 사무국에 근무하는 모든 정규직 및 계약직 직원에게 적용하며, 별도로 정하지 않은 사항은 이사회 의결에 따른다."
    )
    _write_parsed(
        parsed_dir,
        "대한장애인조정연맹",
        "사무국운영규정",
        "20240501",
        [{"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": same_body, "has_table": False}],
    )
    _write_parsed(
        parsed_dir,
        "대한장애인조정연맹",
        "회계규정",
        "20240501",
        [{"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": same_body, "has_table": False}],
    )

    assert is_regional_central_copy("전라남도보디빌딩협회", [{"content": central_body}])

    summary = build_database(parsed_json_dir=parsed_dir, db_path=db_path)
    assert summary["skipped_empty_count"] == 1
    assert summary["skipped_central_copy_count"] == 1
    assert summary["deduped_same_org_count"] == 1

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT org_name, doc_type FROM regulations WHERE is_latest = 1 ORDER BY org_name, doc_type"
        ).fetchall()
    finally:
        conn.close()

    assert rows == [
        ("대한보디빌딩협회", "경기인등록규정"),
        ("대한장애인조정연맹", "사무국운영규정"),
    ]
