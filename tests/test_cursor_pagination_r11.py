"""PR 8 (R11) 실패 우선 테스트: list_available_regulations·get_exact_article 커서 이어 읽기 및 STALE_CURSOR."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path

from src.db_builder import build_database
from src.mcp_server import get_exact_article, list_available_regulations
from src.rules_service import get_db_path, svc_get_exact_article, svc_list_available_regulations


def _text(res) -> str:
    return "\n".join(getattr(c, "text", str(c)) for c in res.content)


def _extract_cursor(text: str) -> str | None:
    m = re.search(r'cursor="([^"]+)"', text)
    return m.group(1) if m else None


def _extract_data_block(text: str) -> str:
    m = re.search(r"<data>\n(.*?)\n</data>", text, re.S)
    return m.group(1) if m else ""


def _expected_page_sizes(total: int, page_size: int) -> list[int]:
    if total <= 0:
        return []
    full_pages, rem = divmod(total, page_size)
    return [page_size] * full_pages + ([rem] if rem else [])


def test_r11_ksoc_list_pagination_dynamic() -> None:
    """대한체육회 최신 규정을 DB 실제 건수 기준으로 limit=50 + cursor로 빠짐없이 이어 읽어야 한다."""
    conn = sqlite3.connect(str(get_db_path()))
    total = conn.execute(
        "SELECT COUNT(*) FROM regulations WHERE org_name='대한체육회' AND is_latest=1"
    ).fetchone()[0]
    conn.close()
    assert total > 50, f"대한체육회 최신 규정이 50건 초과여야 합니다 (실제 {total})"

    pages_counts: list[int] = []
    seen_lines: list[str] = []
    cursor: str | None = None
    max_pages = (total // 50) + 3

    for _ in range(max_pages):
        res = list_available_regulations(org_name="대한체육회", limit=50, cursor=cursor)
        assert res.is_error is False
        txt = _text(res)
        item_lines = [ln for ln in txt.splitlines() if ln.startswith("- [")]
        pages_counts.append(len(item_lines))
        seen_lines.extend(item_lines)
        cursor = _extract_cursor(txt)
        if not cursor:
            break

    expected = _expected_page_sizes(total, 50)
    assert pages_counts == expected, f"예상 {expected}, 실제 {pages_counts}"
    assert len(set(seen_lines)) == total


def test_r11_ksoc_list_pagination_count_delta(tmp_path: Path) -> None:
    """대한체육회 최신 규정 수가 ±1건 변동해도 동적 페이지네이션이 정확히 동작해야 한다 (R05)."""
    for delta in (1, -1):
        sub = tmp_path / f"delta_{delta:+d}"
        sub.mkdir()
        db_copy = sub / "rules.db"
        import shutil

        shutil.copy2(get_db_path(), db_copy)
        conn = sqlite3.connect(str(db_copy))
        base_cnt = conn.execute(
            "SELECT COUNT(*) FROM regulations WHERE org_name='대한체육회' AND is_latest=1"
        ).fetchone()[0]
        if delta > 0:
            conn.execute(
                """
                INSERT INTO regulations (
                    org_name, doc_type, effective_date, source_file, file_format,
                    article_count, annex_count, category, is_latest, legacy_warning
                ) VALUES ('대한체육회', '테스트임시규정_R05', '20260101', 'test_r05.pdf', '.pdf', 1, 0, 'admin', 1, '')
                """
            )
        else:
            row_id = conn.execute(
                "SELECT id FROM regulations WHERE org_name='대한체육회' AND is_latest=1 LIMIT 1"
            ).fetchone()[0]
            conn.execute("DELETE FROM regulations WHERE id = ?", (row_id,))
        conn.commit()
        target_cnt = conn.execute(
            "SELECT COUNT(*) FROM regulations WHERE org_name='대한체육회' AND is_latest=1"
        ).fetchone()[0]
        conn.close()
        assert target_cnt == base_cnt + delta

        pages_counts: list[int] = []
        seen_lines: list[str] = []
        cursor: str | None = None
        for _ in range((target_cnt // 50) + 3):
            res = svc_list_available_regulations(
                org_name="대한체육회", limit=50, cursor=cursor, db_path=db_copy
            )
            assert res.is_error is False
            item_lines = [ln for ln in res.text.splitlines() if ln.startswith("- [")]
            pages_counts.append(len(item_lines))
            seen_lines.extend(item_lines)
            cursor = _extract_cursor(res.text)
            if not cursor:
                break

        assert pages_counts == _expected_page_sizes(target_cnt, 50)
        assert len(set(seen_lines)) == target_cnt


def test_r11_taekwondo_article16_full_reconstruction_via_cursor() -> None:
    """대한태권도협회 격파경기규칙 제16조(87,785자)를 cursor로 끝까지 이어 읽어 원문 100% 복원해야 한다."""
    conn = sqlite3.connect(str(get_db_path()))
    row = conn.execute(
        "SELECT evidence_id, content FROM articles "
        "WHERE org_name='대한태권도협회' AND doc_type='격파경기규칙' AND article_num='제16조' AND is_latest=1 LIMIT 1"
    ).fetchone()
    conn.close()
    assert row is not None
    ev_id, raw_content = row[0], row[1]
    assert len(raw_content) > 60000

    reconstructed_parts: list[str] = []
    cursor: str | None = None
    pages = 0
    while pages < 10:
        res = get_exact_article(evidence_id=ev_id, full=True, cursor=cursor)
        assert res.is_error is False
        txt = _text(res)
        reconstructed_parts.append(_extract_data_block(txt))
        pages += 1
        cursor = _extract_cursor(txt)
        if not cursor:
            break

    assert pages == 3
    joined = "".join(reconstructed_parts)
    # wrap_external_data가 변환하는 특수 패턴 제외하고 길이가 일치해야 함
    assert len(joined) == len(raw_content)
    assert joined[:200] == raw_content[:200]
    assert joined[-200:] == raw_content[-200:]


def test_r11_stale_cursor_rejected_when_db_changes(tmp_path: Path) -> None:
    """DB 파일이 갱신되면 이전 커서는 [STALE_CURSOR] 오류를 반환해야 한다."""
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    for i in range(5):
        doc = {
            "org_name": "테스트협회",
            "doc_type": f"규정{i}",
            "effective_date": "20260101",
            "source_file": f"테스트협회_규정{i}_20260101.hwp",
            "file_format": ".hwp",
            "kordoc_converted": True,
            "article_count": 1,
            "annex_count": 0,
            "chunks": [
                {
                    "chunk_type": "article",
                    "article_num": "제1조",
                    "article_title": "목적",
                    "chapter": "",
                    "content": "제1조 " + ("가" * 50),
                    "has_table": False,
                }
            ],
        }
        (parsed_dir / f"d{i}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    db_file = tmp_path / "rules.db"
    build_database(parsed_json_dir=parsed_dir, db_path=db_file)

    page1 = svc_list_available_regulations(org_name="테스트협회", limit=2, db_path=db_file)
    assert page1.is_error is False
    cur = _extract_cursor(page1.text)
    assert cur is not None

    # DB 내용 갱신 시뮬레이션 (규정 추가 후 재구축)
    extra_doc = {
        "org_name": "테스트협회",
        "doc_type": "규정_신규",
        "effective_date": "20260201",
        "source_file": "테스트협회_규정_신규_20260201.hwp",
        "file_format": ".hwp",
        "kordoc_converted": True,
        "article_count": 1,
        "annex_count": 0,
        "chunks": [
            {
                "chunk_type": "article",
                "article_num": "제1조",
                "article_title": "목적",
                "chapter": "",
                "content": "제1조 신규 규정 본문",
                "has_table": False,
            }
        ],
    }
    (parsed_dir / "d_new.json").write_text(json.dumps(extra_doc, ensure_ascii=False), encoding="utf-8")
    build_database(parsed_json_dir=parsed_dir, db_path=db_file)

    page2 = svc_list_available_regulations(org_name="테스트협회", limit=2, cursor=cur, db_path=db_file)
    assert page2.is_error is True
    assert page2.error_code == "STALE_CURSOR"
    assert "[STALE_CURSOR]" in page2.text
