"""PR 2 (R09) 파서 경계 오류(HTML 주석, 영문 다단계 번호/참조, PARSER_VERSION, 검도회 별표 2) 테스트."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from src import parser
from src.rules_service import get_db_path


def test_ignore_html_comments_and_preserve_real_chapter(tmp_path: Path) -> None:
    doc = tmp_path / "case.html"
    doc.write_text(
        "<!DOCTYPE html><body><!-- 장 --><?pi ignore?><p>제1장 총칙</p><p>제31조 11항 교체</p></body>",
        encoding="utf-8",
    )
    blocks = parser.extract_blocks_from_html(doc)
    assert blocks == [("제1장 총칙", False), ("제31조 11항 교체", False)]
    assert all(text != "장" for text, _ in blocks)


def test_english_multilevel_number_and_reference_rejection() -> None:
    # 본문 참조 문장은 새 조항 헤더로 오인식하지 않아야 함
    assert parser._detect_chunk_header("Article 18.2.4 of this Part Six.") is None
    assert parser._detect_chunk_header("Rule 4.1.2 shall apply to all athletes.") is None
    assert parser._detect_chunk_header("Section 3.2.1 above defines the procedure.") is None
    assert parser._detect_chunk_header("SW 4.1.2 of the rules applies here.") is None

    # 실제 3단계 번호 제목은 번호를 끝까지 온전히 보존해야 함
    hdr = parser._detect_chunk_header("Article 18.2.4 Eligibility Requirements")
    assert hdr == ("article", "Article 18.2.4", "Eligibility Requirements")

    hdr_rule = parser._detect_chunk_header("Rule 12.3.1 Scoring System")
    assert hdr_rule == ("article", "Rule 12.3.1", "Scoring System")

    hdr_sw = parser._detect_chunk_header("SW 4.1.2 False Start")
    assert hdr_sw == ("article", "SW 4.1.2", "False Start")


def test_parser_version_invalidates_stale_cache(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    parsed_dir = tmp_path / "parsed"
    raw_dir.mkdir()
    parsed_dir.mkdir()

    html_file = raw_dir / "대한테스트협회_테스트규정_20260101.html"
    html_file.write_text("<body><!-- 장 --><p>제1조(목적) 본문입니다.</p></body>", encoding="utf-8")

    # 구버전(parser_version 없음) 캐시 JSON이 파일보다 더 최신 mtime을 가지더라도 재파싱되어야 함
    stale_json = parsed_dir / f"{html_file.stem}.json"
    stale_json.write_text(
        json.dumps(
            {
                "org_name": "대한테스트협회",
                "doc_type": "테스트규정",
                "effective_date": "20260101",
                "source_file": html_file.name,
                "file_format": ".html",
                "article_count": 0,
                "annex_count": 0,
                "table_chunk_count": 0,
                "chunks": [{"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "장", "has_table": False}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    assert hasattr(parser, "PARSER_VERSION")
    results = parser.parse_all_raw_docs(raw_docs_dir=raw_dir, parsed_json_dir=parsed_dir, force=False)
    assert len(results) == 1
    assert results[0].get("parser_version") == parser.PARSER_VERSION
    assert results[0]["article_count"] == 1
    # 반환값은 본문을 뺀 요약이고, 본문은 저장된 JSON에서 확인
    assert "chunks" not in results[0]
    saved = json.loads(stale_json.read_text(encoding="utf-8"))
    assert all(c["content"] != "장" for c in saved["chunks"])


def test_kumdo_annex2_row_alignment() -> None:
    """대한검도회 스포츠공정위원회규정 별표 2의 대상·위반행위·기간이 같은 행에 유지되는지 검증."""
    conn = sqlite3.connect(str(get_db_path()))
    row = conn.execute(
        """
        SELECT content FROM articles
        WHERE org_name = '대한검도회' AND doc_type = '스포츠공정위원회규정'
          AND article_num = '[별표 2]' AND is_latest = 1
        LIMIT 1
        """
    ).fetchone()
    conn.close()
    assert row is not None
    content = row[0]
    assert "| 징계 대상 |" in content
    table_lines = [ln for ln in content.splitlines() if ln.strip().startswith("|")]
    assert any("5. 단체(팀)" in ln and "심판불복 경기방해" in ln and "출전정지 6개월 이하" in ln for ln in table_lines)
    assert any("경기장 폭행 난동" in ln and "출전정지 3년 이상" in ln for ln in table_lines)
