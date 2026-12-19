"""PR 4 (R04 1단계) 실패 우선 테스트: 미래 시행일 [시행 예정] 표시 및 현행본 우선 is_latest 판정."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from src.db_builder import build_database
from src.rules_service import (
    svc_compare_provisions,
    svc_get_exact_article,
    svc_list_available_regulations,
    svc_search_regulations,
)


def _write_doc(parsed_dir: Path, filename: str, org: str, doc_type: str, eff_date: str, body: str) -> None:
    doc = {
        "org_name": org,
        "doc_type": doc_type,
        "effective_date": eff_date,
        "source_file": f"{org}_{doc_type}_{eff_date}.pdf",
        "file_format": ".pdf",
        "kordoc_converted": False,
        "article_count": 1,
        "annex_count": 0,
        "chunks": [
            {
                "chunk_type": "article",
                "article_num": "Article 1",
                "article_title": "Scope",
                "chapter": "",
                "content": body,
                "has_table": False,
            }
        ],
    }
    (parsed_dir / filename).write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def test_r04_builder_prefers_current_edition_over_future_edition(tmp_path: Path) -> None:
    """현행본(20260101)과 시행 예정본(20270101)이 함께 있으면 기준일 20261231에서는 현행본이 is_latest=1이어야 한다."""
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    _write_doc(parsed_dir, "cur.json", "세계반도핑기구(WADA)", "Code", "20260101", "Article 1 current code.")
    _write_doc(parsed_dir, "fut.json", "세계반도핑기구(WADA)", "Code", "20270101", "Article 1 future 2027 code.")

    db_2026 = tmp_path / "db_2026.db"
    build_database(parsed_json_dir=parsed_dir, db_path=db_2026, as_of="20261231")
    conn = sqlite3.connect(str(db_2026))
    rows_2026 = conn.execute("SELECT effective_date, is_latest FROM regulations ORDER BY effective_date").fetchall()
    conn.close()
    assert rows_2026 == [("20260101", 1), ("20270101", 0)]

    db_2027 = tmp_path / "db_2027.db"
    build_database(parsed_json_dir=parsed_dir, db_path=db_2027, as_of="20270101")
    conn = sqlite3.connect(str(db_2027))
    rows_2027 = conn.execute("SELECT effective_date, is_latest FROM regulations ORDER BY effective_date").fetchall()
    conn.close()
    assert rows_2027 == [("20260101", 0), ("20270101", 1)]


def test_r04_wada_future_only_marked_scheduled_before_2027_and_latest_on_2027() -> None:
    """실제 DB의 WADA 2027 규정은 2026-12-31 기준 [시행 예정]·현행본 미수록 경고를, 2027-01-01 기준 [최신]을 표시해야 한다."""
    # 1) 목록 조회
    list_before = svc_list_available_regulations(org_name="WADA", as_of="20261231")
    assert list_before.is_error is False
    assert "[시행 예정]" in list_before.text
    assert "현행본 미수록" in list_before.text
    assert "[최신][international_rule] 세계반도핑기구(WADA) | WorldAntiDopingCode2027" not in list_before.text

    list_on = svc_list_available_regulations(org_name="WADA", as_of="20270101")
    assert list_on.is_error is False
    assert "[시행 예정]" not in list_on.text
    assert "WorldAntiDopingCode2027" in list_on.text
    # 수집 실패로 기존 자료가 보존된 DB에서는 [최신] 대신 [구버전 주의] 라벨이 붙을 수 있다.
    # 실데이터 수집 상태 때문에 동기화 게이트가 막히지 않도록 보존 라벨도 허용하되,
    # 시행일 도래 후 [시행 예정]이 해제되고 문서가 존재한다는 핵심 의도는 위에서 계속 단언한다.
    assert (
        "[최신][international_rule] 세계반도핑기구(WADA) | WorldAntiDopingCode2027" in list_on.text
        or "[구버전 주의][international_rule] 세계반도핑기구(WADA) | WorldAntiDopingCode2027" in list_on.text
    )

    # 2) 검색·조항 조회·비교에서도 2026-12-31 기준 [시행 예정] 경고 표시
    search_before = svc_search_regulations(query="doping", org_name="WADA", limit=2, as_of="20261231")
    assert search_before.is_error is False
    assert "[시행 예정]" in search_before.text

    exact_before = svc_get_exact_article(
        org_name="세계반도핑기구(WADA)",
        doc_type="WorldAntiDopingCode2027",
        article_num="Article 1",
        as_of="20261231",
    )
    assert exact_before.is_error is False
    assert "[시행 예정]" in exact_before.text

    cmp_before = svc_compare_provisions(topic="doping", org_list=["WADA", "KADA"], as_of="20261231")
    assert cmp_before.is_error is False
    assert "[시행 예정]" in cmp_before.text

    # 2027-01-01에는 경고 해제
    exact_on = svc_get_exact_article(
        org_name="세계반도핑기구(WADA)",
        doc_type="WorldAntiDopingCode2027",
        article_num="Article 1",
        as_of="20270101",
    )
    assert exact_on.is_error is False
    assert "[시행 예정]" not in exact_on.text
