# sports-rules-mcp 원격 서버 연동 및 배포 가이드

국내 89개 체육·장애인체육 종목단체(대한체육회·대한장애인체육회 포함) 및 국제연맹·기구 59곳(패럴림픽·장애인 국제연맹·WADA 포함) 공식 규정집을 SQLite FTS5 DB로 제공하는 원격 MCP 서버(`streamable-http` / `sse` / `stdio`)입니다.

## 적재 현황
- 대상 단체: 국내 체육단체 68개 + 국내 장애인체육단체 21개 + 국제연맹·기구 59곳 (총 148개)
- 적재 규정: 2,345건 (최신 규정 2,236건)
- 총 청크: 79,577개 (조항 67,509개 · 별표 1,334개 · 표 포함 청크 3,466개)

## 1. 로컬 HTTP 서버 실행 및 헬스체크

```bash
chmod +x deploy/run_local_server.sh
./deploy/run_local_server.sh
```

- MCP 엔드포인트: `http://localhost:8000/mcp` (`streamable-http`)
- 헬스체크: `GET http://localhost:8000/health`
- 선택적 Bearer 인증: `MCP_AUTH_TOKEN` 환경변수 설정 시 `/health`를 제외한 모든 요청에 `Authorization: Bearer <토큰>` 헤더 필요

## 2. 클라이언트 연동 설정 파일

- `deploy/clients/claude_desktop_stdio.json`: 로컬 macOS 앱 `stdio` 방식 연결용
- `deploy/clients/claude_desktop_remote.json`: 원격 HTTPS 배포 서버 연결용(`mcp-remote` 브리지)
- `deploy/clients/ide_http.json`: Streamable HTTP를 직접 지원하는 IDE/클라이언트 연결용

## 3. 클라우드 배포 옵션

- **Docker / VPS**: `Dockerfile`, `.dockerignore`, `docker-compose.yml`, `requirements-server.txt` 준비 완료 (`docker compose up -d --build`)
- **Fly.io**: `fly.toml` (도쿄 `nrt` 리전, `/health` 헬스체크, 512MB RAM)
- **Render**: `render.yaml` (Docker 블루프린트, `/health` 헬스체크 및 경량 호출 텔레메트리 제공 — 무료 플랜 15분 유휴 슬립 완화가 필요하면 외부 업타임 모니터로 `GET /health`를 10~14분 간격으로 호출)
- **Google Cloud Run**: `Dockerfile` 기반 배포 (`PORT` 환경변수 및 `MCP_STATELESS_HTTP=true` 자동 지원)

> `db/sports_rules.db` 용량이 약 156MB(압축본 `db/sports_rules.db.gz` 약 57MB)이므로 Git 저장소에는 압축본을 관리하거나 Git LFS / GitHub Releases / 외부 스토리지(S3/GCS/R2) 연동 구성을 권장합니다.

## 4. 검증 및 자동 동기화

```bash
.venv/bin/python gates/project_gate.py
.venv/bin/pytest -v
.venv/bin/python -m tests.eval_harness
```

매주 월요일 06:00 KST 자동 동기화는 `.github/workflows/sync_regulations.yml`에 구성되어 있습니다.
