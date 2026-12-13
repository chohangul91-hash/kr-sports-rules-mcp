"""PR 5 (R05) 실패 우선 테스트: 다운로드 실패 폴백 보존 vs 삭제 확정 미복원."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from src.crawler import CrawlResult
from src.db_builder import build_database


def _make_doc(org: str, doc_type: str, eff_date: str, body: str) -> dict:
    return {
        "org_name": org,
        "doc_type": doc_type,
        "effective_date": eff_date,
        "source_file": f"{org}_{doc_type}_{eff_date}.hwp",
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
                "content": body,
                "has_table": False,
            }
        ],
    }


def test_r05_crawl_result_carries_state_key_and_maps_download_failure(tmp_path: Path) -> None:
    """다운로드 실패한 CrawlResult의 state_key로 이전 saved_filename을 복원 대상에 포함해야 한다."""
    from src.crawler import collect_failed_fallback_targets

    state_path = tmp_path / "crawler_state.json"
    state_path.write_text(
        json.dumps(
            {
                "files": {
                    "https://example.org/file/1": {
                        "org_name": "테스트협회",
                        "saved_filename": "테스트협회_규정A_20260101.hwp",
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    results = [
        CrawlResult(
            org_name="테스트협회",
            title="규정A",
            filename="",
            filepath=tmp_path,
            size_bytes=0,
            sha256="",
            status="failed",
            error="HTTP 503",
            state_key="https://example.org/file/1",
        ),
        CrawlResult(
            org_name="목록실패협회",
            title="(목록 조회 실패)",
            filename="",
            filepath=tmp_path,
            size_bytes=0,
            sha256="",
            status="failed",
            error="ReadTimeout",
            state_key="",
        ),
    ]

    failed_files, failed_orgs = collect_failed_fallback_targets(results, state_path=state_path)
    assert "테스트협회_규정A_20260101.hwp" in failed_files
    assert "목록실패협회" in failed_orgs


def test_r05_download_failure_preserved_but_confirmed_removal_not_revived(tmp_path: Path) -> None:
    """다운로드 실패 규정은 폴백 보존하되, 실패 근거 없이 사라진 규정(삭제 확정)은 되살리지 않아야 한다."""
    fb_parsed = tmp_path / "fb_parsed"
    fb_parsed.mkdir()
    new_parsed = tmp_path / "new_parsed"
    new_parsed.mkdir()

    # 기존 DB: 테스트협회에 규정A(다운로드 실패 예정), 규정B(정상 유지), 규정C(삭제 확정)
    (fb_parsed / "a.json").write_text(
        json.dumps(_make_doc("테스트협회", "규정A", "20260101", "제1조 규정A 본문"), ensure_ascii=False),
        encoding="utf-8",
    )
    (fb_parsed / "b.json").write_text(
        json.dumps(_make_doc("테스트협회", "규정B", "20260101", "제1조 규정B 본문"), ensure_ascii=False),
        encoding="utf-8",
    )
    (fb_parsed / "c.json").write_text(
        json.dumps(_make_doc("테스트협회", "규정C", "20260101", "제1조 규정C 본문"), ensure_ascii=False),
        encoding="utf-8",
    )

    # 신규 빌드: 규정B만 정상 수집됨
    (new_parsed / "b.json").write_text(
        json.dumps(_make_doc("테스트협회", "규정B", "20260101", "제1조 규정B 본문"), ensure_ascii=False),
        encoding="utf-8",
    )

    fb_db = tmp_path / "fb.db"
    new_db = tmp_path / "new.db"
    build_database(parsed_json_dir=fb_parsed, db_path=fb_db)

    summary = build_database(
        parsed_json_dir=new_parsed,
        db_path=new_db,
        fallback_db_path=fb_db,
        failed_source_files=["테스트협회_규정A_20260101.hwp"],
        failed_orgs=[],
    )

    conn = sqlite3.connect(str(new_db))
    docs = sorted(r[0] for r in conn.execute("SELECT doc_type FROM regulations WHERE is_latest = 1").fetchall())
    conn.close()

    assert docs == ["규정A", "규정B"]
    assert "테스트협회_규정A_20260101.hwp" in summary["preserved_fallback_regulations"]
    assert "규정C" not in docs
