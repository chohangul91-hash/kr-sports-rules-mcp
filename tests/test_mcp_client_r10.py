"""PR 6 (R10) 실제 MCP HTTP 클라이언트 계약 테스트: 4개 도구의 isError·크기·evidence_id 검증."""

from __future__ import annotations

import json
import re
from typing import Any

from starlette.testclient import TestClient

from src.mcp_server import create_http_app


def _parse_mcp_response(resp: Any) -> dict[str, Any]:
    ct = resp.headers.get("content-type", "")
    if "application/json" in ct:
        return resp.json()
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                return json.loads(payload)
    raise AssertionError(f"MCP 응답을 파싱할 수 없습니다: status={resp.status_code}, body={resp.text[:300]}")


def test_r10_real_mcp_http_client_all_four_tools() -> None:
    """실제 Streamable HTTP MCP 엔드포인트에서 4개 도구의 계약(isError·크기·evidence_id)을 검증한다."""
    app = create_http_app(
        transport="streamable-http",
        host="0.0.0.0",
        stateless_http=True,
        auth_token="",
        rate_limit_rpm=0,
    )
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        h = client.get("/health")
        assert h.status_code == 200
        hjson = h.json()
        assert hjson["status"] == "ok" and hjson.get("fts_ok") is True

        r_list = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert r_list.status_code == 200
        tools = _parse_mcp_response(r_list)["result"]["tools"]
        names = {t["name"] for t in tools}
        assert names == {
            "list_available_regulations",
            "search_regulations",
            "get_exact_article",
            "compare_provisions",
        }

        def call_tool(req_id: int, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
            r = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            assert r.status_code == 200
            res = _parse_mcp_response(r)["result"]
            text = "\n".join(c.get("text", "") for c in res.get("content", []))
            return bool(res.get("isError")), text

        # 1) list_available_regulations
        is_err, txt = call_tool(2, "list_available_regulations", {})
        assert is_err is False and len(txt) < 7000 and "대한체육회" in txt

        # 2) search_regulations -> evidence_id 추출
        is_err, txt = call_tool(
            3,
            "search_regulations",
            {"query": "선수 교체", "org_name": "대한장애인볼링협회", "limit": 1},
        )
        assert is_err is False
        m_ev = re.search(r"\[evidence_id:\s*([0-9a-f]{16})\]", txt)
        assert m_ev is not None, f"evidence_id 누락: {txt[:300]}"
        ev_id = m_ev.group(1)

        # 3) get_exact_article(evidence_id=...)
        is_err, txt = call_tool(4, "get_exact_article", {"evidence_id": ev_id, "around": "선수 교체"})
        assert is_err is False and ev_id in txt and "11" in txt

        # 4) compare_provisions + 오류 케이스(isError=True)
        is_err, txt = call_tool(
            5,
            "compare_provisions",
            {"topic": "징계", "org_list": ["대한체육회", "대한검도회"]},
        )
        assert is_err is False and "[evidence_id:" in txt

        is_err, txt = call_tool(6, "compare_provisions", {"topic": "징계", "org_list": [""]})
        assert is_err is True and "[INVALID_INPUT]" in txt
