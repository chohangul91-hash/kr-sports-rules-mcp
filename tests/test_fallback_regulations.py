"""자동 갱신에서 일부 규정만 실패했을 때의 보존 및 OCR 캐시 조회 회귀 테스트."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from src import parser
from src.db_builder import build_database


def _doc(org: str, doc_type: str, date: str, content: str, ext: str = ".hwp") -> dict[str, Any]:
    chunks = [
        {
            "chunk_type": "article",
            "article_num": "제1조",
            "article_title": "목적",
            "chapter": "",
            "content": content,
            "has_table": False,
        }
    ] if content else []
    return {
        "org_name": org,
        "doc_type": doc_type,
        "effective_date": date,
        "source_file": f"{org}_{doc_type}_{date}{ext}",
        "file_format": ext,
        "kordoc_converted": ext == ".hwp",
        "article_count": len(chunks),
        "annex_count": 0,
        "chunks": chunks,
    }


def _build(tmp_path: Path, name: str, docs: list[dict[str, Any]], **kwargs: Any) -> tuple[Path, dict[str, Any]]:
    parsed = tmp_path / name
    parsed.mkdir()
    for i, doc in enumerate(docs):
        (parsed / f"{i}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    db_path = tmp_path / f"{name}.db"
    return db_path, build_database(parsed_json_dir=parsed, db_path=db_path, **kwargs)


def _latest(db_path: Path) -> dict[str, tuple[str, str]]:
    conn = sqlite3.connect(str(db_path))
    rows = conn.execute(
        "SELECT r.doc_type, r.effective_date, a.content FROM regulations r "
        "LEFT JOIN articles a ON a.regulation_id = r.id WHERE r.is_latest = 1"
    ).fetchall()
    conn.close()
    return {doc: (date, content) for doc, date, content in rows}


def test_failed_and_empty_regulations_are_preserved_but_removed_ones_are_not(tmp_path: Path) -> None:
    org = "테스트협회"
    old_db, _ = _build(tmp_path, "old", [
        _doc(org, "정관", "20250101", "기존 정관"),
        _doc(org, "회계규정", "20210707", "기존 회계규정"),
        _doc(org, "인사규정", "20200924", "기존 인사규정", ".pdf"),
        _doc(org, "경기규정", "20250301", "기존 경기규정", ".pdf"),
        _doc(org, "폐지규정", "20200101", "폐지된 규정"),
    ])
    new_db, summary = _build(
        tmp_path,
        "new",
        [
            _doc(org, "정관", "20260101", "개정 정관"),
            _doc(org, "인사규정", "20200924", "", ".pdf"),  # 같은 파일의 본문이 비어 있음
            _doc(org, "경기규정", "20250401", "", ".pdf"),  # 날짜만 다른 파일의 본문이 비어 있음
        ],
        fallback_db_path=old_db,
        failed_source_files=[f"{org}_회계규정_20210707.hwp"],
    )
    latest = _latest(new_db)
    assert latest == {
        "정관": ("20260101", "개정 정관"),
        "회계규정": ("20210707", "기존 회계규정"),
        "인사규정": ("20200924", "기존 인사규정"),
        "경기규정": ("20250301", "기존 경기규정"),
    }
    assert len(summary["preserved_fallback_regulations"]) == 3
    assert summary["preserved_fallback_orgs"] == []
    conn = sqlite3.connect(str(new_db))
    hits = conn.execute("SELECT COUNT(*) FROM articles_fts WHERE articles_fts MATCH '회계규정'").fetchone()[0]
    orphans = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE regulation_id NOT IN (SELECT id FROM regulations)"
    ).fetchone()[0]
    conn.close()
    assert hits >= 1 and orphans == 0


def test_ocr_cache_is_found_by_content_not_filename(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(parser, "OCR_CACHE_DIR", tmp_path / "ocr")
    first = tmp_path / "테스트협회_소프트볼규정_20261213.pdf"
    first.write_bytes(b"scan-v1")
    cache = parser.save_ocr_cache(first, "제1조(목적) OCR 본문")

    renamed = tmp_path / "테스트협회_소프트볼규정_20261214.pdf"
    renamed.write_bytes(b"scan-v1")
    assert parser.find_ocr_cache_file(renamed) == cache

    # 같은 이름이라도 내용이 바뀐 PDF에는 옛 OCR 본문을 붙이지 않음
    first.write_bytes(b"scan-v2")
    assert parser.find_ocr_cache_file(first) is None


def test_committed_ocr_index_matches_cache_files() -> None:
    import unicodedata

    index = json.loads((parser.OCR_CACHE_DIR / parser.OCR_INDEX_NAME).read_text(encoding="utf-8"))
    expected = sorted(unicodedata.normalize("NFC", str(v)) for v in index.values())
    actual = sorted(unicodedata.normalize("NFC", p.name) for p in parser.OCR_CACHE_DIR.glob("*.txt"))
    assert expected == actual
