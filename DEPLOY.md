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

### 자동 동기화가 접속하지 못하는 단체 (로컬 수집)

약 70개 단체는 GitHub 실행기의 접속을 막거나 빈 목록을 보냅니다. 자동 동기화는 이 단체들의 기존 내용을 `이전 자료` 안내와 함께 유지할 뿐, 새 개정은 받지 못합니다. 접속이 되는 컴퓨터에서 아래 명령을 실행하면 해당 단체만 새로 수집해 배포 DB에 합칩니다.

```bash
.venv/bin/python scripts/local_merge.py            # 수집 → 변환 → 합치기 → 검사 (배포 DB는 그대로)
.venv/bin/python scripts/local_merge.py --publish  # 검사를 통과한 결과를 db-latest에 업로드
```

- **준비**: 로그인된 GitHub CLI(`gh`)와 HWP 변환기 `kordoc`(자동 동기화와 같은 4.25.106)이 필요합니다. `kordoc`은 `~/.local/kordoc-engine`에 설치하면 자동으로 찾습니다.
- **대상**: 배포 DB에서 `이전 자료` 안내가 붙은 단체와 `db/crawler_state.json`에 수집 실패로 남은 단체를 자동으로 고릅니다. `--orgs 단체명,단체명`으로 직접 지정할 수도 있습니다.
- **이어서 하기**: 중간에 멈추면 같은 명령을 다시 실행합니다. 하루 안에 받은 원본과 이미 변환한 문서는 다시 씁니다.
- **과열 방지**: 변환은 저전력으로 한 개씩 하고, macOS에서 과열 기록이 새로 생기면 멈춥니다. 문서 1,800여 개를 처음 변환할 때는 1시간 넘게 걸릴 수 있고, 다음부터는 바뀐 문서만 변환합니다.
- **검사**: 현행 규정이 사라졌거나, 수집하지 않은 단체의 내용이 바뀌었거나, 테스트가 실패하면 업로드할 수 없습니다. 실제로 폐지된 규정은 `--allow 규정명`으로 허용합니다. `새 문서(조문 없음)`로 표시된 항목은 공지 글이 섞인 것일 수 있으니 업로드 전에 확인하세요.
- **업로드 후**: 이전 DB는 `sports_rules.previous.db.gz`로 백업됩니다. 함께 고쳐진 `db/crawler_state.json`과 `README.md`를 커밋해 `main`에 병합해야 운영 서버가 새 DB로 바뀝니다.

README 수치만 맞출 때는 `.venv/bin/python scripts/readme_sync.py <DB 경로> --write`를 씁니다. 작업 파일은 `.local_merge/`에 있으며 지워도 됩니다.

### 글자가 깨지거나 본문이 빠지는 PDF

글꼴 정보가 없는 PDF는 GitHub 서버(Linux)에서 글자가 `(cid:12345)`로 깨지거나 숫자만 사라지고, 본문이 그림인 PDF는 조문 제목만 남습니다. 자동 갱신은 이런 문서를 파싱 실패로 처리해 **배포 중이던 정상 본문을 그대로 유지**하고, `check_db_diff.py --fail-on-issues`는 이런 현행 규정이 하나라도 있으면 배포를 막습니다.

새 개정본이 여기에 걸리면(로그의 `run_ocr_cache.py --pdf` 안내) macOS에서 본문을 읽어 `db/ocr_cache`에 보관하고 커밋합니다. 보관 파일은 손으로 고친 것이 많으므로(예: 세계도핑방지규약의 그림으로 된 `ARTICLE N` 제목) 다시 만들 때는 `git diff`로 고친 내용이 사라지지 않았는지 확인하세요. 그다음부터는 GitHub에서도 보관한 본문을 씁니다.

```bash
swiftc -O scripts/pdf_vision_extract.swift -o scripts/pdf_vision_extract   # 처음 한 번, 또는 .swift가 바뀐 뒤
.venv/bin/python scripts/run_ocr_cache.py --pdf .local_merge/raw/단체_규정_20260101.pdf
```

그림으로 된 본문은 해상도를 달리해 세 번 읽고 숫자를 다수결로 정합니다. `[원문 확인 필요]`에 나온 줄은 원문과 대조해 보관 파일을 직접 고치세요. 표는 줄 구분이 사라지므로 필요하면 `칸 | 칸` 형태로 다시 적습니다.

이미 배포된 규정의 본문을 고쳤다면 단체를 다시 수집하지 않고 그 문서만 바꿀 수 있습니다. 원본이 배포본과 같은 파일인지 체크섬으로 확인하고(체크섬 기록이 없는 국제 연맹 문서는 읽은 글자가 배포본과 모두 같은지로 확인), 다른 문서가 한 글자라도 달라지면 멈춥니다. 검사를 통과하면 `--publish`로 올립니다.

```bash
.venv/bin/python scripts/local_merge.py --reread raw_docs/단체_규정_20260101.pdf
```

## 5. DB 무결성 검증 및 롤백 절차

- `_ensure_db_ready()`는 `.gz` 압축 해제 전 `.sha256` 체크섬 검증을 기본 필수(`SPORTS_RULES_DB_REQUIRE_SHA256=true` 기본값, 로컬 우회 시에만 `false` 허용)로 수행하고, 임시 파일에 대해 `PRAGMA quick_check`, 필수 테이블/컬럼(`regulations`, `articles`, `articles_fts`), FTS5 조회, 최소 규정 수(`SPORTS_RULES_MIN_REGS`, 기본 1)를 검증한 뒤 원자적으로 교체합니다.
- 주간 동기화 후 문제가 발견되면 `db-latest` 릴리즈에 함께 백업된 `sports_rules.previous.db.gz`로 되돌릴 수 있습니다:
  - 즉시 우회 배포: `SPORTS_RULES_DB_URL`을 `sports_rules.previous.db.gz` 릴리즈 자산 URL로 지정 후 재배포
  - `db-latest` 자산 복원: `sports_rules.previous.db.gz`를 내려받아 `sports_rules.db.gz` 및 `.sha256`을 생성해 `gh release upload db-latest ... --clobber`로 덮어쓰기
