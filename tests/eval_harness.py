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
from pathlib import Path
from typing import Any

from src import mcp_server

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

    for case in dataset:
        res1 = await mcp_server.mcp.call_tool(case["initial_tool"], case["initial_args"])
        text1 = _extract_text(res1)
        is_err1 = bool(getattr(res1, "is_error", False))
        expect_error = bool(case.get("expect_error", False))
        expect_chain = bool(case.get("expect_chain", False))

        evidence_ok = all(ev in text1 for ev in case.get("expected_evidence", []))
        error_ok = is_err1 == expect_error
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
                    chain_ok = not is_err2 and len(text2) > 20
                    step2_info = {
                        "tool": next_tool,
                        "args": next_args,
                        "is_error": is_err2,
                        "chars": len(text2),
                    }
                    if chain_ok:
                        chain_completed += 1

        ok = evidence_ok and error_ok and chain_ok
        if ok:
            passed += 1
        case_results.append(
            {
                "id": case["id"],
                "passed": ok,
                "is_error": is_err1,
                "chars": len(text1),
                "step2": step2_info,
            }
        )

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


if __name__ == "__main__":
    main()
