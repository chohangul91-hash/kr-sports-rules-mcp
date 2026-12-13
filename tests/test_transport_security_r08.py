"""PR 7 (R08) 실패 우선 테스트: 로컬 127.0.0.1 기본 바인딩, X-Forwarded-For 신뢰 제한, 크롤러 TLS 기본 검증."""

from __future__ import annotations

import inspect
from typing import Any

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from src.mcp_server import _RateLimitASGI, create_http_app


async def _ok_endpoint(_request: Any) -> JSONResponse:
    return JSONResponse({"ok": True})


_dummy_app = Starlette(routes=[Route("/mcp", _ok_endpoint)])


def test_r08_default_host_is_loopback() -> None:
    """로컬 실행 기본 바인딩은 0.0.0.0이 아닌 127.0.0.1이어야 한다."""
    sig = inspect.signature(create_http_app)
    assert sig.parameters["host"].default == "127.0.0.1"


def test_r08_rate_limit_ignores_spoofed_xff_without_trusted_proxy(monkeypatch) -> None:
    """신뢰 프록시 설정이 없으면 X-Forwarded-For 헤더를 바꿔도 레이트 리밋을 우회할 수 없어야 한다."""
    monkeypatch.delenv("MCP_TRUST_PROXY", raising=False)
    monkeypatch.delenv("MCP_TRUSTED_PROXY_IPS", raising=False)

    app = _RateLimitASGI(_dummy_app, rpm=2)
    with TestClient(app) as client:
        assert client.get("/mcp", headers={"X-Forwarded-For": "1.1.1.1"}).status_code == 200
        assert client.get("/mcp", headers={"X-Forwarded-For": "2.2.2.2"}).status_code == 200
        # 3번째 요청은 XFF를 바꿔도 같은 peer IP(testclient)이므로 429 차단되어야 함
        assert client.get("/mcp", headers={"X-Forwarded-For": "3.3.3.3"}).status_code == 429


def test_r08_rate_limit_honors_xff_when_trust_proxy_enabled(monkeypatch) -> None:
    """MCP_TRUST_PROXY=true(클라우드 리버스 프록시 뒤)에서는 X-Forwarded-For 기반 IP 분리가 동작해야 한다."""
    monkeypatch.setenv("MCP_TRUST_PROXY", "true")
    monkeypatch.delenv("MCP_TRUSTED_PROXY_IPS", raising=False)

    app = _RateLimitASGI(_dummy_app, rpm=1)
    with TestClient(app) as client:
        assert client.get("/mcp", headers={"X-Forwarded-For": "10.0.0.1"}).status_code == 200
        assert client.get("/mcp", headers={"X-Forwarded-For": "10.0.0.2"}).status_code == 200
        assert client.get("/mcp", headers={"X-Forwarded-For": "10.0.0.1"}).status_code == 429


def test_r08_crawler_tls_verify_default_true_with_per_source_override() -> None:
    """크롤러 TLS 검증은 기본 True이며 소스별 verify_tls=False 예외만 허용해야 한다."""
    from src.crawler import _resolve_source_tls_verify

    assert _resolve_source_tls_verify({"org_name": "테스트협회"}) is True
    assert _resolve_source_tls_verify({"org_name": "예외협회", "verify_tls": False}) is False
    assert _resolve_source_tls_verify({"org_name": "정상협회", "verify_tls": True}) is True
