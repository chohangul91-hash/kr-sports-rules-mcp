# sports-rules-mcp 원격 서버 연동 및 배포 가이드

국내 중앙·공공 체육·장애인체육·반도핑 단체 94곳(국민체육진흥공단·대한체육회·대한장애인체육회·스포츠윤리센터·한국도핑방지위원회 포함), 시·도체육회·장애인체육회·종목단체 71곳, 국제연맹·기구 59곳(패럴림픽·장애인 국제연맹·WADA 포함) 공식 규정집을 SQLite FTS5 DB로 제공하는 원격 MCP 서버(`streamable-http` / `sse` / `stdio`)입니다.

## 적재 현황
- 대상 단체: 국내 중앙·공공 73개 + 국내 장애인체육 21개 + 시·도체육회 17개 + 시·도장애인체육회 17개 + 시·도 종목단체 37개 + 국제연맹·기구 59곳 (총 224개)
- 적재 규정: 4,348건 (최신 규정 4,049건)
- 총 청크: 189,625개 (조항 160,839개 · 별표 3,613개 · 표 포함 청크 8,963개)

## 1. 로컬 HTTP 서버 실행 및 헬스체크

```bash
chmod +x deploy/run_local_server.sh
./deploy/run_local_server.sh
```

- 기본 바인딩: `127.0.0.1:8000` (외부 노출 필요 시 `MCP_HOST=0.0.0.0` 명시)
- MCP 엔드포인트: `http://localhost:8000/mcp` (`streamable-http`)
- 헬스체크: `GET http://localhost:8000/health`
- 선택적 Bearer 인증: `MCP_AUTH_TOKEN` 환경변수 설정 시 `/health`를 제외한 모든 요청에 `Authorization: Bearer <토큰>` 헤더 필요
- 리버스 프록시 IP 제한 설정: `MCP_TRUST_PROXY=true` 환경에서는 `X-Forwarded-For` 우측 신뢰 홉 수(`MCP_TRUSTED_PROXY_HOPS`, 기본 `1`) 기준으로 클라이언트 IP를 추출하며, 플랫폼 전용 단일 헤더(`Fly-Client-IP`, `True-Client-IP` 등)가 있으면 `MCP_CLIENT_IP_HEADER`로 우선 지정할 수 있습니다.
- CORS 출처 제한: `MCP_CORS_ORIGINS` 미설정 시 기본값은 로컬 출처(`localhost`/`127.0.0.1`)만 허용합니다. 웹 클라이언트에서 원격 호출이 필요한 경우 허용 Origin 목록을 쉼표로 명시하세요.

## 2. 클라이언트 연동 설정 파일

- `deploy/clients/claude_desktop_stdio.json`: 로컬 macOS 앱 `stdio` 방식 연결용
- `deploy/clients/claude_desktop_remote.json`: 원격 HTTPS 배포 서버 연결용(`mcp-remote` 브리지)
- `deploy/clients/ide_http.json`: Streamable HTTP를 직접 지원하는 IDE/클라이언트 연결용

## 3. 클라우드 배포 옵션

- **Docker / VPS**: `Dockerfile`, `.dockerignore`, `docker-compose.yml`, `requirements-server.txt` 준비 완료 (`docker compose up -d --build`)
- **Fly.io**: `fly.toml` (도쿄 `nrt` 리전, `/health` 헬스체크, 512MB RAM)
- **Render**: `render.yaml` (Docker 블루프린트, `/health` 헬스체크 및 경량 호출 텔레메트리 제공 — 무료 플랜 15분 유휴 슬립 완화가 필요하면 외부 업타임 모니터로 `GET /health`를 10~14분 간격으로 호출)
- **Google Cloud Run**: `Dockerfile` 기반 배포 (`PORT` 환경변수 및 `MCP_STATELESS_HTTP=true` 자동 지원)

> `v0.5.0`부터 SQLite DB 압축본(`sports_rules.db.gz`, 약 106MB)은 Git 저장소 대신 GitHub Releases(`db-latest`) 자산으로 분리 관리됩니다. Docker 빌드(`python -m src.mcp_server --download-db`) 및 로컬 최초 실행 시 자동 다운로드되며, 커스텀 미러를 쓰려면 `SPORTS_RULES_DB_URL` 환경변수를 지정하세요. 주간 Actions 동기화 후 Render 자동 재배포가 필요하면 GitHub Secrets에 `RENDER_DEPLOY_HOOK_URL`을 등록하면 됩니다.

## 4. 검증 및 자동 동기화

```bash
.venv/bin/python gates/project_gate.py
.venv/bin/pytest -v
.venv/bin/python -m tests.eval_harness
```

매주 월요일 06:00 KST 자동 동기화는 `.github/workflows/sync_regulations.yml`에 구성되어 있습니다.

## 5. DB 무결성 검증 및 롤백 절차

- `_ensure_db_ready()`는 `.gz` 압축 해제 전 `.sha256` 체크섬 검증을 기본 필수(`SPORTS_RULES_DB_REQUIRE_SHA256=true` 기본값, 로컬 우회 시에만 `false` 허용)로 수행하고, 임시 파일에 대해 `PRAGMA quick_check`, 필수 테이블/컬럼(`regulations`, `articles`, `articles_fts`), FTS5 조회, 최소 규정 수(`SPORTS_RULES_MIN_REGS`, 기본 1)를 검증한 뒤 원자적으로 교체합니다.
- 주간 동기화 후 문제가 발견되면 `db-latest` 릴리즈에 함께 백업된 `sports_rules.previous.db.gz`로 되돌릴 수 있습니다:
  - 즉시 우회 배포: `SPORTS_RULES_DB_URL`을 `sports_rules.previous.db.gz` 릴리즈 자산 URL로 지정 후 재배포
  - `db-latest` 자산 복원: `sports_rules.previous.db.gz`를 내려받아 `sports_rules.db.gz` 및 `.sha256`을 생성해 `gh release upload db-latest ... --clobber`로 덮어쓰기
