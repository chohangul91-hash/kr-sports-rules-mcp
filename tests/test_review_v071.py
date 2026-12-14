"""v0.7.1 MCP 서버 리뷰 결함(R01~R07) 회귀 테스트."""

from __future__ import annotations

import ast
import asyncio
import re
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from src import mcp_server
from src.db_builder import _normalize_edition_doc_type, is_non_regulation_doc
from src.parser import ParsedChunk, _drop_header_only_duplicate_stubs, chunk_regulation_blocks
from src.rules_service import (
    DEFAULT_DB_PATH,
    _match_doc_type_tier,
    svc_get_exact_article,
    svc_list_available_regulations,
    svc_search_regulations,
)
from tests import eval_harness


def _parse_first_hint_call(text: str) -> tuple[str, dict[str, Any]]:
    m = re.search(r">>> 다음:\s*([a-z_]+)\(([^)\n]*)\)", text)
    assert m is not None, f">>> 다음: 안내 호출을 찾을 수 없음:\n{text}"
    tool_name = m.group(1)
    call_ast = ast.parse(f"{tool_name}({m.group(2)})", mode="eval").body
    assert isinstance(call_ast, ast.Call)
    kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in call_ast.keywords if kw.arg}
    return tool_name, kwargs


def test_r01_edition_normalization_unit() -> None:
    """R01: 차수·개정안 승인 접두/접미어가 정규화된다."""
    assert _normalize_edition_doc_type("제2차_정관", "20250101")[0] == "정관"
    assert _normalize_edition_doc_type("정관_개정안_전문_문체부_승인_20250618", "20250618")[0] == "정관"
    assert _normalize_edition_doc_type("국가대표선발및운영규정_제3차", "20250101")[0] == "국가대표선발및운영규정"


def test_r01_no_split_latest_editions_in_db() -> None:
    """R01: 동일 규정의 차수·구명칭 판본이 is_latest=1로 복수 공존하지 않는다."""
    if not DEFAULT_DB_PATH.exists():
        pytest.skip("sports_rules.db 없음")
    with sqlite3.connect(DEFAULT_DB_PATH) as conn:
        checks = [
            ("대한스키스노보드협회", "%국가대표선발%운영규정%"),
            ("대한검도회", "%정관"),
            ("대한우슈협회", "%정관"),
            ("대한컬링연맹", "%정관"),
            ("대한축구협회", "%K3%K4%리그%"),
        ]
        for org, pat in checks:
            rows = conn.execute(
                "SELECT doc_type, effective_date FROM regulations "
                "WHERE org_name = ? AND is_latest = 1 AND doc_type LIKE ? AND doc_type NOT LIKE '세계%'",
                [org, pat],
            ).fetchall()
            assert len(rows) <= 1, f"{org} ({pat}) 최신 판본 분할 잔존: {rows}"


def test_r02_spaced_untitled_article_parsing() -> None:
    """R02: 괄호 제목 없이 공백 뒤 본문이 이어지는 조항을 파싱하되 본문 참조는 제외한다."""
    md = (
        "제11조(적용범위) 이 지침은 국가대표 선수에게 적용한다.\n\n"
        "제12조 이 규정에서 정하지 아니한 사항은 대한체육회 규정에 따른다.\n"
        "제12조에 의한다.\n"
        "제12조 1항에 따라 처리한다.\n"
        "제12조 및 제13조를 준용한다.\n\n"
        "제13조(시행일) 이 지침은 승인일로부터 시행한다.\n"
    )
    chunks = chunk_regulation_blocks([(md, False)])
    nums = [c.article_num for c in chunks]
    assert nums == ["제11조", "제12조", "제13조"]
    art12 = next(c for c in chunks if c.article_num == "제12조")
    assert "이 규정에서 정하지 아니한 사항" in art12.content


def test_r02_badminton_article_12_in_db() -> None:
    """R02: 대한배드민턴협회 국가대표운영지침 제12조가 DB에서 정상 조회된다."""
    if not DEFAULT_DB_PATH.exists():
        pytest.skip("sports_rules.db 없음")
    res = svc_get_exact_article(
        org_name="대한배드민턴협회",
        doc_type="국가대표운영지침",
        article_num="제12조",
    )
    assert not res.is_error, f"제12조 조회 실패: {res.text}"
    assert "제12조" in res.text


def test_r03_duplicate_heading_stub_dedup_unit() -> None:
    """R03: 동일 번호의 짧은 1줄 표제 중복 행은 1건으로 정리된다."""
    chunks = [
        ParsedChunk(chunk_type="article", chapter="", article_num="Rule 1.3", article_title="THE EVENTS", content="1.3 THE EVENTS", has_table=False),
        ParsedChunk(chunk_type="article", chapter="", article_num="Rule 1.3", article_title="THE EVENTS", content="1.3 THE EVENTS", has_table=False),
        ParsedChunk(chunk_type="article", chapter="", article_num="Rule 1.3.1", article_title="Modern Pentathlon", content="1.3.1 Modern Pentathlon consists of five disciplines.", has_table=False),
    ]
    cleaned = _drop_header_only_duplicate_stubs(chunks)
    rule_1_3 = [c for c in cleaned if c.article_num == "Rule 1.3"]
    assert len(rule_1_3) == 1


