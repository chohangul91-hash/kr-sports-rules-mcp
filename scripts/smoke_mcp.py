#!/usr/bin/env python3
"""배포 후 스모크 테스트: /health와 MCP tools/list가 실제로 응답하는지 검증한다.

표준 라이브러리만 사용한다(배포 job에서 서드파티 설치 없이 실행하기 위함).

사용법:
    python3 scripts/smoke_mcp.py [BASE_URL] [--timeout SECONDS]

- BASE_URL 기본값: https://kr-sports-rules-mcp.onrender.com
- 콜드스타트·배포 대기를 고려해 --timeout(기본 180초)까지 재시도한다.
- 환경변수 SMOKE_EXPECT_LATEST / SMOKE_EXPECT_CHUNKS가 있으면 /health의
  latest_regulations / chunks가 그 값과 일치할 때까지 기다린다.
  (배포 훅 직후 옛 인스턴스가 응답해 통과해 버리는 것을 막는다.)
- MCP_AUTH_TOKEN이 설정돼 있으면 Bearer 토큰으로 보낸다. 로그에는 출력하지 않는다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "https://kr-sports-rules-mcp.onrender.com"
PROTOCOL_VERSION = "2025-06-18"


def _request(
    method: str,
    url: str,
    *,
    payload: dict | None = None,
    session_id: str | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict, str]:
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }
    token = os.environ.get("MCP_AUTH_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, dict(resp.headers), body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        return exc.code, dict(exc.headers or {}), body


def _parse_jsonrpc(body: str) -> dict:
    """JSON 응답과 SSE(text/event-stream) 응답을 모두 처리한다."""
    body = body.strip()
    if not body:
        return {}
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        pass
    result: dict = {}
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            chunk = line[len("data:") :].strip()
            if chunk and chunk != "[DONE]":
                try:
                    result = json.loads(chunk)
                except json.JSONDecodeError:
                    continue
    return result


def _check_health(base: str, expect_latest: int | None, expect_chunks: int | None) -> str | None:
    """성공하면 None, 실패하면 사유 문자열을 반환한다."""
    status, _headers, body = _request("GET", f"{base}/health")
    if status != 200:
        return f"/health HTTP {status}"
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return "/health 응답이 JSON이 아님"
    if payload.get("status") != "ok":
        return f"/health status={payload.get('status')!r}"
    if expect_latest is not None and payload.get("latest_regulations") != expect_latest:
        return (
            f"latest_regulations={payload.get('latest_regulations')} "
            f"(기대 {expect_latest}, 새 배포 반영 대기 중)"
        )
    if expect_chunks is not None and payload.get("chunks") != expect_chunks:
        return f"chunks={payload.get('chunks')} (기대 {expect_chunks}, 새 배포 반영 대기 중)"
    print(
        "health ok: "
        f"orgs={payload.get('orgs')} regulations={payload.get('regulations')} "
        f"latest={payload.get('latest_regulations')} chunks={payload.get('chunks')} "
        f"db_built_at={payload.get('db_built_at')}"
    )
    return None


def _check_tools(base: str) -> str | None:
    """MCP initialize → notifications/initialized → tools/list 순서로 검증한다."""
    status, headers, body = _request(
        "POST",
        f"{base}/mcp",
        payload={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "smoke_mcp", "version": "1.0"},
            },
        },
    )
    if status != 200:
        return f"initialize HTTP {status}"
    init = _parse_jsonrpc(body)
    if "result" not in init:
        return f"initialize 응답에 result 없음: {str(init)[:200]}"
    session_id = headers.get("Mcp-Session-Id") or headers.get("mcp-session-id")

    # 알림은 응답 본문이 없어도 된다(202 등). 실패해도 tools/list로 최종 판정한다.
    _request(
        "POST",
        f"{base}/mcp",
        payload={"jsonrpc": "2.0", "method": "notifications/initialized"},
        session_id=session_id,
    )

    status, _headers, body = _request(
        "POST",
        f"{base}/mcp",
        payload={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        session_id=session_id,
    )
    if status != 200:
        return f"tools/list HTTP {status}"
    listing = _parse_jsonrpc(body)
    tools = (listing.get("result") or {}).get("tools") or []
    if not tools:
        return f"tools/list가 비어 있음: {str(listing)[:200]}"
    names = [t.get("name", "?") for t in tools]
    print(f"tools/list ok: {len(names)}개 도구 {names}")
    return None


def _env_int(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    if not raw.isdigit():
        print(f"::error::{name}가 숫자가 아닙니다.", file=sys.stderr)
        sys.exit(2)
    return int(raw)


def main() -> int:
    parser = argparse.ArgumentParser(description="MCP 서버 배포 후 스모크 테스트")
    parser.add_argument("base_url", nargs="?", default=DEFAULT_BASE_URL)
    parser.add_argument("--timeout", type=float, default=180.0, help="재시도 총 시간(초)")
    parser.add_argument("--interval", type=float, default=10.0, help="재시도 간격(초)")
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    expect_latest = _env_int("SMOKE_EXPECT_LATEST")
    expect_chunks = _env_int("SMOKE_EXPECT_CHUNKS")
    deadline = time.monotonic() + args.timeout
    attempt = 0
    last_reason = "시도 없음"
    while True:
        attempt += 1
        try:
            reason = _check_health(base, expect_latest, expect_chunks)
            if reason is None:
                reason = _check_tools(base)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            reason = f"연결 실패: {exc}"
        if reason is None:
            print(f"smoke ok ({attempt}번째 시도, {base})")
            return 0
        last_reason = reason
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        print(f"[{attempt}] 아직 아님: {reason} — {min(args.interval, remaining):.0f}초 후 재시도")
        time.sleep(min(args.interval, remaining))
    print(f"::error::스모크 테스트 실패 ({base}): {last_reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
