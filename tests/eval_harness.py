"""서버를 띄우지 않는 MCP 도구 설계·체이닝 평가 하네스 (『올라마에서도 돌아야 진짜 MCP』 4장·7장).

기능:
1. `mcp.list_tools()` 기준 도구 정의 크기(전체 전송량 vs 모델 가시 크기) 및 스키마 계약 측정
2. 대표 호출 응답 길이(토큰 절감) 측정
3. `tests/eval_dataset.json` 기준 결정론적 툴 체이닝 완주율 검증
   (1단계 도구 출력의 `>>> 다음:` 안내를 기계 파싱해 2단계 도구를 실제 호출)
4. `--ollama-model` 옵션 지정 시 로컬 Ollama 모델 대상 실전 함수 호출 평가 지원
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from src import mcp_server, rules_service

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATASET = BASE_DIR / "tests" / "eval_dataset.json"

HINT_CALL_START_RE = re.compile(r">>> 다음:\s*([a-zA-Z_][a-zA-Z0-9_]*)\(")


def _extract_balanced_args(text: str, start_idx: int) -> str | None:
    """따옴표 내부 괄호를 무시하고 여는 괄호 직후부터 대응되는 닫는 괄호 직전까지 추출합니다."""
    depth = 1
    in_quote: str | None = None
    escape = False
    for idx in range(start_idx, len(text)):
        ch = text[idx]
        if escape:
            escape = False
            continue
        if in_quote:
            if ch == "\\":
                escape = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[start_idx:idx]
    return None


def parse_first_hint_call(text: str) -> tuple[str, dict[str, Any]] | None:
    """도구 출력의 `>>> 다음: tool_name(k="v", ...)` 안내를 파싱해 (도구명, 인자 dict)로 반환합니다."""
    m = HINT_CALL_START_RE.search(text)
    if not m:
        return None
    tool_name = m.group(1)
    args_src = _extract_balanced_args(text, m.end())
    if args_src is None:
        return None
    args_src = args_src.strip()
    if not args_src:
        return tool_name, {}
    try:
        call_node = ast.parse(f"_f({args_src})", mode="eval").body
        if not isinstance(call_node, ast.Call):
            return None
        kwargs: dict[str, Any] = {}
        for kw in call_node.keywords:
            if kw.arg is not None:
                kwargs[kw.arg] = ast.literal_eval(kw.value)
        return tool_name, kwargs
    except (SyntaxError, ValueError):
        return None


def _extract_text(call_result: Any) -> str:
    parts = [getattr(c, "text", str(c)) for c in getattr(call_result, "content", [])]
    return "\n".join(parts)


_STEP1_HEADER_RE = re.compile(
    r"^### (?:\d+\.\s+)?\[(?P<org>[^\]]+)\]\s+(?P<doc>.+?)\s+\((?P<date>\d{8})\)\s+-\s+(?P<num>.+?)(?:\s+\[evidence_id:\s*(?P<ev>[0-9a-f]{16})\])?\s*$",
    re.MULTILINE,
)
_STEP2_HEADER_RE = re.compile(
    r"^## \[(?P<org>[^\]]+)\]\s+(?P<doc>.+?)\s+\((?P<date>\d{8})\)\s+-\s+(?P<num>.+?)(?:\s+\[evidence_id:\s*(?P<ev>[0-9a-f]{16})\])?\s*$",
    re.MULTILINE,
)
_DATA_BLOCK_RE = re.compile(r"<data>\n(.*?)\n</data>", re.DOTALL)


def _normalize_eval_article_num(raw_num: str) -> str:
    """헤더의 '제1조(목적)' / '[별표 2](기준)' / 'Article 1 (Purpose)'에서 조항 번호 본체만 추출합니다."""
    s = (raw_num or "").strip()
    if s.startswith("["):
        m_br = re.match(r"^(\[[^\]]+\])", s)
        return m_br.group(1).strip().lower() if m_br else s.lower()
    m = re.match(r"^([^(\[]+?)(?:\s*\(.*\))?$", s)
    return (m.group(1) if m else s).strip().lower()


def _extract_first_citation_from_step1(text: str, target_ev_id: str | None = None) -> dict[str, str] | None:
    """1단계 검색·비교 응답에서 첫 결과(또는 target_ev_id 일치 결과)의 메타와 <data> 스니펫을 추출합니다."""
    matches = list(_STEP1_HEADER_RE.finditer(text))
    if not matches:
        return None
    chosen = matches[0]
    if target_ev_id:
        for m in matches:
            if m.group("ev") == target_ev_id:
                chosen = m
                break
    end_pos = len(text)
    for m in matches:
        if m.start() > chosen.start():
            end_pos = m.start()
            break
    section = text[chosen.end():end_pos]
    dm = _DATA_BLOCK_RE.search(section)
    snippet = dm.group(1).strip() if dm else ""
    return {
        "org": chosen.group("org"),
        "doc": chosen.group("doc"),
        "date": chosen.group("date"),
        "num": _normalize_eval_article_num(chosen.group("num")),
        "evidence_id": chosen.group("ev") or "",
        "snippet": snippet,
    }


def _verify_step2_citation(step1_text: str, step2_text: str, next_tool: str, next_args: dict[str, Any]) -> bool:
    """1단계 응답과 2단계 도구 응답의 단체·규정명·조항번호·시행일·evidence_id·본문 일치를 검증합니다 (R10)."""
    if next_tool == "list_available_regulations":
        has_reg_entries = ("- " in step2_text and "시행일:" in step2_text) or (
            "건의 규정이 등록되어 있습니다" in step2_text
        )
        if not has_reg_entries:
            return False
        req_org = str(next_args.get("org_name") or "").strip()
        if req_org and req_org not in step2_text:
            return False
        return True
    if next_tool != "get_exact_article":
        return False
    step1_cit = _extract_first_citation_from_step1(step1_text, target_ev_id=next_args.get("evidence_id"))
    if step1_cit is None:
        return False
    m2 = _STEP2_HEADER_RE.search(step2_text)
    if not m2:
        return False
    if m2.group("org") != step1_cit["org"]:
        return False
    if m2.group("doc") != step1_cit["doc"]:
        return False
    if m2.group("date") != step1_cit["date"]:
        return False
    if _normalize_eval_article_num(m2.group("num")) != step1_cit["num"]:
        return False
    if step1_cit["evidence_id"] and m2.group("ev") != step1_cit["evidence_id"]:
        return False
    data2_blocks = _DATA_BLOCK_RE.findall(step2_text)
    if not data2_blocks:
        return False
    body2 = "\n".join(data2_blocks)
    # 1단계 스니펫의 모든 비공백 구간이 2단계 본문에 순서대로 원문 일치하는지 검증 (R07)
    if not _verify_body_segments_match(step1_cit["snippet"], body2, exact_match=False):
        return False
    return True


_TRUNC_MARKER_RE = re.compile(r"\.{3}\([^)\n]*생략[^)\n]*\)\.{0,3}")


def _sanitize_for_eval(text: str) -> str:
    """wrap_external_data가 <data> 내부에 적용하는 이스케이프 규칙을 동일하게 반영합니다."""
    sanitized = (text or "").replace(rules_service.HINT_PREFIX, "[다음]")
    return sanitized.replace("</data>", "&lt;/data&gt;").replace("<data>", "&lt;data&gt;")


def _verify_body_segments_match(raw_snippet: str, reference_text: str, *, exact_match: bool) -> bool:
    """응답 본문이 참조 원문과 정확히 일치하거나, 생략 표지로 분할된 모든 구간이 순서대로 원문 포함되는지 검증합니다 (R07)."""
    snippet = (raw_snippet or "").strip()
    ref_clean = _sanitize_for_eval(reference_text or "").strip()
    if not snippet:
        return not ref_clean
    has_trunc = (
        snippet.startswith("...")
        or snippet.endswith("...")
        or bool(_TRUNC_MARKER_RE.search(snippet))
    )
    if exact_match and not has_trunc:
        return snippet == ref_clean
    trimmed = snippet
    if trimmed.startswith("..."):
        trimmed = trimmed[3:]
    if trimmed.endswith("...") and not _TRUNC_MARKER_RE.search(trimmed[-20:]):
        trimmed = trimmed[:-3]
    parts = [p.strip() for p in _TRUNC_MARKER_RE.split(trimmed) if p.strip()]
    if not parts:
        return False
    pos = 0
    for part in parts:
        found = ref_clean.find(part, pos)
        if found < 0:
            return False
        pos = found + len(part)
    return True


def _verify_citations_against_db(
    text: str,
    tool_name: str,
    args: dict[str, Any],
    conn: sqlite3.Connection,
    *,
    require_latest_override: bool | None = None,
) -> bool:
    """도구 응답의 evidence_id·단체·규정명·시행일·최신 판본·전체 본문을 실제 SQLite DB와 교차 검증합니다 (R05/R07)."""
    if tool_name not in {"get_exact_article", "search_regulations", "compare_provisions"}:
        return True
    header_re = _STEP2_HEADER_RE if tool_name == "get_exact_article" else _STEP1_HEADER_RE
    matches = list(header_re.finditer(text))
    if not matches:
        return tool_name != "get_exact_article"

    if require_latest_override is not None:
        require_latest = require_latest_override
    else:
        require_latest = bool(args.get("only_latest", True)) and not bool(args.get("evidence_id"))

    latest_overrides: tuple[frozenset[int], frozenset[int]] | None = None
    if require_latest:
        ref_date = rules_service._today_kst_yyyymmdd(args.get("as_of"))
        db_ver = rules_service._db_fingerprint(rules_service.get_db_path())
        row_conn = conn
        prev_factory = row_conn.row_factory
        row_conn.row_factory = sqlite3.Row
        try:
            latest_overrides = rules_service._get_dynamic_latest_overrides(row_conn, db_ver, ref_date)
        finally:
            row_conn.row_factory = prev_factory

    for idx, m in enumerate(matches):
        ev_id = (m.group("ev") or "").strip()
        if not ev_id:
            return False
        row = conn.execute(
            """
            SELECT a.regulation_id, a.org_name, a.doc_type, a.effective_date, a.article_num,
                   a.is_latest, r.is_latest, a.content
            FROM articles a
            JOIN regulations r ON r.id = a.regulation_id
            WHERE a.evidence_id = ?
            """,
            [ev_id],
        ).fetchone()
        if row is None:
            return False
        reg_id, db_org, db_doc, db_date, db_num, db_art_latest, db_reg_latest, db_content = row
        if db_org != m.group("org") or db_doc != m.group("doc") or db_date != m.group("date"):
            return False
        if _normalize_eval_article_num(db_num) != _normalize_eval_article_num(m.group("num")):
            return False
        if int(db_art_latest) != int(db_reg_latest):
            return False
        if require_latest:
            if not rules_service._is_reg_latest(db_art_latest, int(reg_id), latest_overrides):
                return False

        end_pos = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        section = text[m.end():end_pos]
        dm = _DATA_BLOCK_RE.search(section)
        if not dm:
            return False
        raw_snippet = dm.group(1).strip()
        # get_exact_article에서 생략/분할 표시가 없는 응답은 원문 전체 일치, 그 외는 분할된 모든 구간을 순서대로 전수 검증
        is_ranged_exact = tool_name == "get_exact_article" and "(구간 " in section
        exact_check = (tool_name == "get_exact_article") and (not is_ranged_exact)
        if not _verify_body_segments_match(raw_snippet, db_content, exact_match=exact_check):
            return False
    return True


async def run_deterministic_eval(dataset_path: Path = DEFAULT_DATASET) -> dict[str, Any]:
    """MCPServer를 직접 호출해 스키마 크기, 응답 크기, 체이닝 완주율을 측정합니다."""
    tools = await mcp_server.mcp.list_tools()
    dumped = [t.model_dump(by_alias=True, exclude_none=True) for t in tools]
    raw_json = json.dumps(dumped, ensure_ascii=False)
    model_visible = json.dumps(
        [{"name": d["name"], "description": d.get("description", ""), "inputSchema": d.get("inputSchema", {})} for d in dumped],
        ensure_ascii=False,
    )

    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    case_results: list[dict[str, Any]] = []
    passed = 0
    chain_total = 0
    chain_completed = 0

    db_path = rules_service.get_db_path()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        for case in dataset:
            res1 = await mcp_server.mcp.call_tool(case["initial_tool"], case["initial_args"])
            text1 = _extract_text(res1)
            is_err1 = bool(getattr(res1, "is_error", False))
            expect_error = bool(case.get("expect_error", False))
            expect_chain = bool(case.get("expect_chain", False))

            evidence_ok = all(ev in text1 for ev in case.get("expected_evidence", []))
            error_ok = is_err1 == expect_error
            db_ok1 = True if (expect_error or is_err1) else _verify_citations_against_db(
                text1, case["initial_tool"], case["initial_args"], conn
            )
            chain_ok = True
            step2_info: dict[str, Any] | None = None

            if expect_chain:
                chain_total += 1
                parsed = parse_first_hint_call(text1)
                if parsed is None:
                    chain_ok = False
                else:
                    next_tool, next_args = parsed
                    expected_next = case.get("expected_next_tool")
                    if expected_next and next_tool != expected_next:
                        chain_ok = False
                    else:
                        res2 = await mcp_server.mcp.call_tool(next_tool, next_args)
                        text2 = _extract_text(res2)
                        is_err2 = bool(getattr(res2, "is_error", False))
                        step1_only_latest = bool(case["initial_args"].get("only_latest", True))
                        citation_ok = (
                            (not is_err2)
                            and _verify_step2_citation(text1, text2, next_tool, next_args)
                            and _verify_citations_against_db(
                                text2,
                                next_tool,
                                next_args,
                                conn,
                                require_latest_override=step1_only_latest,
                            )
                        )
                        chain_ok = citation_ok
                        step2_info = {
                            "tool": next_tool,
                            "args": next_args,
                            "is_error": is_err2,
                            "citation_ok": citation_ok,
                            "chars": len(text2),
                        }
                        if chain_ok:
                            chain_completed += 1

            ok = evidence_ok and error_ok and db_ok1 and chain_ok
            if ok:
                passed += 1
            case_results.append(
                {
                    "id": case["id"],
                    "passed": ok,
                    "is_error": is_err1,
                    "db_verified": db_ok1,
                    "chars": len(text1),
                    "step2": step2_info,
                }
            )
    finally:
        conn.close()

    # 대표 응답 크기 측정
    r_list = _extract_text(await mcp_server.mcp.call_tool("list_available_regulations", {}))
    r_list_org = _extract_text(
        await mcp_server.mcp.call_tool("list_available_regulations", {"org_name": "대한체육회"})
    )
    r_search = _extract_text(
        await mcp_server.mcp.call_tool("search_regulations", {"query": "징계", "limit": 5})
    )
    r_exact = _extract_text(
        await mcp_server.mcp.call_tool(
            "get_exact_article",
            {"org_name": "대한검도회", "doc_type": "스포츠공정위원회규정", "article_num": "별표 2"},
        )
    )

    return {
        "schema": {
            "tools_count": len(tools),
            "raw_list_tools_bytes": len(raw_json.encode("utf-8")),
            "model_visible_bytes": len(model_visible.encode("utf-8")),
            "model_visible_chars": len(model_visible),
        },
        "response_chars": {
            "list_summary": len(r_list),
            "list_org_ksoc": len(r_list_org),
            "search_limit5": len(r_search),
            "exact_annex2": len(r_exact),
        },
        "eval": {
            "total": len(dataset),
            "passed": passed,
            "chain_total": chain_total,
            "chain_completed": chain_completed,
            "cases": case_results,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="sports-rules-mcp 평가 하네스")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    args = parser.parse_args()
    report = asyncio.run(run_deterministic_eval(args.dataset))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    ev = report["eval"]
    if ev["passed"] != ev["total"] or ev["chain_completed"] != ev["chain_total"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
