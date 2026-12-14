"""v0.6.4 리뷰 결함 R01~R06 영구 회귀 테스트."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from src import db_builder, mcp_server, parser, rules_service as svc
from tests.eval_harness import run_deterministic_eval


def test_r01_atomic_build_preserves_existing_db_on_failure(tmp_path: Path) -> None:
    """R01: build_database가 중간 실패해도 기존 정상 DB를 덮어쓰거나 비우지 않아야 한다."""
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    db_file = tmp_path / "sports_rules.db"

    valid_doc = {
        "org_name": "테스트연맹",
        "doc_type": "정관",
        "effective_date": "20260101",
        "source_file": "테스트연맹_정관_20260101.hwp",
        "file_format": ".hwp",
        "kordoc_converted": True,
        "article_count": 1,
        "annex_count": 0,
        "chunks": [
            {
                "chunk_type": "article",
                "article_num": "제1조",
                "article_title": "목적",
                "chapter": "제1장",
                "content": "제1조(목적) 기존 정상 규정 본문입니다.",
                "has_table": False,
            }
        ],
    }
    (parsed_dir / "01_valid.json").write_text(json.dumps(valid_doc, ensure_ascii=False), encoding="utf-8")
    db_builder.build_database(parsed_json_dir=parsed_dir, db_path=db_file)
    before_bytes = db_file.read_bytes()

    # 깨진 JSON을 추가해 빌드 중간에 JSONDecodeError 유발
    (parsed_dir / "02_broken.json").write_text("{broken json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        db_builder.build_database(parsed_json_dir=parsed_dir, db_path=db_file)

    assert db_file.exists()
    assert db_file.read_bytes() == before_bytes
    assert not db_file.with_suffix(".db.build.tmp").exists()


def test_r02_edition_suffix_normalization_and_diff_table_exclusion() -> None:
    """R02: 판본·연도 접미사가 다른 동일 규정들이 중복 is_latest=1로 남지 않고 신구조문대비표는 제외되어야 한다."""
    conn = sqlite3.connect(str(db_builder.DB_PATH))
    try:
        # 1) 대한바이애슬론연맹 경기력향상위원회규정(_최종 통합) -> 최신 1건만
        biathlon = conn.execute(
            "SELECT doc_type, effective_date FROM regulations WHERE org_name='대한바이애슬론연맹' AND doc_type LIKE '%경기력향상위원회규정%' AND is_latest=1"
        ).fetchall()
        assert len(biathlon) == 1 and biathlon[0] == ("경기력향상위원회규정", "20260522"), f"바이애슬론 중복: {biathlon}"

        # 2) 대한컬링연맹 TheRulesofCurling (2024/2025/2026 개정본 통합) -> 최신 1건만
        curling = conn.execute(
            "SELECT doc_type, effective_date FROM regulations WHERE org_name='대한컬링연맹' AND doc_type LIKE 'TheRulesofCurling%' AND is_latest=1"
        ).fetchall()
        assert len(curling) == 1 and curling[0] == ("TheRulesofCurling", "20260929"), f"컬링 중복: {curling}"

        # 3) 대한야구소프트볼협회 소프트볼공식규정집 (20222025/20262029 제거 후 슬로우피치·패스트피치 종목 분리 및 시행일 복원)
        softball = sorted(
            conn.execute(
                "SELECT doc_type, effective_date FROM regulations WHERE org_name='대한야구소프트볼협회' AND doc_type LIKE '%소프트볼공식규정집%' AND is_latest=1"
            ).fetchall()
        )
        assert softball == [
            ("소프트볼공식규정집(슬로우피치)", "20220101"),
            ("소프트볼공식규정집(패스트피치)", "20260101"),
        ], f"소프트볼 정규화 이상: {softball}"

        # 4) 한국도핑방지위원회 가맹기구규약준수국제표준 (2024 접두 통합) & 신구조문대비표 제외
        kada_std = conn.execute(
            "SELECT doc_type, effective_date FROM regulations WHERE org_name='한국도핑방지위원회' AND doc_type LIKE '%가맹기구규약준수국제표준%' AND is_latest=1"
        ).fetchall()
        assert len(kada_std) == 1 and kada_std[0] == ("가맹기구규약준수국제표준", "20261105"), f"KADA 중복: {kada_std}"

        diff_tables = conn.execute(
            "SELECT org_name, doc_type FROM regulations WHERE doc_type LIKE '%신구조문대비표%'"
        ).fetchall()
        assert diff_tables == [], f"신구조문대비표 잔존: {diff_tables}"

        # 5) 대한궁도협회 정관 & 대한수상스키웨이크스포츠협회 정관 -> 각각 최신 1건만
        for org in ("대한궁도협회", "대한수상스키웨이크스포츠협회"):
            charters = conn.execute(
                "SELECT doc_type, effective_date FROM regulations WHERE org_name=? AND doc_type LIKE '%정관%' AND is_latest=1",
                [org],
            ).fetchall()
            assert len(charters) == 1 and charters[0][0] == "정관", f"{org} 정관 중복: {charters}"
    finally:
        conn.close()


def test_r03_ambiguous_doc_type_rejected_even_when_only_one_has_article() -> None:
    """R03: 모호한 규정명('규정')으로 호출 시 1개 규정만 해당 조항을 갖더라도 AMBIGUOUS 오류를 반환해야 한다."""
    res = svc.svc_get_exact_article(
        org_name="대한체육회",
        doc_type="규정",
        article_num="제65조",
    )
    assert res.is_error is True
    assert res.error_code == "AMBIGUOUS"
    assert "[AMBIGUOUS]" in res.text
    assert "<data>" not in res.text


def test_r04_toc_header_only_stubs_removed_and_real_body_ranked() -> None:
    """R04: 1줄 목차 스텁은 제거되고 본문이 있는 실제 조항이 검색·조회되어야 한다."""
    # 단위 테스트: 같은 조항 번호의 본문이 있을 때만 1줄 스텁 제거, 삭제 조항은 보존
    blocks = [
        ("1.2.2 Calculating age", False),
        ("1.2.3 Eligibility", False),
        ("1.2.2 Calculating age", False),
        ("An athlete's age shall be calculated as of 31 December of the competition year.", False),
        ("제2조(삭제)", False),
    ]
    chunks = parser.chunk_regulation_blocks(blocks)
    r122 = [c for c in chunks if c.article_num == "Rule 1.2.2"]
    assert len(r122) == 1
    assert "31 December" in r122[0].content
    assert any(c.article_num == "제2조" and "삭제" in c.content for c in chunks)

    # 실DB 검증: UIPM 'Calculating age' 검색 시 본문이 포함된 조항이 반환되어야 함
    res = svc.svc_search_regulations(query="Calculating age", org_name="국제근대5종연맹(UIPM)", limit=1)
    assert not res.is_error
    assert len(res.text) > 150
    assert "Calculating age" in res.text
    # 21자 스텁('1.2.2 Calculating age')만 반환되지 않아야 함
    data_start = res.text.find("<data>")
    data_end = res.text.find("</data>")
    assert data_start != -1 and data_end != -1
    inner = res.text[data_start + len("<data>") : data_end].strip()
    assert len(inner) > 40, f"목차 스텁이 여전히 1위로 반환됨: {inner!r}"


def test_r05_eval_harness_catches_unrelated_regulation_answer() -> None:
    """R05: 검색 결과가 같은 단체의 무관한 규정만 반환하면 평가 하네스가 실패를 감지해야 한다."""
    def _wrong_topic_search(*args, **kwargs):
        return svc.ServiceResult(
            text=(
                "검색어 결과 1건:\n\n"
                "### 1. [대한검도회] 여비규정 (20260101) - 제1조(목적) [evidence_id: 0000000000000001]\n"
                "<data>\n제1조(목적) 출장 여비 지급에 관한 사항을 정한다.\n</data>\n\n"
                '>>> 다음: get_exact_article(evidence_id="0000000000000001") 로 1순위 조항 전문을 확인하세요.'
            ),
            is_error=False,
        )

    with patch.object(mcp_server, "svc_search_regulations", side_effect=_wrong_topic_search):
        report = asyncio.run(run_deterministic_eval())
    case_map = {c["id"]: c for c in report["eval"]["cases"]}
    assert case_map["chain_02_search_to_exact"]["passed"] is False


def test_r06_transport_security_enabled_by_default_on_0000(monkeypatch) -> None:
    """R06: host='0.0.0.0'에서도 MCP_ALLOWED_HOSTS='*' 명시 없이는 DNS 리바인딩 보호가 켜져야 한다."""
    monkeypatch.delenv("MCP_ALLOWED_HOSTS", raising=False)
    sec = mcp_server._build_transport_security("0.0.0.0")
    assert sec is not None
    assert sec.enable_dns_rebinding_protection is True
    assert "127.0.0.1:*" in sec.allowed_hosts and "localhost:*" in sec.allowed_hosts

    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "*")
    sec_off = mcp_server._build_transport_security("0.0.0.0")
    assert sec_off is not None
    assert sec_off.enable_dns_rebinding_protection is False