def test_r03_uipm_rule_1_3_guides_children_in_db() -> None:
    """R03: UIPM Rule 1.3 조회 시 중복 스텁 없이 하위 세부 조항 안내가 제공된다."""
    if not DEFAULT_DB_PATH.exists():
        pytest.skip("sports_rules.db 없음")
    res = svc_get_exact_article(
        org_name="국제근대5종연맹(UIPM)",
        doc_type="CompetitionRulesAndEquipmentRegulations",
        article_num="Rule 1.3",
    )
    assert not res.is_error, res.text
    assert res.text.count("## [국제근대5종연맹(UIPM)]") == 1
    assert "하위 세부 조항" in res.text
    assert "Rule 1.3.1" in res.text
    assert ">>> 다음: get_exact_article(" in res.text


def test_r04_non_regulation_material_filtered() -> None:
    """R04: 필기교재·설명자료·교육자료·사례집은 조항 수가 많아도 비규정으로 제외되고, 실제 규정은 유지된다."""
    assert is_non_regulation_doc("지도자_필기교재", article_count=120) is True
    assert is_non_regulation_doc("규정_설명자료", article_count=80) is True
    assert is_non_regulation_doc("심판_교육자료", article_count=60) is True
    assert is_non_regulation_doc("징계_사례집", article_count=50) is True
    assert is_non_regulation_doc("지도자강습회에관한규정", article_count=12) is False

    if DEFAULT_DB_PATH.exists():
        with sqlite3.connect(DEFAULT_DB_PATH) as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM regulations WHERE doc_type LIKE '%필기교재%'"
            ).fetchone()[0]
            assert cnt == 0, f"필기교재가 DB에 잔존: {cnt}건"


def test_r05_eval_harness_rejects_poisoned_citation(monkeypatch: pytest.MonkeyPatch) -> None:
    """R05: 평가 하네스가 조작된 판본·evidence_id·본문을 DB 교차 검증으로 실패 처리한다."""
    if not DEFAULT_DB_PATH.exists():
        pytest.skip("sports_rules.db 없음")
    orig_call_tool = mcp_server.mcp.call_tool

    async def poisoned_call_tool(name: str, arguments: dict[str, Any]) -> Any:
        if name == "get_exact_article" and str(arguments.get("article_num", "")) in {"28", "제28조"}:
            fake_text = (
                "## [대한체육회] 스포츠공정위원회규정 (19990101) - 제28조(조작됨) [evidence_id: 0000000000000000]\n"
                "<data>\n제28조(조작) 이것은 DB에 없는 가짜 본문입니다.\n</data>"
            )
            return SimpleNamespace(
                content=[SimpleNamespace(text=fake_text)],
                is_error=False,
            )
        return await orig_call_tool(name, arguments)

    monkeypatch.setattr(mcp_server.mcp, "call_tool", poisoned_call_tool)
    report = asyncio.run(eval_harness.run_deterministic_eval())
    target = next(c for c in report["eval"]["cases"] if c["id"] == "chain_03_alias_org_and_doc")
    assert target["passed"] is False
    assert target["db_verified"] is False


def test_r06_case_insensitive_doc_type_lookup() -> None:
    """R06: 영문 대소문자가 다른 규정명 입력도 get_exact_article에서 정상 일치한다."""
    assert _match_doc_type_tier("k3k4리그규정", "K3K4리그규정") == 0
    assert _match_doc_type_tier("lawsofthegame", "LawsOfTheGame") == 0
    if not DEFAULT_DB_PATH.exists():
        pytest.skip("sports_rules.db 없음")
    res = svc_get_exact_article(
        org_name="대한축구협회",
        doc_type="k3k4리그규정",
        article_num="제1조",
    )
    assert not res.is_error, f"소문자 규정명 조회 실패: {res.text}"
    assert "제1조" in res.text


def test_r07_list_followup_hint_is_executable() -> None:
    """R07: list_available_regulations의 >>> 다음: 안내 호출이 플레이스홀더 없이 즉시 실행 성공한다."""
    if not DEFAULT_DB_PATH.exists():
        pytest.skip("sports_rules.db 없음")
    first = svc_list_available_regulations(org_name="대한체육회")
    assert not first.is_error
    assert '"핵심키워드"' not in first.text
    tool_name, kwargs = _parse_first_hint_call(first.text)
    assert tool_name == "search_regulations"
    second = svc_search_regulations(**kwargs)
    assert not second.is_error, f"안내 호출 재실행 실패({kwargs}): {second.text}"
