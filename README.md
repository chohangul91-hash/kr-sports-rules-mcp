# kr-sports-rules-mcp

대한체육회 및 국내 64개 체육 종목단체의 공식 규정집을 검색·조회·비교할 수 있는 **공공 오픈소스 원격 MCP(Model Context Protocol) 서버**입니다.

## 공개 원격 MCP 서버 (설치 없이 바로 연결)

- **원격 MCP URL**: `https://kr-sports-rules-mcp.onrender.com/mcp`
- **상태 확인**: `https://kr-sports-rules-mcp.onrender.com/health`
- **데이터 규모**: 국내 64개 체육 단체 + 국제연맹 8곳 · 1,723개 규정(최신 1,668개) · 52,892개 청크(조항 44,528개 · 별표 1,214개 · 표 포함 2,345개)
- **자동 갱신**: 매주 월요일 06:00 KST (GitHub Actions 자동 수집·파싱·DB 갱신)

> 무료 호스팅 특성상 15분간 요청이 없으면 절전 상태로 전환되며, 첫 요청 시 깨어나는 데 30~50초가 소요될 수 있습니다. 깨어난 뒤에는 즉시 응답합니다.

## AI 툴 연결 방법

### 1. Claude (웹 / 데스크톱)
설정 → **Connectors (또는 Integrations)** → **Add custom connector**에서 아래 주소를 입력합니다.

    https://kr-sports-rules-mcp.onrender.com/mcp

### 2. Cursor / Windsurf / VS Code (`.cursor/mcp.json` 또는 `.mcp.json`)

    {
      "mcpServers": {
        "kr-sports-rules": {
          "url": "https://kr-sports-rules-mcp.onrender.com/mcp"
        }
      }
    }

### 3. Claude Code CLI

    claude mcp add --transport http kr-sports-rules https://kr-sports-rules-mcp.onrender.com/mcp

## 제공 도구 (4개 · 읽기 전용)

| 도구명 | 설명 |
| --- | --- |
| `list_available_regulations` | 전체 단체별 규정 보유 요약 또는 특정 단체·규정명 키워드 목록 조회 |
| `search_regulations` | FTS5 + 한국어 합성어 하이브리드 검색 (단체명·용어 약칭 자동 보정) |
| `get_exact_article` | 특정 단체의 규정에서 `제O조`, `제O조의O`, `별표 O` 원문 및 Markdown 표 조회 |
| `compare_provisions` | 최대 6개 종목단체의 동일 주제(예: 징계, 국가대표 선발, 임원 결격사유) 규정 나란히 비교 |

## 질문 예시

- *"대한체육회와 대한검도회 스포츠공정위원회 규정의 징계 양정 기준을 비교해줘"*
- *"대한축구협회 K3·K4리그 규정에서 선수 등록 관련 조항을 찾아줘"*
- *"대한검도회 스포츠공정위원회 규정 별표 2 원문을 보여줘"*
- *"현재 검색 가능한 국내 체육 종목단체 목록과 규정 수를 알려줘"*

## 로컬 실행 및 자체 배포

    git clone https://github.com/chohangul91-hash/kr-sports-rules-mcp.git
    cd kr-sports-rules-mcp
    pip install -r requirements-server.txt
    python -m src.mcp_server

최초 실행 시 `db/sports_rules.db.gz`가 자동으로 압축 해제됩니다. Docker, Fly.io, Render, Cloud Run 배포 상세 내용은 [DEPLOY.md](./DEPLOY.md)를 참고하세요.

## 라이선스 및 면책 고지

- 코드 라이선스: [MIT License](./LICENSE)
- 데이터 출처: 대한체육회 및 각 회원종목단체 공식 홈페이지 공개 규정집
- 본 프로젝트는 공익 목적의 비공식 오픈소스 검색 도구입니다. 규정 해석이나 법적·행정적 효력이 필요한 경우 반드시 각 단체가 공식 공표한 최신 원문을 확인하시기 바랍니다.
